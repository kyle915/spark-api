"""Admin-only GraphQL APIs for Talent Directory batched readiness & bulk nudges.

Zero DB migrations. Mounted on BOTH ``schema_clients`` and ``schema_spark``
via ``ambassadors/schema.py``.

* ``ambassadorsReadiness(ambassadorIds, tenantId)`` — batched compliance check
  (ICA, Wingspan/W-9, brand certification, required credentials) in O(1) SQL.
* ``sendBulkReadinessNudge(ambassadorIds, tenantId)`` — caps at 100 BAs per
  call, skips already-ready / uncontactable / suppressed BAs, sends Email
  (respecting ``utils.email_suppression.is_email_suppressed``) + Quo SMS, and
  logs ``AuditLogEntry(kind="readiness_nudge", operation=f"bulk:ba:{amb.id}")``.
"""

from __future__ import annotations

import logging

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from documents.readiness import READINESS_NUDGE_KIND, compute_ba_shift_readiness
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsSparkAdminAccess, require_ignite_admin

logger = logging.getLogger(__name__)

MAX_READINESS_QUERY_IDS = 500
MAX_BULK_READINESS_NUDGE_IDS = 100


@strawberry.type
class AmbassadorReadinessType:
    ambassador_id: strawberry.ID
    ambassador_numeric_id: int
    is_compliance_ready: bool
    missing_ica: bool
    missing_wingspan: bool
    missing_brand_cert: bool
    readiness_missing: list[str]


@strawberry.type
class BulkReadinessNudgeResponse:
    success: bool
    message: str
    sent_count: int
    skipped_count: int


def _decode_optional_tenant_id(tenant_id: strawberry.ID | None) -> int | None:
    if tenant_id is None:
        return None
    raw = str(tenant_id).strip()
    if not raw:
        return None
    try:
        return resolve_id_to_int(raw)
    except (TypeError, ValueError, GraphQLError) as exc:
        raise GraphQLError("Invalid tenant ID.") from exc


def _decode_ambassador_ids(
    ambassador_ids: list[strawberry.ID] | None,
    *,
    max_items: int,
) -> tuple[list[tuple[str, int]], int, int]:
    """Decode Relay global IDs or numeric IDs preserving order and deduplicating by pk.

    Returns ``(pairs, invalid_count, overflow_count)`` where each pair is
    ``(raw_id_str, numeric_pk)``.
    """
    seen_pks: set[int] = set()
    decoded: list[tuple[str, int]] = []
    invalid_count = 0

    for raw in ambassador_ids or []:
        raw_str = str(raw).strip() if raw is not None else ""
        if not raw_str:
            invalid_count += 1
            continue
        try:
            pk = int(resolve_id_to_int(raw_str))
        except (TypeError, ValueError, GraphQLError):
            invalid_count += 1
            continue
        if pk <= 0:
            invalid_count += 1
            continue
        if pk in seen_pks:
            continue
        seen_pks.add(pk)
        decoded.append((raw_str, pk))

    if len(decoded) > max_items:
        overflow_count = len(decoded) - max_items
        decoded = decoded[:max_items]
    else:
        overflow_count = 0

    return decoded, invalid_count, overflow_count


@strawberry.type
class TalentReadinessQueries:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def ambassadors_readiness(
        self,
        info: strawberry.Info,
        ambassador_ids: list[strawberry.ID],
        tenant_id: strawberry.ID | None = None,
    ) -> list[AmbassadorReadinessType]:
        """Ignite-admin only: batched compliance readiness for Talent Directory rows."""
        await require_ignite_admin(info)
        tenant_pk = _decode_optional_tenant_id(tenant_id)
        pairs, _invalid, _overflow = _decode_ambassador_ids(
            ambassador_ids,
            max_items=MAX_READINESS_QUERY_IDS,
        )
        if not pairs:
            return []

        pks = [pk for _, pk in pairs]

        def _compute() -> list[AmbassadorReadinessType]:
            readiness_map = compute_ba_shift_readiness(pks, tenant_id=tenant_pk)
            results: list[AmbassadorReadinessType] = []
            for raw_id, pk in pairs:
                rd = readiness_map.get(pk)
                if rd is None:
                    results.append(
                        AmbassadorReadinessType(
                            ambassador_id=strawberry.ID(raw_id),
                            ambassador_numeric_id=pk,
                            is_compliance_ready=False,
                            missing_ica=True,
                            missing_wingspan=True,
                            missing_brand_cert=False,
                            readiness_missing=[
                                "Independent Contractor Agreement (ICA)",
                                "Wingspan payout setup / W-9",
                            ],
                        )
                    )
                    continue
                results.append(
                    AmbassadorReadinessType(
                        ambassador_id=strawberry.ID(raw_id),
                        ambassador_numeric_id=pk,
                        is_compliance_ready=bool(rd.is_ready),
                        missing_ica=bool(rd.missing_ica),
                        missing_wingspan=bool(rd.missing_wingspan),
                        missing_brand_cert=bool(rd.missing_brand_cert),
                        readiness_missing=list(rd.missing_items),
                    )
                )
            return results

        return await sync_to_async(_compute, thread_sensitive=True)()


@strawberry.type
class TalentReadinessMutations:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def send_bulk_readiness_nudge(
        self,
        info: strawberry.Info,
        ambassador_ids: list[strawberry.ID],
        tenant_id: strawberry.ID | None = None,
    ) -> BulkReadinessNudgeResponse:
        """Ignite-admin only: send readiness email + SMS nudges to up to 100 BAs."""
        actor = await require_ignite_admin(info)
        try:
            tenant_pk = _decode_optional_tenant_id(tenant_id)
        except GraphQLError as exc:
            return BulkReadinessNudgeResponse(
                success=False,
                message=str(exc),
                sent_count=0,
                skipped_count=0,
            )

        pairs, invalid_count, overflow_count = _decode_ambassador_ids(
            ambassador_ids,
            max_items=MAX_BULK_READINESS_NUDGE_IDS,
        )
        if not pairs:
            return BulkReadinessNudgeResponse(
                success=False,
                message="Select at least one valid ambassador to nudge.",
                sent_count=0,
                skipped_count=invalid_count,
            )

        target_pks = [pk for _, pk in pairs]
        actor_pk = getattr(actor, "pk", None)
        actor_email = (getattr(actor, "email", "") or "").strip()[:254]

        def _send_batch() -> BulkReadinessNudgeResponse:
            from academy.models import TrainingHub
            from academy.readiness import public_training_url_for_code
            from ambassadors.models import Ambassador
            from documents.management.commands.send_document_expiry_reminders import (
                _ba_onboarding_url,
                _send_expiry_email,
                _send_expiry_sms,
                where_to_finish,
            )
            from tenants.models import Tenant
            from utils.abuse.models import AuditLogEntry
            from utils.email_suppression import (
                filter_suppressed_recipients,
                is_email_suppressed,
            )

            # 1) Batched ambassador load + readiness evaluation (O(1) SQL).
            ambs_by_id = {
                int(amb.id): amb
                for amb in Ambassador.objects.select_related("user").filter(
                    id__in=target_pks
                )
            }
            readiness_map = compute_ba_shift_readiness(
                target_pks,
                tenant_id=tenant_pk,
            )

            # Warm email suppression cache in a single batched lookup.
            candidate_emails = [
                (getattr(getattr(amb, "user", None), "email", "") or "").strip()
                for amb in ambs_by_id.values()
                if getattr(getattr(amb, "user", None), "email", None)
            ]
            if candidate_emails:
                filter_suppressed_recipients(candidate_emails)

            # 2) Optional tenant context (brand name + training hub link).
            brand_name = ""
            training_url = ""
            if tenant_pk is not None:
                t_name = (
                    Tenant.objects.filter(id=tenant_pk)
                    .values_list("name", flat=True)
                    .first()
                )
                brand_name = (t_name or "").strip()
                hub_code = (
                    TrainingHub.objects.filter(tenant_id=tenant_pk, is_active=True)
                    .order_by("id")
                    .values_list("code", flat=True)
                    .first()
                )
                if hub_code:
                    training_url = public_training_url_for_code(str(hub_code))

            onboarding_url = _ba_onboarding_url()

            sent_count = 0
            skipped_count = invalid_count + overflow_count
            audit_rows: list[AuditLogEntry] = []

            for pk in target_pks:
                amb = ambs_by_id.get(pk)
                rd = readiness_map.get(pk)
                if amb is None or rd is None or rd.is_ready or not rd.missing_items:
                    skipped_count += 1
                    continue

                user = getattr(amb, "user", None)
                email = (getattr(user, "email", "") or "").strip()
                phone = (getattr(amb, "phone", "") or "").strip()
                if not email and not phone:
                    skipped_count += 1
                    continue

                ba_name = (
                    f"{getattr(user, 'first_name', '') or ''} "
                    f"{getattr(user, 'last_name', '') or ''}"
                ).strip() or "there"
                missing_list = ", ".join(rd.missing_items)

                action_url = (
                    training_url
                    if (
                        training_url
                        and not rd.missing_ica
                        and not rd.missing_wingspan
                        and (rd.missing_brand_cert or rd.missing_docs)
                    )
                    else onboarding_url
                )
                extra_training = (
                    f"\nBrand readiness hub: {training_url}"
                    if training_url
                    and action_url != training_url
                    and (rd.missing_brand_cert or rd.missing_docs)
                    else ""
                )

                brand_prefix = f"{brand_name} " if brand_name else ""
                email_subject = (
                    f"[Spark] Action needed: complete your {brand_prefix}readiness items"
                )
                email_body = (
                    f"Hi {ba_name},\n\n"
                    f"Please complete the following {brand_prefix}readiness items so you are cleared for shifts:\n"
                    "- " + "\n- ".join(rd.missing_items) + "\n\n"
                    f"{where_to_finish('Complete onboarding here', action_url)}{extra_training}\n"
                )
                sms_body = (
                    f"Spark Readiness{f' ({brand_name})' if brand_name else ''}: "
                    f"Please complete: {missing_list}. "
                    f"{where_to_finish('Finish here', action_url)}"
                )

                channels: list[str] = []
                if email and not is_email_suppressed(email):
                    if _send_expiry_email(
                        email,
                        email_subject,
                        email_body,
                        context="readiness_nudge",
                    ):
                        channels.append("email")
                if phone:
                    if _send_expiry_sms(
                        phone,
                        sms_body,
                        ambassador=amb,
                        context="readiness_nudge",
                    ):
                        channels.append("sms")

                if not channels:
                    skipped_count += 1
                    continue

                sent_count += 1
                audit_rows.append(
                    AuditLogEntry(
                        tenant_id=tenant_pk,
                        user_id=actor_pk,
                        user_email=actor_email,
                        is_admin=True,
                        kind=READINESS_NUDGE_KIND,
                        operation=f"bulk:ba:{int(amb.id)}",
                        params={
                            "ambassador_id": int(amb.id),
                            "ambassador_email": email[:254],
                            "tenant_id": tenant_pk,
                            "missing_items": list(rd.missing_items),
                            "channels": channels,
                        },
                        success=True,
                        detail=missing_list[:500],
                    )
                )

            if audit_rows:
                try:
                    AuditLogEntry.objects.bulk_create(audit_rows)
                except Exception:  # noqa: BLE001 — fallback to individual create if needed
                    for entry in audit_rows:
                        try:
                            AuditLogEntry.objects.create(
                                tenant_id=entry.tenant_id,
                                user_id=entry.user_id,
                                user_email=entry.user_email,
                                is_admin=entry.is_admin,
                                kind=entry.kind,
                                operation=entry.operation,
                                params=entry.params,
                                success=entry.success,
                                detail=entry.detail,
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "readiness nudge audit write failed op=%s",
                                entry.operation,
                                exc_info=True,
                            )

            cap_note = (
                f" (capped at {MAX_BULK_READINESS_NUDGE_IDS} per request)"
                if overflow_count > 0
                else ""
            )
            if sent_count > 0:
                noun = "ambassador" if sent_count == 1 else "ambassadors"
                skip_part = f" ({skipped_count} skipped)" if skipped_count > 0 else ""
                msg = f"Sent readiness nudge to {sent_count} {noun}{skip_part}{cap_note}."
            else:
                msg = (
                    "No nudges sent — all selected ambassadors are already ready "
                    f"or lack reachable contact info{cap_note}."
                )

            return BulkReadinessNudgeResponse(
                success=True,
                message=msg,
                sent_count=sent_count,
                skipped_count=skipped_count,
            )

        return await sync_to_async(_send_batch, thread_sensitive=True)()
