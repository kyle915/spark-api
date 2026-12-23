"""GraphQL mutations for the Consumer Receipt Validation feature (clients schema).

`reviewReceipt` is the admin action: flip a pending receipt to `validated`
or `rejected`, stamping the reviewer, the review time, and an optional note.
Tenant-scoped — a client-role user can only review receipts in their own
tenant; admins (spark-admin / staff / Ignite) review anything.
"""

from __future__ import annotations

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone
from django.utils.text import slugify

from receipts import inputs, models, ocr, precheck, types
from receipts.queries import (
    ConsumerReceiptQueriesService,
    _enforce_client_tenant,
    _require_admin_or_client,
)
from utils import security_log
from utils.gcs import download_blob_bytes
from utils.stored_links import (
    CATALOG_PICTURE_FOLDERS,
    SHOPPER_RECEIPT_FOLDERS,
    saved_file_key,
)
from utils.uploaded_files import FileSender, file_sender
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated
from utils.graphql.relay import ensure_relay_mutation
from utils.utils import build_mutation_response

ensure_relay_mutation()
from strawberry import relay  # noqa: E402  (relay.mutation shim ensured above)

# Statuses an admin may move a receipt INTO via review. You can validate or
# reject, but you can't review something back to "pending".
_REVIEWABLE_STATUSES = {
    models.ConsumerReceipt.STATUS_VALIDATED,
    models.ConsumerReceipt.STATUS_REJECTED,
}


def _to_decimal(value, *, default: Decimal | None = Decimal("0")) -> Decimal | None:
    """Coerce a float/str reward into a 2dp Decimal (default on bad/empty)."""
    if value is None:
        return default
    try:
        return Decimal(str(value)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except Exception:
        return default


def _budget_cap(value) -> Decimal | None:
    """A positive 2dp Decimal cap, or None for 'no cap' (value None or <= 0)."""
    if value is None:
        return None
    dec = _to_decimal(value, default=None)
    if dec is None or dec <= 0:
        return None
    return dec


def _campaign_picture(
    sender: FileSender, sent: str | None, saved: str | None = None
) -> str | None:
    """The file to store for a picture that was sent, or None when it was cleared."""
    if not (sent or "").strip():
        return None
    return sender.file(sent, CATALOG_PICTURE_FOLDERS, saved=(saved,))


@strawberry.type
class ReceiptMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def review_receipt(
        self,
        info: strawberry.Info,
        input: inputs.ReviewReceiptInput,
    ) -> types.ReviewReceiptResponse:
        """Validate or reject a consumer receipt; stamp the reviewer + note."""
        try:
            await _require_admin_or_client(info)

            status = (input.status or "").strip().lower()
            if status not in _REVIEWABLE_STATUSES:
                raise GraphQLError(
                    "status must be 'validated' or 'rejected'."
                )

            try:
                receipt_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)

            try:
                receipt = await sync_to_async(
                    models.ConsumerReceipt.objects.select_related(
                        "event", "campaign", "tenant", "reviewed_by"
                    ).get
                )(id=receipt_id)
            except models.ConsumerReceipt.DoesNotExist:
                raise GraphQLError("Receipt not found.")

            # Tenant gate: a client-role user may only review their own
            # tenant's receipts. Admins pass through. Surfaced as
            # "not found" so we don't leak cross-tenant existence.
            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if receipt.tenant_id != user_tenant.id:
                    raise GraphQLError("Receipt not found.")

            prev_status = receipt.status
            prev_note = receipt.review_note or ""
            receipt.status = status
            receipt.reviewed_by = user
            receipt.reviewed_at = timezone.now()
            receipt.review_note = (input.note or "").strip()
            update_fields = [
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_note",
                "updated_at",
            ]
            # Lock the reward onto the receipt at validation time so a later
            # change to the campaign's reward_amount can't rewrite history.
            # (campaign is select_related-cached above, so this is async-safe.)
            if (
                status == models.ConsumerReceipt.STATUS_VALIDATED
                and receipt.reward_amount is None
                and receipt.campaign_id
                and receipt.campaign is not None
            ):
                receipt.reward_amount = receipt.campaign.reward_amount
                update_fields.append("reward_amount")
            await sync_to_async(receipt.save)(update_fields=update_fields)

            if prev_status != status or (
                status == models.ConsumerReceipt.STATUS_REJECTED
                and receipt.review_note != prev_note
            ):
                def _notify_review():
                    from receipts.notifications import (
                        notify_receipt_rejected,
                        notify_receipt_validated,
                    )

                    if status == models.ConsumerReceipt.STATUS_VALIDATED:
                        notify_receipt_validated(receipt)
                    elif status == models.ConsumerReceipt.STATUS_REJECTED:
                        notify_receipt_rejected(receipt)

                try:
                    await sync_to_async(_notify_review, thread_sensitive=True)()
                except Exception:  # noqa: BLE001
                    pass
            try:
                from recaps.report_cache import bump_tenant_report_cache

                await sync_to_async(bump_tenant_report_cache, thread_sensitive=True)(
                    receipt.tenant_id
                )
            except Exception:  # noqa: BLE001
                pass

            # Reload through the queries service queryset so the response's
            # nested fields (publicUrl / reviewedBy / eventName) read the
            # same select_related relations the list does.
            receipt = await sync_to_async(
                ConsumerReceiptQueriesService().get_queryset().get
            )(id=receipt.id)

            return build_mutation_response(
                types.ReviewReceiptResponse,
                success=True,
                message=f"Receipt {status}.",
                input_obj=input,
                receipt=receipt,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.ReviewReceiptResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_receipt_campaign(
        self,
        info: strawberry.Info,
        input: inputs.CreateReceiptCampaignInput,
    ) -> types.ReceiptCampaignResponse:
        """Create a per-tenant consumer rebate campaign."""
        try:
            await _require_admin_or_client(info)
            name = (input.name or "").strip()
            if not name:
                raise GraphQLError("Campaign name is required.")

            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)

            tenant_id_raw = (
                resolve_id_to_int(input.tenant_id)
                if input.tenant_id not in (None, "")
                else None
            )
            tenant_id = await _enforce_client_tenant(service, info, tenant_id_raw)
            if not tenant_id:
                raise GraphQLError("A tenant is required to create a campaign.")

            reward = _to_decimal(input.reward_amount)
            sender = await file_sender(info)
            hero_image = _campaign_picture(sender, input.hero_image)
            product_image = _campaign_picture(sender, input.product_image)

            def _create() -> models.ReceiptCampaign:
                base = (slugify(input.slug or name) or "campaign")[:72]
                slug = base
                suffix = 2
                while models.ReceiptCampaign.objects.filter(slug=slug).exists():
                    slug = f"{base}-{suffix}"[:80]
                    suffix += 1
                return models.ReceiptCampaign.objects.create(
                    tenant_id=tenant_id,
                    name=name,
                    slug=slug,
                    headline=(input.headline or "").strip(),
                    description=(input.description or "").strip(),
                    product=(input.product or "").strip(),
                    reward_amount=reward,
                    budget_cap=_budget_cap(input.budget_cap),
                    payout_note=(input.payout_note or "").strip(),
                    is_active=(
                        True if input.is_active is None else bool(input.is_active)
                    ),
                    hero_image=hero_image,
                    product_image=product_image,
                    created_by=user,
                    updated_by=user,
                )

            campaign = await sync_to_async(_create, thread_sensitive=True)()
            return build_mutation_response(
                types.ReceiptCampaignResponse,
                success=True,
                message="Campaign created.",
                input_obj=input,
                campaign=campaign,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.ReceiptCampaignResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_receipt_campaign(
        self,
        info: strawberry.Info,
        input: inputs.UpdateReceiptCampaignInput,
    ) -> types.ReceiptCampaignResponse:
        """Update mutable fields on a campaign (tenant-scoped)."""
        try:
            await _require_admin_or_client(info)
            try:
                campaign_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)

            try:
                campaign = await sync_to_async(
                    models.ReceiptCampaign.objects.select_related("tenant").get
                )(id=campaign_id)
            except models.ReceiptCampaign.DoesNotExist:
                raise GraphQLError("Campaign not found.")

            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if campaign.tenant_id != user_tenant.id:
                    raise GraphQLError("Campaign not found.")

            update_fields: list[str] = ["updated_by", "updated_at"]
            campaign.updated_by = user
            if input.name is not None and input.name.strip():
                campaign.name = input.name.strip()
                update_fields.append("name")
            if input.headline is not None:
                campaign.headline = input.headline.strip()
                update_fields.append("headline")
            if input.description is not None:
                campaign.description = input.description.strip()
                update_fields.append("description")
            if input.product is not None:
                campaign.product = input.product.strip()
                update_fields.append("product")
            if input.payout_note is not None:
                campaign.payout_note = input.payout_note.strip()
                update_fields.append("payout_note")
            if input.reward_amount is not None:
                campaign.reward_amount = _to_decimal(input.reward_amount)
                update_fields.append("reward_amount")
            if input.budget_cap is not None:
                # <= 0 clears the cap (NULL); > 0 sets it.
                campaign.budget_cap = _budget_cap(input.budget_cap)
                update_fields.append("budget_cap")
            if input.is_active is not None:
                campaign.is_active = bool(input.is_active)
                update_fields.append("is_active")
            if input.hero_image is not None:
                campaign.hero_image = _campaign_picture(
                    await file_sender(info), input.hero_image, campaign.hero_image
                )
                update_fields.append("hero_image")
            if input.product_image is not None:
                campaign.product_image = _campaign_picture(
                    await file_sender(info), input.product_image, campaign.product_image
                )
                update_fields.append("product_image")
            if input.slug is not None and input.slug.strip():
                base = (slugify(input.slug) or "campaign")[:72]

                def _unique_slug() -> str:
                    slug = base
                    suffix = 2
                    while (
                        models.ReceiptCampaign.objects.filter(slug=slug)
                        .exclude(id=campaign.id)
                        .exists()
                    ):
                        slug = f"{base}-{suffix}"[:80]
                        suffix += 1
                    return slug

                campaign.slug = await sync_to_async(_unique_slug)()
                update_fields.append("slug")

            await sync_to_async(campaign.save)(update_fields=update_fields)
            return build_mutation_response(
                types.ReceiptCampaignResponse,
                success=True,
                message="Campaign updated.",
                input_obj=input,
                campaign=campaign,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.ReceiptCampaignResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def mark_receipt_paid(
        self,
        info: strawberry.Info,
        input: inputs.MarkReceiptPaidInput,
    ) -> types.ReviewReceiptResponse:
        """Stamp the payout audit on a validated receipt.

        Spark moves no money — the admin sends the PayPal payment (via the
        `payoutLink`) and confirms here, which records paid_at/paid_by and
        locks the paid reward amount.
        """
        try:
            await _require_admin_or_client(info)
            try:
                receipt_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)

            try:
                receipt = await sync_to_async(
                    models.ConsumerReceipt.objects.select_related(
                        "event", "campaign", "tenant", "reviewed_by"
                    ).get
                )(id=receipt_id)
            except models.ConsumerReceipt.DoesNotExist:
                raise GraphQLError("Receipt not found.")

            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if receipt.tenant_id != user_tenant.id:
                    raise GraphQLError("Receipt not found.")

            if receipt.status != models.ConsumerReceipt.STATUS_VALIDATED:
                raise GraphQLError(
                    "Only a validated receipt can be marked paid."
                )

            # Amount: explicit override → existing snapshot → campaign reward.
            amount = receipt.reward_amount
            if input.amount is not None:
                amount = _to_decimal(input.amount)
            elif amount is None and receipt.campaign is not None:
                amount = receipt.campaign.reward_amount

            was_paid = receipt.paid_at is not None
            update_fields = ["paid_at", "paid_by", "updated_at"]
            receipt.paid_at = timezone.now()
            receipt.paid_by = user
            if amount is not None:
                receipt.reward_amount = amount
                update_fields.append("reward_amount")
            if input.payout_handle is not None and input.payout_handle.strip():
                receipt.payout_handle = input.payout_handle.strip().lstrip("@")
                update_fields.append("payout_handle")

            await sync_to_async(receipt.save)(update_fields=update_fields)

            if not was_paid:
                try:
                    from receipts.notifications import notify_receipt_paid

                    await sync_to_async(notify_receipt_paid, thread_sensitive=True)(
                        receipt
                    )
                except Exception:  # noqa: BLE001
                    pass
            try:
                from recaps.report_cache import bump_tenant_report_cache

                await sync_to_async(bump_tenant_report_cache, thread_sensitive=True)(
                    receipt.tenant_id
                )
            except Exception:  # noqa: BLE001
                pass

            # Reload through the queries service queryset so the response's
            # nested fields read the same select_related relations the list does.
            receipt = await sync_to_async(
                ConsumerReceiptQueriesService().get_queryset().get
            )(id=receipt.id)

            return build_mutation_response(
                types.ReviewReceiptResponse,
                success=True,
                message="Receipt marked paid.",
                input_obj=input,
                receipt=receipt,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.ReviewReceiptResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_receipt_campaign(
        self,
        info: strawberry.Info,
        input: inputs.DeleteReceiptCampaignInput,
    ) -> types.ReceiptCampaignResponse:
        """Delete a campaign — hard-delete when empty, soft-archive otherwise.

        An empty campaign (no receipts) is removed outright. A campaign that
        already has submitted receipts is archived (deleted_at set, paused)
        so the proof-of-purchase rows + payout history survive; it just
        disappears from the dashboard + public page.
        """
        try:
            await _require_admin_or_client(info)
            try:
                campaign_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)

            try:
                campaign = await sync_to_async(
                    models.ReceiptCampaign.objects.select_related("tenant").get
                )(id=campaign_id, deleted_at__isnull=True)
            except models.ReceiptCampaign.DoesNotExist:
                raise GraphQLError("Campaign not found.")

            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if campaign.tenant_id != user_tenant.id:
                    raise GraphQLError("Campaign not found.")

            def _delete() -> str:
                has_receipts = models.ConsumerReceipt.objects.filter(
                    campaign_id=campaign.id
                ).exists()
                if has_receipts:
                    campaign.deleted_at = timezone.now()
                    campaign.is_active = False
                    campaign.updated_by = user
                    campaign.save(
                        update_fields=[
                            "deleted_at",
                            "is_active",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                    return (
                        "Campaign archived — it has submitted receipts, so its "
                        "data is preserved and it's hidden from the dashboard."
                    )
                campaign.delete()
                return "Campaign deleted."

            message = await sync_to_async(_delete, thread_sensitive=True)()
            return build_mutation_response(
                types.ReceiptCampaignResponse,
                success=True,
                message=message,
                input_obj=input,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.ReceiptCampaignResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def run_receipt_ocr(
        self,
        info: strawberry.Info,
        input: inputs.RunReceiptOcrInput,
    ) -> types.ReviewReceiptResponse:
        """Admin-triggered OCR — best-effort auto-read of store/amount/date.

        Reads the stored receipt image, runs Google Cloud Vision, and saves
        the parsed store/amount/date onto the receipt for the admin to verify.
        Degrades gracefully: if Vision is unavailable the receipt is unchanged
        besides ocr_ran_at and the response reports why.
        """
        try:
            await _require_admin_or_client(info)
            try:
                receipt_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {input.id}")

            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)

            try:
                receipt = await sync_to_async(
                    models.ConsumerReceipt.objects.select_related(
                        "event", "campaign", "tenant", "reviewed_by"
                    ).get
                )(id=receipt_id)
            except models.ConsumerReceipt.DoesNotExist:
                raise GraphQLError("Receipt not found.")

            if service.get_role_slug(user) == "client":
                user_tenant = await service.get_user_tenant(info)
                if receipt.tenant_id != user_tenant.id:
                    raise GraphQLError("Receipt not found.")

            blob_name = saved_file_key(receipt.image, SHOPPER_RECEIPT_FOLDERS)
            if not blob_name:
                raise GraphQLError("Could not read the receipt image.")

            def _run_and_save(blob_name: str = blob_name) -> tuple[bool, str]:
                image_bytes = download_blob_bytes(blob_name)
                if not image_bytes:
                    return False, "Could not read the receipt image."
                result = ocr.run_ocr(image_bytes)
                update_fields = [
                    "ocr_ran_at",
                    "ocr_text",
                    "ocr_store",
                    "ocr_amount",
                    "ocr_date",
                    "updated_at",
                ]
                receipt.ocr_ran_at = timezone.now()
                receipt.ocr_text = result.text or ""
                receipt.ocr_store = result.store or ""
                receipt.ocr_amount = result.amount
                receipt.ocr_date = result.purchase_date
                if result.ok:
                    flagged, flag_reason = precheck.detect_duplicate_receipt(
                        tenant_id=receipt.tenant_id,
                        campaign=receipt.campaign,
                        image_sha256=receipt.image_sha256,
                        fields={
                            "consumer_email": receipt.consumer_email,
                            "consumer_phone": receipt.consumer_phone,
                            "payout_handle": receipt.payout_handle,
                            "amount": receipt.amount,
                            "purchase_date": receipt.purchase_date,
                        },
                        ocr_store=receipt.ocr_store,
                        ocr_amount=receipt.ocr_amount,
                        ocr_date=receipt.ocr_date,
                        exclude_id=receipt.id,
                    )
                    if flagged and (
                        not receipt.is_flagged or not receipt.flag_reason
                    ):
                        receipt.is_flagged = True
                        receipt.flag_reason = flag_reason
                        update_fields.extend(["is_flagged", "flag_reason"])
                receipt.save(update_fields=update_fields)
                if not result.ok:
                    return False, result.reason or "OCR failed."
                return True, "Receipt read."

            ok, message = await sync_to_async(
                _run_and_save, thread_sensitive=True
            )()

            receipt = await sync_to_async(
                ConsumerReceiptQueriesService().get_queryset().get
            )(id=receipt.id)

            return build_mutation_response(
                types.ReviewReceiptResponse,
                success=ok,
                message=message,
                input_obj=input,
                receipt=receipt,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.ReviewReceiptResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_approve_clean_receipts(
        self,
        info: strawberry.Info,
        input: inputs.BulkApproveCleanReceiptsInput,
    ) -> types.BulkApproveCleanReceiptsResponse:
        """Confidence-gated bulk approval: approves ONLY unflagged pending receipts
        whose OCR pre-check verdict is strictly ``matched``."""
        try:
            await _require_admin_or_client(info)
            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)
            raw_tenant_id = (
                resolve_id_to_int(input.tenant_id) if input.tenant_id else None
            )
            tenant_id = await _enforce_client_tenant(service, info, raw_tenant_id)
            campaign_id = (
                resolve_id_to_int(input.campaign_id) if input.campaign_id else None
            )
            if tenant_id is None and campaign_id is None:
                raise GraphQLError(
                    "Specify a brand (tenantId) or campaignId before running bulk approval."
                )
            explicit_ids = (
                [resolve_id_to_int(rid) for rid in input.receipt_ids if rid]
                if input.receipt_ids
                else None
            )
            cap = max(1, min(int(input.limit or 100), 250))

            def _run():
                from events.models import Product
                from receipts.notifications import notify_receipt_validated
                from recaps.report_cache import bump_tenant_report_cache

                qs = models.ConsumerReceipt.objects.select_related(
                    "tenant", "campaign", "event"
                ).filter(
                    status=models.ConsumerReceipt.STATUS_PENDING,
                    is_flagged=False,
                )
                if tenant_id is not None:
                    qs = qs.filter(tenant_id=tenant_id)
                if campaign_id is not None:
                    qs = qs.filter(campaign_id=campaign_id)
                if explicit_ids is not None:
                    qs = qs.filter(id__in=explicit_ids)
                candidates = list(qs.order_by("submitted_at")[:cap])

                product_names_by_tenant: dict[int, list[str]] = {}
                approved = 0
                skipped = 0
                touched_tenants: set[int] = set()
                now = timezone.now()

                for r in candidates:
                    tid = r.tenant_id
                    if tid not in product_names_by_tenant:
                        product_names_by_tenant[tid] = list(
                            Product.objects.filter(
                                tenant_id=tid, is_archived=False
                            ).values_list("name", flat=True)
                        )
                    verdict = precheck.evaluate_receipt_precheck(
                        r, active_product_names=product_names_by_tenant[tid]
                    )
                    if verdict.status != "matched":
                        skipped += 1
                        continue
                    r.status = models.ConsumerReceipt.STATUS_VALIDATED
                    r.reviewed_by = user
                    r.reviewed_at = now
                    update_fields = ["status", "reviewed_by", "reviewed_at", "updated_at"]
                    if (
                        r.reward_amount is None
                        and r.campaign_id
                        and r.campaign is not None
                    ):
                        r.reward_amount = r.campaign.reward_amount
                        update_fields.append("reward_amount")
                    r.save(update_fields=update_fields)
                    approved += 1
                    touched_tenants.add(tid)
                    try:
                        notify_receipt_validated(r)
                    except Exception:  # noqa: BLE001
                        pass

                for tid in touched_tenants:
                    try:
                        bump_tenant_report_cache(tid)
                    except Exception:  # noqa: BLE001
                        pass

                return approved, skipped

            approved_count, skipped_count = await sync_to_async(
                _run, thread_sensitive=True
            )()
            return build_mutation_response(
                types.BulkApproveCleanReceiptsResponse,
                success=True,
                message=(
                    f"Approved {approved_count} clean OCR-matched receipt"
                    f"{'' if approved_count == 1 else 's'}."
                ),
                input_obj=input,
                approved_count=approved_count,
                skipped_count=skipped_count,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.BulkApproveCleanReceiptsResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_mark_receipts_paid(
        self,
        info: strawberry.Info,
        input: inputs.BulkMarkReceiptsPaidInput,
    ) -> types.BulkMarkReceiptsPaidResponse:
        """Batch-mark validated unpaid receipts paid & notify shoppers."""
        try:
            await _require_admin_or_client(info)
            service = ConsumerReceiptQueriesService()
            user = await service.get_user(info)
            raw_tenant_id = (
                resolve_id_to_int(input.tenant_id) if input.tenant_id else None
            )
            tenant_id = await _enforce_client_tenant(service, info, raw_tenant_id)
            campaign_id = (
                resolve_id_to_int(input.campaign_id) if input.campaign_id else None
            )
            if tenant_id is None and campaign_id is None:
                raise GraphQLError(
                    "Specify a brand (tenantId) or campaignId before marking receipts paid."
                )
            explicit_ids = (
                [resolve_id_to_int(rid) for rid in input.receipt_ids if rid]
                if input.receipt_ids
                else None
            )

            def _run():
                from receipts.notifications import notify_receipt_paid
                from recaps.report_cache import bump_tenant_report_cache

                qs = models.ConsumerReceipt.objects.select_related(
                    "tenant", "campaign", "event"
                ).filter(
                    status=models.ConsumerReceipt.STATUS_VALIDATED,
                    paid_at__isnull=True,
                )
                if tenant_id is not None:
                    qs = qs.filter(tenant_id=tenant_id)
                if campaign_id is not None:
                    qs = qs.filter(campaign_id=campaign_id)
                if explicit_ids is not None:
                    qs = qs.filter(id__in=explicit_ids)
                rows = list(qs.order_by("submitted_at")[:500])

                now = timezone.now()
                paid = 0
                total_amt = Decimal("0.00")
                touched_tenants: set[int] = set()

                for r in rows:
                    amt = r.reward_amount
                    if amt is None and r.campaign_id and r.campaign is not None:
                        amt = r.campaign.reward_amount
                    update_fields = ["paid_at", "paid_by", "updated_at"]
                    r.paid_at = now
                    r.paid_by = user
                    if amt is not None:
                        r.reward_amount = amt
                        update_fields.append("reward_amount")
                        total_amt += Decimal(str(amt))
                    r.save(update_fields=update_fields)
                    paid += 1
                    touched_tenants.add(r.tenant_id)
                    try:
                        notify_receipt_paid(r)
                    except Exception:  # noqa: BLE001
                        pass

                for tid in touched_tenants:
                    try:
                        bump_tenant_report_cache(tid)
                    except Exception:  # noqa: BLE001
                        pass

                return paid, float(total_amt)

            paid_count, total_amount = await sync_to_async(
                _run, thread_sensitive=True
            )()
            return build_mutation_response(
                types.BulkMarkReceiptsPaidResponse,
                success=True,
                message=(
                    f"Marked {paid_count} receipt{'' if paid_count == 1 else 's'} paid "
                    f"(${total_amount:,.2f})."
                ),
                input_obj=input,
                paid_count=paid_count,
                total_amount=total_amount,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.BulkMarkReceiptsPaidResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_receipts_paypal_mass_pay_csv(
        self,
        info: strawberry.Info,
        input: inputs.ExportReceiptsPayPalMassPayInput,
    ) -> types.PayPalMassPayCsvResponse:
        """Build a PayPal Mass Pay batch CSV for validated unpaid receipts."""
        try:
            await _require_admin_or_client(info)
            service = ConsumerReceiptQueriesService()
            raw_tenant_id = (
                resolve_id_to_int(input.tenant_id) if input.tenant_id else None
            )
            tenant_id = await _enforce_client_tenant(service, info, raw_tenant_id)
            campaign_id = (
                resolve_id_to_int(input.campaign_id) if input.campaign_id else None
            )
            if tenant_id is None and campaign_id is None:
                raise GraphQLError(
                    "Specify a brand (tenantId) or campaignId before exporting Mass Pay CSV."
                )
            explicit_ids = (
                [resolve_id_to_int(rid) for rid in input.receipt_ids if rid]
                if input.receipt_ids
                else None
            )

            def _run():
                from receipts.notifications import build_paypal_mass_pay_csv

                qs = models.ConsumerReceipt.objects.select_related(
                    "tenant", "campaign"
                ).filter(
                    status=models.ConsumerReceipt.STATUS_VALIDATED,
                    paid_at__isnull=True,
                )
                if tenant_id is not None:
                    qs = qs.filter(tenant_id=tenant_id)
                if campaign_id is not None:
                    qs = qs.filter(campaign_id=campaign_id)
                if explicit_ids is not None:
                    qs = qs.filter(id__in=explicit_ids)
                rows = list(qs.order_by("submitted_at")[:1000])
                security_log.note_brand_of(*rows)
                return build_paypal_mass_pay_csv(rows)

            csv_text, row_count, skipped_count, total_amt = await sync_to_async(
                _run, thread_sensitive=True
            )()
            today_str = timezone.localdate().isoformat()
            return build_mutation_response(
                types.PayPalMassPayCsvResponse,
                success=True,
                message=(
                    f"Prepared PayPal Mass Pay CSV ({row_count} payout"
                    f"{'' if row_count == 1 else 's'}, ${float(total_amt):,.2f})."
                ),
                input_obj=input,
                filename=f"spark-paypal-mass-pay-{today_str}.csv",
                csv_text=csv_text,
                row_count=row_count,
                skipped_count=skipped_count,
                total_amount=float(total_amt),
            )
        except GraphQLError as exc:
            return build_mutation_response(
                types.PayPalMassPayCsvResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
