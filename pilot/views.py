"""Public HTTP endpoints for Standalone Spark mobile provider submission
(`/api/public/provider-submit/<code>`) and revocable workspace shared links
(`/api/public/workspace-share/<token>`)."""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import sys
import urllib.parse
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from brand_insights.facts import store_identity
from events.cancelled import live_event_q
from events.models import Product
from pilot.costs import quantize_money, recompute_visit_cost_summary
from pilot.models import (
    BrandCostLine,
    BrandOnboardingProgress,
    CanonicalVisit,
    CostEvidenceLink,
    ProviderAssignment,
    ProviderSourceInclusionRule,
    VisitSubmissionSource,
    WorkspaceMembership,
    WorkspaceSharedLink,
)
from pilot.subscriptions import process_stripe_webhook
from pilot.workspaces import resolve_assignment_by_submission_code
from utils import security_log
from utils.db import run_offthread

logger = logging.getLogger(__name__)


_PROVIDER_UPLOAD_MAX_BYTES = 15 * 1024 * 1024
_MAX_PROVIDER_EXPENSE_LINES = 50
_MAX_PROVIDER_RECEIPTS = 20
_MAX_PROVIDER_PHOTOS = 20
_PROVIDER_ALLOWED_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
    "application/pdf",
    "application/octet-stream",
}


def _is_valid_http_proof_url(raw_url: Any) -> bool:
    """Only accept absolute http:// or https:// URLs for user-supplied proof links."""
    if not isinstance(raw_url, str):
        return False
    url = raw_url.strip()
    if not url or len(url) > 2000:
        return False
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _parse_optional_nonneg_int(raw: Any, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer.")
    val = int(raw)
    if val < 0:
        raise ValueError(f"{field_name} must be non-negative.")
    return val


def _pos_inbound_secret_required(settings_obj: Any) -> bool:
    """Fail closed when POS_INBOUND_EMAIL_SECRET is unset outside DEBUG / tests."""
    return (
        not getattr(settings_obj, "DEBUG", False)
        and not getattr(settings_obj, "TESTING", False)
        and "pytest" not in sys.modules
    )


def _persist_provider_uploads(
    files,
    *,
    tenant_id: int,
    code: str,
    bucket_folder: str,
) -> list[str]:
    """Upload external-agency multipart photos/receipts to GCS when configured.

    Returns public GCS URLs (or safe filenames when GCS is unconfigured in local/test
    environments) so VisitSubmissionSource & CostEvidenceLink store durable proof links.
    """
    from utils.gcs import public_url, upload_bytes

    urls: list[str] = []
    safe_code = re.sub(r"[^a-zA-Z0-9_-]", "", str(code or "sub"))[:32] or "sub"
    for f in files[:20]:
        raw_name = getattr(f, "name", None) or "upload.bin"
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", raw_name)[-80:] or "upload.bin"
        ct = (
            (getattr(f, "content_type", None) or "application/octet-stream")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        size = getattr(f, "size", 0) or 0
        if (
            ct not in _PROVIDER_ALLOWED_TYPES
            or size <= 0
            or size > _PROVIDER_UPLOAD_MAX_BYTES
        ):
            urls.append(safe_name)
            continue
        blob_name = (
            f"provider-submissions/tenant-{tenant_id}/{safe_code}/"
            f"{bucket_folder}/{secrets.token_hex(8)}_{safe_name}"
        )
        try:
            data = f.read()
            if not data:
                urls.append(safe_name)
                continue
            upload_bytes(blob_name, data, content_type=ct)
            urls.append(public_url(blob_name, durable=True) or blob_name)
        except Exception:  # noqa: BLE001 — fail open in local/test without GCS creds
            logger.warning(
                "provider upload GCS persist skipped for %s (falling back to filename)",
                safe_name,
                exc_info=True,
            )
            urls.append(safe_name)
    return urls


@csrf_exempt
@require_http_methods(["GET", "POST"])
def public_provider_submission_view(
    request: HttpRequest, code: str
) -> JsonResponse:
    assignment = resolve_assignment_by_submission_code(code)
    if assignment is None:
        return JsonResponse(
            {
                "error": "assignment_unavailable",
                "message": "This submission link is invalid or has been revoked.",
            },
            status=403,
        )

    tenant = assignment.tenant
    provider = assignment.provider

    if request.method == "GET":
        BrandOnboardingProgress.objects.filter(
            tenant=tenant, step_mobile_link_opened=False
        ).update(step_mobile_link_opened=True, updated_at=timezone.now())
        products = [
            {"id": p.id, "name": p.name}
            for p in Product.objects.filter(tenant=tenant).order_by("name")
        ]
        visit_obj = (
            {
                "uuid": str(assignment.canonical_visit.uuid),
                "store_label": assignment.canonical_visit.store_label,
                "address": assignment.canonical_visit.address,
                "city": assignment.canonical_visit.city,
                "state_code": assignment.canonical_visit.state_code,
                "visit_date": assignment.canonical_visit.visit_date.isoformat(),
            }
            if assignment.canonical_visit
            else None
        )
        return JsonResponse(
            {
                "ok": True,
                "submissionCode": assignment.submission_code,
                "submission_code": assignment.submission_code,
                "brandName": tenant.name,
                "brand_name": tenant.name,
                "providerName": provider.name,
                "provider_name": provider.name,
                "scopeType": assignment.scope_type,
                "scope_type": assignment.scope_type,
                "eventTypeId": assignment.event_type_id,
                "programName": (
                    assignment.event_type.name if assignment.event_type else None
                ),
                "program_name": (
                    assignment.event_type.name if assignment.event_type else None
                ),
                "due_date": (
                    assignment.due_date.isoformat() if assignment.due_date else None
                ),
                "visitUuid": (
                    str(assignment.canonical_visit.uuid)
                    if assignment.canonical_visit
                    else None
                ),
                "storeLabel": (
                    assignment.canonical_visit.store_label
                    if assignment.canonical_visit
                    else None
                ),
                "visitDate": (
                    assignment.canonical_visit.visit_date.isoformat()
                    if assignment.canonical_visit
                    else None
                ),
                "visit": visit_obj,
                "allowMultiplePhotos": True,
                "allowMultipleReceipts": True,
                "products": products,
            }
        )

    content_type = (request.content_type or "").lower()
    if content_type.startswith("multipart/form-data"):
        raw_payload = request.POST.get("payload") or "{}"
        try:
            payload = json.loads(raw_payload)
        except ValueError:
            return JsonResponse(
                {"error": "invalid_json", "message": "Invalid multipart payload JSON."},
                status=400,
            )
        uploaded_photos = _persist_provider_uploads(
            request.FILES.getlist("photos"),
            tenant_id=tenant.id,
            code=assignment.submission_code,
            bucket_folder="photos",
        )
        uploaded_receipts = _persist_provider_uploads(
            request.FILES.getlist("receipts"),
            tenant_id=tenant.id,
            code=assignment.submission_code,
            bucket_folder="receipts",
        )
    else:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse(
                {"error": "invalid_json", "message": "Invalid JSON body."},
                status=400,
            )
        uploaded_photos = []
        uploaded_receipts = []

    if not isinstance(payload, dict):
        return JsonResponse(
            {"error": "invalid_json", "message": "Payload must be a JSON object."},
            status=400,
        )

    # Strictly enforce assignment scope — never allow submitting to another
    # program or visit!
    req_visit_uuid = str(payload.get("visitUuid") or "").strip()
    raw_event_type_id = payload.get("eventTypeId")
    req_event_type_id: int | None = None
    if raw_event_type_id is not None and str(raw_event_type_id).strip() != "":
        if isinstance(raw_event_type_id, bool):
            return JsonResponse(
                {"error": "invalid_payload", "message": "Invalid eventTypeId."},
                status=400,
            )
        try:
            req_event_type_id = int(raw_event_type_id)
        except (TypeError, ValueError):
            return JsonResponse(
                {"error": "invalid_payload", "message": "Invalid eventTypeId."},
                status=400,
            )

    new_visit_spec: dict[str, Any] | None = None
    visit: CanonicalVisit | None = None

    if assignment.scope_type == ProviderAssignment.SCOPE_VISIT:
        if assignment.canonical_visit is None:
            return JsonResponse(
                {
                    "error": "invalid_assignment",
                    "message": "Visit assignment has no target visit.",
                },
                status=400,
            )
        if req_visit_uuid and req_visit_uuid != str(
            assignment.canonical_visit.uuid
        ):
            return JsonResponse(
                {
                    "error": "scope_violation",
                    "message": "This link can only submit for its assigned visit.",
                },
                status=403,
            )
        if (
            req_event_type_id is not None
            and assignment.event_type_id is not None
            and req_event_type_id != assignment.event_type_id
        ):
            return JsonResponse(
                {
                    "error": "scope_violation",
                    "message": "This link cannot submit to a different program.",
                },
                status=403,
            )
        visit = assignment.canonical_visit
    else:
        if req_visit_uuid:
            return JsonResponse(
                {
                    "error": "scope_violation",
                    "message": "Program submission links cannot overwrite arbitrary visit UUIDs.",
                },
                status=403,
            )
        if (
            req_event_type_id is not None
            and assignment.event_type_id is not None
            and req_event_type_id != assignment.event_type_id
        ):
            return JsonResponse(
                {
                    "error": "scope_violation",
                    "message": "This link is restricted to its assigned program.",
                },
                status=403,
            )
        raw_date = str(
            payload.get("visitDate") or payload.get("visit_date") or ""
        ).strip()
        try:
            visit_date = (
                date.fromisoformat(raw_date)
                if raw_date
                else timezone.now().date()
            )
        except (TypeError, ValueError):
            return JsonResponse(
                {
                    "error": "invalid_payload",
                    "message": "visitDate must be a valid ISO date (YYYY-MM-DD).",
                },
                status=400,
            )
        store_name = str(
            payload.get("storeName")
            or payload.get("store_banner")
            or ""
        ).strip()
        store_num = str(payload.get("store_number") or "").strip()
        if store_name and store_num and f"#{store_num}" not in store_name:
            store_name = f"{store_name} #{store_num}"
        address = str(payload.get("address") or "").strip()
        city = str(payload.get("city") or "").strip()
        state_code = str(
            payload.get("stateCode") or payload.get("state") or ""
        ).strip().upper()
        if not store_name and not address:
            return JsonResponse(
                {
                    "error": "missing_store",
                    "message": "Store name or address is required.",
                },
                status=400,
            )
        s_key, s_label, c_key, c_label = store_identity(
            store_name, address, city, state_code
        )
        shift_label = str(payload.get("shift_key") or "default").strip() or "default"
        new_visit_spec = {
            "store_key": s_key,
            "store_label": s_label,
            "chain_key": c_key,
            "chain_label": c_label,
            "store_number": store_num,
            "address": address,
            "city": city,
            "state_code": state_code,
            "market": city or state_code,
            "visit_date": visit_date,
            "shift_key": (
                f"mobile:{assignment.submission_code}:{shift_label}:"
                f"{timezone.now().strftime('%H%M%S')}"
            ),
        }

    raw_photos = payload.get("photos")
    if raw_photos is not None and not isinstance(raw_photos, list):
        return JsonResponse(
            {"error": "invalid_payload", "message": "photos must be a list."},
            status=400,
        )
    raw_receipts = payload.get("receipts")
    if raw_receipts is not None and not isinstance(raw_receipts, list):
        return JsonResponse(
            {"error": "invalid_payload", "message": "receipts must be a list."},
            status=400,
        )

    photos_from_json = isinstance(raw_photos, list)
    receipts_from_json = isinstance(raw_receipts, list)
    photos = list(raw_photos) if photos_from_json else list(uploaded_photos)
    receipts = list(raw_receipts) if receipts_from_json else list(uploaded_receipts)

    if len(photos) > _MAX_PROVIDER_PHOTOS:
        return JsonResponse(
            {
                "error": "too_many_photos",
                "message": f"At most {_MAX_PROVIDER_PHOTOS} photos are allowed per submission.",
            },
            status=400,
        )
    if len(receipts) > _MAX_PROVIDER_RECEIPTS:
        return JsonResponse(
            {
                "error": "too_many_receipts",
                "message": f"At most {_MAX_PROVIDER_RECEIPTS} receipts are allowed per submission.",
            },
            status=400,
        )
    if photos_from_json:
        for photo_url in photos:
            if not _is_valid_http_proof_url(photo_url):
                return JsonResponse(
                    {
                        "error": "invalid_proof_url",
                        "message": "Photo URLs must use http:// or https://.",
                    },
                    status=400,
                )
    if receipts_from_json:
        for rec_url in receipts:
            if not _is_valid_http_proof_url(rec_url):
                return JsonResponse(
                    {
                        "error": "invalid_proof_url",
                        "message": "Receipt proof_url values must use http:// or https://.",
                    },
                    status=400,
                )
    else:
        for rec_url in receipts:
            if isinstance(rec_url, str) and ":" in rec_url and not _is_valid_http_proof_url(rec_url):
                return JsonResponse(
                    {
                        "error": "invalid_proof_url",
                        "message": "Receipt proof_url values must use http:// or https://.",
                    },
                    status=400,
                )

    samples_raw = (
        payload.get("samplesDistributed")
        if payload.get("samplesDistributed") is not None
        else payload.get("samples_distributed")
    )
    consumers_raw = (
        payload.get("consumersSampled")
        if payload.get("consumersSampled") is not None
        else payload.get("consumers_sampled")
    )
    observed_units_raw = (
        payload.get("repObservedUnits")
        if payload.get("repObservedUnits") is not None
        else payload.get("rep_observed_units")
    )
    try:
        samples_val = _parse_optional_nonneg_int(samples_raw, "samplesDistributed")
        consumers_val = _parse_optional_nonneg_int(consumers_raw, "consumersSampled")
        observed_units_val = _parse_optional_nonneg_int(
            observed_units_raw, "repObservedUnits"
        )
    except (TypeError, ValueError) as exc:
        return JsonResponse(
            {"error": "invalid_payload", "message": str(exc)},
            status=400,
        )

    notes = str(payload.get("notes") or "").strip()

    raw_expense_lines = payload.get("expense_lines")
    if raw_expense_lines is not None and not isinstance(raw_expense_lines, list):
        return JsonResponse(
            {"error": "invalid_payload", "message": "expense_lines must be a list."},
            status=400,
        )
    expense_lines = list(raw_expense_lines) if isinstance(raw_expense_lines, list) else []
    if payload.get("productSpend") is not None:
        expense_lines = [
            {
                "category": "product",
                "amount": payload["productSpend"],
                "description": f"{provider.name} mobile field product spend",
                "is_itemized": bool(payload.get("receiptsItemized", True)),
            },
            *expense_lines,
        ]
    if len(expense_lines) > _MAX_PROVIDER_EXPENSE_LINES:
        return JsonResponse(
            {
                "error": "too_many_expense_lines",
                "message": (
                    f"At most {_MAX_PROVIDER_EXPENSE_LINES} expense lines are allowed per submission."
                ),
            },
            status=400,
        )

    parsed_expenses: list[dict[str, Any]] = []
    for exp in expense_lines:
        if not isinstance(exp, dict):
            return JsonResponse(
                {
                    "error": "invalid_payload",
                    "message": "Each expense_lines entry must be an object.",
                },
                status=400,
            )
        if exp.get("amount") is None:
            continue
        if isinstance(exp.get("amount"), bool):
            return JsonResponse(
                {
                    "error": "invalid_payload",
                    "message": "Expense amount must be a valid decimal number.",
                },
                status=400,
            )
        try:
            raw_dec = Decimal(str(exp["amount"]))
            if not raw_dec.is_finite() or raw_dec < Decimal("0.00"):
                raise ValueError("Expense amount must be a non-negative finite number.")
            spend_amt = quantize_money(raw_dec)
        except (ValueError, TypeError, InvalidOperation):
            return JsonResponse(
                {
                    "error": "invalid_payload",
                    "message": "Expense amount must be a valid non-negative decimal number.",
                },
                status=400,
            )
        line_proof_url = exp.get("proof_url") or exp.get("proofUrl")
        if line_proof_url is not None and str(line_proof_url).strip() != "":
            if not _is_valid_http_proof_url(line_proof_url):
                return JsonResponse(
                    {
                        "error": "invalid_proof_url",
                        "message": "Expense proof_url must use http:// or https://.",
                    },
                    status=400,
                )
            line_proof_url = str(line_proof_url).strip()[:500]
        else:
            line_proof_url = None
        cat_raw = str(exp.get("category") or "product").strip().lower()
        cat = (
            BrandCostLine.CAT_SUPPLIES
            if cat_raw in {"supplies", "supply_kit"}
            else BrandCostLine.CAT_PRODUCT
        )
        parsed_expenses.append(
            {
                "category": cat,
                "cat_raw": cat_raw,
                "amount": spend_amt,
                "description": str(
                    exp.get("description")
                    or f"{provider.name} mobile field {cat_raw} spend"
                )[:255],
                "is_itemized": bool(exp.get("is_itemized", True)),
                "proof_url": line_proof_url,
            }
        )

    rule = ProviderSourceInclusionRule.objects.filter(
        tenant=tenant, provider=provider
    ).first()
    excluded = bool(rule and not rule.include_in_combined_reporting)

    with transaction.atomic():
        if visit is None:
            assert new_visit_spec is not None
            visit = CanonicalVisit.objects.create(
                tenant=tenant,
                primary_provider=provider,
                event_type=assignment.event_type,
                status=CanonicalVisit.STATUS_NEEDS_REVIEW,
                **new_visit_spec,
            )

        sub = VisitSubmissionSource.objects.create(
            tenant=tenant,
            canonical_visit=visit,
            provider=provider,
            source_kind=VisitSubmissionSource.KIND_WALKUP_CHECKIN,
            recap_status=VisitSubmissionSource.RECAP_SUBMITTED,
            exclude_from_aggregates=excluded,
            samples_distributed=samples_val,
            consumers_sampled=consumers_val,
            rep_observed_units=observed_units_val,
            sku_breakdown=payload.get("skuBreakdown") or [],
            notes=notes,
            raw_row={"photos": photos, "receipts": receipts, **payload},
        )

        # All field submissions leave approved=False / needs_review until brand/admin review!
        visit.status = CanonicalVisit.STATUS_NEEDS_REVIEW
        visit.samples_distributed = sub.samples_distributed
        visit.consumers_sampled = sub.consumers_sampled
        visit.rep_observed_units = sub.rep_observed_units
        visit.total_engagements = sub.consumers_sampled
        visit.save(
            update_fields=[
                "status",
                "samples_distributed",
                "consumers_sampled",
                "rep_observed_units",
                "total_engagements",
                "updated_at",
            ]
        )

        for exp in parsed_expenses:
            spend_amt = exp["amount"]
            line_receipts = (
                [exp["proof_url"], *receipts] if exp["proof_url"] else receipts
            )
            line = BrandCostLine.objects.create(
                tenant=tenant,
                canonical_visit=visit,
                provider=provider,
                category=exp["category"],
                source_type=BrandCostLine.SOURCE_EXPENSE_RECEIPT,
                description=exp["description"],
                amount=spend_amt,
                is_confirmed_zero=spend_amt == Decimal("0.00"),
                settlement_status=BrandCostLine.SETTLEMENT_ESTIMATED,
                evidence_status=(
                    BrandCostLine.EVIDENCE_SUPPORTED
                    if line_receipts or spend_amt == Decimal("0.00")
                    else BrandCostLine.EVIDENCE_MISSING
                ),
            )
            for idx, rec_url in enumerate(line_receipts, start=1):
                CostEvidenceLink.objects.create(
                    cost_line=line,
                    proof_url=str(rec_url)[:500],
                    label=f"Mobile receipt #{idx}",
                    verified_amount=spend_amt if len(line_receipts) == 1 else None,
                    is_itemized=exp["is_itemized"],
                )
        if parsed_expenses:
            recompute_visit_cost_summary(visit)

        progress = BrandOnboardingProgress.objects.filter(tenant=tenant).first()
        if progress is not None:
            update_fields = ["updated_at"]
            if not progress.step_mobile_link_opened:
                progress.step_mobile_link_opened = True
                update_fields.append("step_mobile_link_opened")
            if progress.first_visit_id is None:
                progress.first_visit = visit
                update_fields.append("first_visit")
            if len(update_fields) > 1:
                progress.save(update_fields=update_fields)

    return JsonResponse(
        {
            "ok": True,
            "visitUuid": str(visit.uuid),
            "visit_uuid": str(visit.uuid),
            "submissionUuid": str(sub.uuid),
            "submission_uuid": str(sub.uuid),
            "status": visit.status,
            "photoCount": len(photos),
            "receiptCount": len(receipts),
        }
    )


@csrf_exempt
@require_http_methods(["GET"])
def public_workspace_shared_link_view(
    request: HttpRequest, token: str
) -> JsonResponse:
    link = (
        WorkspaceSharedLink.objects.select_related(
            "tenant", "canonical_visit", "created_by_membership"
        )
        .filter(token=(token or "").strip())
        .first()
    )
    if link is None:
        return JsonResponse(
            {"error": "not_found", "message": "Shared link not found."},
            status=404,
        )
    security_log.note_record(link)
    if link.revoked_at is not None:
        return JsonResponse(
            {
                "error": "revoked",
                "message": "This shared link has been revoked.",
            },
            status=403,
        )
    if (
        link.created_by_membership is not None
        and link.created_by_membership.status
        != WorkspaceMembership.STATUS_ACTIVE
    ):
        return JsonResponse(
            {
                "error": "revoked",
                "message": "Access for the workspace member who issued this link was revoked.",
            },
            status=403,
        )
    if link.expires_at < timezone.now():
        return JsonResponse(
            {"error": "expired", "message": "This shared link has expired."},
            status=410,
        )

    if link.canonical_visit is not None:
        v = link.canonical_visit
        # The visit leaves with its request, set on it or on its event.
        if not CanonicalVisit.objects.filter(
            live_event_q(""), live_event_q("event__"), pk=v.pk
        ).exists():
            return JsonResponse(
                {"error": "not_found", "message": "Shared link not found."},
                status=404,
            )
        return JsonResponse(
            {
                "ok": True,
                "resourceType": link.resource_type,
                "brandName": link.tenant.name,
                "visit": {
                    "uuid": str(v.uuid),
                    "storeLabel": v.store_label,
                    "visitDate": v.visit_date.isoformat(),
                    "samplesDistributed": v.samples_distributed,
                    "consumersSampled": v.consumers_sampled,
                    "repObservedUnits": v.rep_observed_units,
                },
            }
        )

    return JsonResponse(
        {
            "ok": True,
            "resourceType": link.resource_type,
            "brandName": link.tenant.name,
            "reportParams": link.report_params,
        }
    )


def _stripe_billing_webhook_sync(request: HttpRequest) -> JsonResponse:
    """Signed Stripe Billing webhook endpoint (`/api/public/stripe-billing/webhook`).
    Verifies HMAC signature + timestamp tolerance, enforces test-vs-live safety,
    deduplicates replayed event IDs, and ignores stale out-of-order deliveries."""
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")
    try:
        outcome = process_stripe_webhook(request.body, sig_header)
        return JsonResponse(outcome, status=200)
    except PermissionError as exc:
        return JsonResponse(
            {"ok": False, "error": "billing_mode_violation", "message": str(exc)},
            status=403,
        )
    except ValueError as exc:
        return JsonResponse(
            {"ok": False, "error": "invalid_webhook", "message": str(exc)},
            status=400,
        )


@csrf_exempt
@require_http_methods(["POST"])
async def stripe_billing_webhook_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for signed Stripe Billing webhooks."""
    return await run_offthread(_stripe_billing_webhook_sync, request)


def _public_pos_feed_drop_sync(request: HttpRequest, token: str) -> JsonResponse:
    """Inbound automated POS CSV drop for a ``PosFeedConfig.ingest_token``.

    POST JSON ``{csvText|csv_text, filename?, fromEmail?, messageId?}`` or
    multipart form with a ``file`` / ``csv`` upload. Optionally processes
    immediately (``process=true``) so brands don't wait for the hourly cron.
    """
    from pilot.ingest import enqueue_pos_feed_drop, process_pos_feed_drop
    from pilot.models import PosFeedConfig

    cfg = PosFeedConfig.objects.filter(ingest_token=token).first()
    if cfg is None or not cfg.enabled:
        return JsonResponse(
            {
                "error": "invalid_token",
                "message": "This POS feed token is invalid or disabled.",
            },
            status=403,
        )

    if request.method == "GET":
        return JsonResponse(
            {
                "ok": True,
                "brandName": cfg.tenant.name,
                "retailerBanner": cfg.retailer_banner,
                "presetKey": cfg.preset_key,
                "sourceKind": cfg.source_kind,
                "enabled": cfg.enabled,
            }
        )

    csv_text = ""
    filename = "pos.csv"
    from_email = ""
    message_id = ""
    process_now = False

    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse(
                {"error": "invalid_json", "message": "Body must be JSON."},
                status=400,
            )
        if not isinstance(payload, dict):
            return JsonResponse(
                {"error": "invalid_json", "message": "Body must be a JSON object."},
                status=400,
            )
        csv_text = str(
            payload.get("csvText")
            or payload.get("csv_text")
            or payload.get("csv")
            or ""
        )
        filename = str(payload.get("filename") or payload.get("fileName") or "pos.csv")
        from_email = str(
            payload.get("fromEmail") or payload.get("from_email") or ""
        )
        message_id = str(
            payload.get("messageId") or payload.get("message_id") or ""
        )
        process_now = str(payload.get("process") or "").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    else:
        uploaded = request.FILES.get("file") or request.FILES.get("csv")
        if uploaded is not None:
            filename = getattr(uploaded, "name", None) or "pos.csv"
            csv_text = uploaded.read().decode("utf-8", errors="replace")
        else:
            csv_text = (
                request.POST.get("csvText")
                or request.POST.get("csv_text")
                or request.POST.get("csv")
                or ""
            )
            filename = request.POST.get("filename") or filename
        from_email = request.POST.get("fromEmail") or request.POST.get("from_email") or ""
        message_id = (
            request.POST.get("messageId") or request.POST.get("message_id") or ""
        )
        process_now = str(
            request.POST.get("process") or request.GET.get("process") or ""
        ).lower() in {"1", "true", "yes", "on"}

    try:
        drop = enqueue_pos_feed_drop(
            ingest_token=token,
            csv_text=csv_text,
            filename=filename,
            from_email=from_email,
            message_id=message_id,
        )
    except PermissionError as exc:
        return JsonResponse({"error": "forbidden", "message": str(exc)}, status=403)
    except ValueError as exc:
        return JsonResponse({"error": "invalid_payload", "message": str(exc)}, status=400)

    if process_now and drop.status == drop.STATUS_PENDING:
        drop = process_pos_feed_drop(drop)

    return JsonResponse(
        {
            "ok": True,
            "dropUuid": str(drop.uuid),
            "status": drop.status,
            "filename": drop.filename,
            "salesImportUuid": (
                str(drop.sales_import.uuid) if drop.sales_import_id else None
            ),
            "errorMessage": drop.error_message or None,
            "matchedRows": (
                drop.sales_import.matched_rows if drop.sales_import_id else None
            ),
            "unmatchedRows": (
                drop.sales_import.unmatched_rows if drop.sales_import_id else None
            ),
        }
    )


@csrf_exempt
@require_http_methods(["GET", "POST"])
async def public_pos_feed_drop_view(request: HttpRequest, token: str) -> JsonResponse:
    """Async off-thread wrapper for automated POS CSV drops."""
    return await run_offthread(_public_pos_feed_drop_sync, request, token)


def _public_pos_feed_inbound_email_sync(request: HttpRequest) -> JsonResponse:
    """POST `/api/public/pos-feed/inbound-email`.

    Accepts forwarded POS CSV emails from Postmark, Resend, SendGrid, Mailgun,
    or raw RFC 822 MIME payloads addressed to ``pos+<ingest_token>@...``.
    """
    from django.conf import settings

    from pilot.pos_inbound_email import (
        ingest_parsed_pos_email,
        parse_inbound_pos_email_request,
    )

    configured_secret = (
        getattr(settings, "POS_INBOUND_EMAIL_SECRET", "") or ""
    ).strip()
    if not configured_secret:
        if _pos_inbound_secret_required(settings):
            return JsonResponse(
                {
                    "error": "service_unavailable",
                    "message": "POS inbound email secret is not configured.",
                },
                status=503,
            )
    else:
        supplied = (
            request.headers.get("X-Pos-Inbound-Secret")
            or request.GET.get("secret")
            or ""
        ).strip()
        if not supplied or not hmac.compare_digest(supplied, configured_secret):
            return JsonResponse(
                {"error": "forbidden", "message": "Invalid inbound email secret."},
                status=403,
            )

    process_now = str(request.GET.get("process") or "true").lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    try:
        parsed = parse_inbound_pos_email_request(request)
        summary = ingest_parsed_pos_email(parsed, process_now=process_now)
    except PermissionError as exc:
        return JsonResponse({"error": "forbidden", "message": str(exc)}, status=403)
    except ValueError as exc:
        return JsonResponse(
            {"error": "invalid_payload", "message": str(exc)}, status=400
        )

    return JsonResponse(summary)


@csrf_exempt
@require_http_methods(["POST"])
async def public_pos_feed_inbound_email_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for forwarded POS CSV inbound email."""
    return await run_offthread(_public_pos_feed_inbound_email_sync, request)


def _public_sandbox_brand_sync(request: HttpRequest) -> JsonResponse:
    """GET `/api/public/sandbox-brand` — public read-only Sample Brand Sandbox.

    Returns the deterministic, 100% fictional Meadowlark Botanicals dataset with
    zero database queries and zero real tenant data. Protected against floods by
    the ``public`` IP rate-limit tier in :mod:`utils.abuse.middleware`.
    """
    if request.method != "GET":
        return JsonResponse({"error": "method_not_allowed"}, status=405)

    from pilot.sandbox import build_sandbox_sample_brand

    resp = JsonResponse(build_sandbox_sample_brand())
    resp["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    return resp


async def public_sandbox_brand_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for the public read-only Sample Brand Sandbox."""
    return await run_offthread(_public_sandbox_brand_sync, request)


def _mask_share_token(token: str) -> str:
    clean = (token or "").strip()
    if len(clean) <= 12:
        return "••••••••"
    return f"{clean[:8]}…{clean[-4:]}"


def _serialize_workspace_share_link(link: WorkspaceSharedLink, *, now) -> dict[str, Any]:
    if link.revoked_at is not None:
        status = "revoked"
    elif link.expires_at < now:
        status = "expired"
    else:
        status = "active"

    visit = link.canonical_visit
    params = link.report_params if isinstance(link.report_params, dict) else {}
    label = str(params.get("label") or params.get("title") or "").strip()
    if not label and visit is not None:
        label = (
            f"{visit.store_label} ({visit.visit_date.isoformat()})"
            if visit.store_label and visit.visit_date
            else (visit.store_label or "Visit recap")
        )
    if not label:
        label = link.get_resource_type_display()

    creator = link.created_by
    creator_name = ""
    if creator is not None:
        creator_name = (
            f"{getattr(creator, 'first_name', '') or ''} {getattr(creator, 'last_name', '') or ''}".strip()
            or getattr(creator, "email", "")
            or ""
        )

    return {
        "id": str(link.id),
        "uuid": str(link.uuid),
        "resourceType": link.resource_type,
        "label": label,
        "tokenPreview": _mask_share_token(link.token),
        "status": status,
        "createdAt": link.created_at.isoformat() if link.created_at else None,
        "expiresAt": link.expires_at.isoformat() if link.expires_at else None,
        "revokedAt": link.revoked_at.isoformat() if link.revoked_at else None,
        "createdBy": creator_name,
    }


def _resolve_share_link_tenant(raw_ref: str):
    import uuid as _uuid_mod

    from tenants.models import Tenant

    text = (raw_ref or "").strip()
    if not text:
        return None
    if text.isdigit():
        return Tenant.objects.filter(pk=int(text)).first()
    try:
        parsed_uuid = _uuid_mod.UUID(text)
    except (ValueError, TypeError, AttributeError):
        return Tenant.objects.filter(slug__iexact=text).first()
    return Tenant.objects.filter(uuid=parsed_uuid).first()


def _workspace_share_links_sync(request: HttpRequest) -> JsonResponse:
    """GET `/api/pilot/workspace-share-links?tenantUuid=...` — list active/recent
    revocable shared links without ever exposing raw secret tokens."""
    from pilot.permissions import resolve_workspace_access
    from tenants.brand_kit_studio import _authenticated_user

    user = _authenticated_user(request)
    if user is None:
        resp = JsonResponse(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    raw_tenant = (
        request.GET.get("tenantUuid")
        or request.GET.get("tenantId")
        or request.GET.get("tenant")
        or ""
    ).strip()
    tenant = _resolve_share_link_tenant(raw_tenant)
    if tenant is None:
        resp = JsonResponse(
            {"ok": False, "error": "tenant_not_found", "message": "Workspace not found."},
            status=404,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    try:
        access = resolve_workspace_access(user, tenant=tenant, request=request)
    except PermissionError as exc:
        resp = JsonResponse(
            {"ok": False, "error": "forbidden", "message": str(exc)},
            status=403,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    if not access.can_view_brand_consolidated:
        resp = JsonResponse(
            {
                "ok": False,
                "error": "forbidden",
                "message": "Only brand workspace members can view shared links.",
            },
            status=403,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    now = timezone.now()
    links = list(
        WorkspaceSharedLink.objects.select_related("canonical_visit", "created_by")
        .filter(tenant=tenant)
        .order_by("-created_at", "-id")[:100]
    )
    resp = JsonResponse(
        {
            "ok": True,
            "tenantUuid": str(tenant.uuid),
            "links": [_serialize_workspace_share_link(link, now=now) for link in links],
        }
    )
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_http_methods(["GET"])
async def workspace_share_links_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for listing revocable workspace shared links."""
    return await run_offthread(_workspace_share_links_sync, request)


def _revoke_workspace_share_link_sync(
    request: HttpRequest, link_id: str
) -> JsonResponse:
    """POST `/api/pilot/workspace-share-links/<id>/revoke` — revoke a shared link
    by numeric id or UUID, reusing ``pilot.workspaces.revoke_workspace_shared_link``."""
    import uuid as _uuid_mod

    from pilot.permissions import resolve_workspace_access
    from pilot.workspaces import revoke_workspace_shared_link
    from tenants.brand_kit_studio import _authenticated_user

    user = _authenticated_user(request)
    if user is None:
        resp = JsonResponse(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    ref = (link_id or "").strip()
    link: WorkspaceSharedLink | None = None
    qs = WorkspaceSharedLink.objects.select_related(
        "tenant", "canonical_visit", "created_by"
    )
    if ref.isdigit():
        link = qs.filter(id=int(ref)).first()
    else:
        try:
            parsed_uuid = _uuid_mod.UUID(ref)
        except (ValueError, TypeError, AttributeError):
            parsed_uuid = None
        if parsed_uuid is not None:
            link = qs.filter(uuid=parsed_uuid).first()

    if link is None:
        resp = JsonResponse(
            {"ok": False, "error": "not_found", "message": "Shared link not found."},
            status=404,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    try:
        access = resolve_workspace_access(user, tenant=link.tenant, request=request)
        if link.revoked_at is None:
            link = revoke_workspace_shared_link(access, token=link.token)
            link = qs.filter(id=link.id).first() or link
        elif not access.is_brand_admin and not access.can_edit_brand_ops:
            raise PermissionError(
                "Only brand administrators or reviewers can revoke shared links."
            )
    except PermissionError as exc:
        resp = JsonResponse(
            {"ok": False, "error": "forbidden", "message": str(exc)},
            status=403,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp
    except ValueError as exc:
        resp = JsonResponse(
            {"ok": False, "error": "not_found", "message": str(exc)},
            status=404,
        )
        resp["Cache-Control"] = "private, no-store"
        return resp

    resp = JsonResponse(
        {
            "ok": True,
            "link": _serialize_workspace_share_link(link, now=timezone.now()),
        }
    )
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_http_methods(["POST"])
async def revoke_workspace_share_link_view(
    request: HttpRequest, link_id: str
) -> JsonResponse:
    """Async off-thread wrapper for revoking a workspace shared link."""
    return await run_offthread(_revoke_workspace_share_link_sync, request, link_id)
