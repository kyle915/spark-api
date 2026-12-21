"""Admin-only REST endpoint for Ignite cross-tenant morning ops triage.

Mounted at ``GET /api/admin/ops-triage``.
Strictly gated to Ignite platform admins (:func:`user_grants_ignite_admin`).

Aggregates every actionable ops queue across all active brands in 5 batched
``GROUP BY`` queries (zero N+1 loops, zero DB migrations) so ops managers can
see overdue approvals, recaps needing review, pending walk-ups, and consumer
receipts awaiting review/payout across all workspaces at once — and jump
straight into any brand's queue in one click.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Count, Min, Q
from django.db.models.functions import Coalesce
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent
from events.admin_payloads import APPROVAL_SLUGS, _status_q
from events.models import Request
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import CustomRecap, Recap
from receipts.models import ConsumerReceipt
from tenants.brand_kit_studio import _authenticated_user
from tenants.models import ARCHIVED_NAME_PREFIX, Tenant
from tenants.types import _tenant_image_url
from utils.db import run_offthread
from utils.graphql.permissions import user_grants_ignite_admin

_KIND_PRIORITY: dict[str, int] = {
    "approval": 0,
    "recap": 1,
    "walkup": 2,
    "receipt": 3,
}

_KIND_TARGET_PATH: dict[str, str] = {
    "approval": "/approvals",
    "recap": "/recaps/list?status=pending",
    "walkup": "/walkups",
    "receipt": "/receipts",
}


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def format_age_label(age_hours: float | None) -> str:
    """Format a pending item's age in hours as a concise label (e.g. '5d', '18h', '45m', '<1m')."""
    if age_hours is None:
        return ""
    hours = max(0.0, float(age_hours))
    if hours >= 24.0:
        return f"{int(hours // 24)}d"
    if hours >= 1.0:
        return f"{int(hours)}h"
    minutes = int(hours * 60)
    if minutes < 1:
        return "<1m"
    return f"{minutes}m"


def _record_oldest(
    oldest_by_tid: dict[int, dict[str, datetime]],
    tid: int,
    kind: str,
    ts: datetime | None,
) -> None:
    dt = _to_utc(ts)
    if dt is None:
        return
    per_kind = oldest_by_tid[tid]
    prev = per_kind.get(kind)
    if prev is None or dt < prev:
        per_kind[kind] = dt


def _is_overdue_candidate(
    kind: str, dt: datetime, *, cutoff72: datetime, cutoff24: datetime
) -> bool:
    if kind == "approval":
        return dt <= cutoff72
    if kind == "recap":
        return dt <= cutoff24
    return False


def _pick_oldest_pending(
    per_kind: dict[str, datetime] | None,
    *,
    now: datetime,
) -> tuple[dict, datetime | None, bool]:
    """Select the single oldest actionable item for one brand.

    Prefers strictly older timestamps; on exact ties prefers overdue
    approvals/recaps, then queue priority (approval > recap > walkup > receipt).
    """
    empty = {
        "oldestPendingAt": None,
        "oldestPendingHours": None,
        "oldestPendingAgeLabel": "",
        "oldestPendingKind": None,
        "oldestPendingTargetPath": None,
    }
    if not per_kind:
        return empty, None, False

    now_utc = _to_utc(now)
    assert now_utc is not None
    cutoff72 = now_utc - timedelta(hours=72)
    cutoff24 = now_utc - timedelta(hours=24)

    best_kind: str | None = None
    best_dt: datetime | None = None
    best_overdue = False
    best_rank: tuple[datetime, int, int] | None = None

    for kind, raw_dt in per_kind.items():
        if kind not in _KIND_PRIORITY:
            continue
        dt = _to_utc(raw_dt)
        if dt is None:
            continue
        is_overdue = _is_overdue_candidate(
            kind, dt, cutoff72=cutoff72, cutoff24=cutoff24
        )
        rank = (dt, 0 if is_overdue else 1, _KIND_PRIORITY[kind])
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_kind = kind
            best_dt = dt
            best_overdue = is_overdue

    if best_kind is None or best_dt is None:
        return empty, None, False

    raw_hours = max(0.0, (now_utc - best_dt).total_seconds() / 3600.0)
    return (
        {
            "oldestPendingAt": best_dt.isoformat(),
            "oldestPendingHours": round(raw_hours, 1),
            "oldestPendingAgeLabel": format_age_label(raw_hours),
            "oldestPendingKind": best_kind,
            "oldestPendingTargetPath": _KIND_TARGET_PATH[best_kind],
        },
        best_dt,
        best_overdue,
    )


def _pick_global_oldest_item(
    returned_brands: list[dict],
    oldest_meta_by_uuid: dict[str, tuple[datetime | None, bool]],
) -> dict | None:
    """Pick the single oldest outstanding item across all returned brands."""
    best_brand: dict | None = None
    best_rank: tuple[datetime, int, int, int, str] | None = None

    for brand in returned_brands:
        dt, is_overdue = oldest_meta_by_uuid.get(brand["uuid"], (None, False))
        kind = brand.get("oldestPendingKind")
        if dt is None or kind not in _KIND_PRIORITY:
            continue
        rank = (
            dt,
            0 if is_overdue else 1,
            _KIND_PRIORITY[kind],
            -int(brand.get("urgencyScore") or 0),
            (brand.get("name") or "").lower(),
        )
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_brand = brand

    if best_brand is None:
        return None

    return {
        "tenantUuid": best_brand["uuid"],
        "tenantId": best_brand["id"],
        "tenantName": best_brand["name"],
        "tenantSlug": best_brand["tenantSlug"],
        "requestUrlName": best_brand["requestUrlName"],
        "logo": best_brand["logo"],
        "checkinCode": best_brand["checkinCode"],
        "oldestPendingAt": best_brand["oldestPendingAt"],
        "oldestPendingHours": best_brand["oldestPendingHours"],
        "oldestPendingAgeLabel": best_brand["oldestPendingAgeLabel"],
        "oldestPendingKind": best_brand["oldestPendingKind"],
        "targetPath": best_brand["oldestPendingTargetPath"],
    }


def _empty_bucket() -> dict[str, int]:
    return {
        "pendingApprovals": 0,
        "overdueApprovals72h": 0,
        "recapsNeedsReview": 0,
        "overdueRecaps24h": 0,
        "pendingWalkups": 0,
        "pendingReceipts": 0,
        "awaitingPayoutReceipts": 0,
    }


def _build_triage_querysets(*, cutoff72: datetime, cutoff24: datetime):
    """Build the 5 batched GROUP BY querysets (exposed for SQL compilation tests)."""
    approval_qs = (
        Request.objects.filter(deleted_at__isnull=True, tenant_id__isnull=False)
        .filter(_status_q(*APPROVAL_SLUGS))
        .values("tenant_id")
        .annotate(
            pending=Count("pk"),
            overdue=Count("pk", filter=Q(created_at__lte=cutoff72)),
            oldest=Min("created_at"),
        )
    )
    legacy_recap_qs = (
        Recap.objects.filter(
            legacy_filed_q(),
            approved=False,
            archived_at__isnull=True,
            event__tenant_id__isnull=False,
        )
        .values("event__tenant_id")
        .annotate(
            pending=Count("pk"),
            overdue=Count(
                "pk",
                filter=Q(submited_at__lte=cutoff24)
                | Q(submited_at__isnull=True, created_at__lte=cutoff24),
            ),
            oldest=Min(Coalesce("submited_at", "created_at")),
        )
    )
    custom_recap_qs = (
        CustomRecap.objects.filter(
            custom_filed_q(),
            approved=False,
            archived_at__isnull=True,
            event__tenant_id__isnull=False,
        )
        .values("event__tenant_id")
        .annotate(
            pending=Count("pk"),
            overdue=Count(
                "pk",
                filter=Q(submitted_at__lte=cutoff24)
                | Q(submitted_at__isnull=True, created_at__lte=cutoff24),
            ),
            oldest=Min(Coalesce("submitted_at", "created_at")),
        )
    )
    walkup_qs = (
        AmbassadorEvent.objects.filter(
            source=AmbassadorEvent.SOURCE_WALKUP,
            is_approved=False,
            tenant_id__isnull=False,
        )
        .values("tenant_id")
        .annotate(
            pending=Count("pk"),
            oldest=Min("created_at"),
        )
    )
    receipt_qs = (
        ConsumerReceipt.objects.filter(
            status__in=(
                ConsumerReceipt.STATUS_PENDING,
                ConsumerReceipt.STATUS_VALIDATED,
            ),
            paid_at__isnull=True,
            tenant_id__isnull=False,
        )
        .values("tenant_id")
        .annotate(
            pending=Count("pk", filter=Q(status=ConsumerReceipt.STATUS_PENDING)),
            awaiting_payout=Count(
                "pk",
                filter=Q(
                    status=ConsumerReceipt.STATUS_VALIDATED,
                    paid_at__isnull=True,
                ),
            ),
            oldest=Min("submitted_at"),
        )
    )
    return approval_qs, legacy_recap_qs, custom_recap_qs, walkup_qs, receipt_qs


def get_cross_tenant_ops_triage(*, now=None, limit: int = 25) -> dict:
    """Compute cross-tenant actionable queue counts across active brands."""
    now_utc = _to_utc(now or timezone.now())
    assert now_utc is not None
    cutoff72 = now_utc - timedelta(hours=72)
    cutoff24 = now_utc - timedelta(hours=24)

    by_tid: dict[int, dict[str, int]] = defaultdict(_empty_bucket)
    oldest_by_tid: dict[int, dict[str, datetime]] = defaultdict(dict)

    (
        approval_rows,
        legacy_recap_rows,
        custom_recap_rows,
        walkup_rows,
        receipt_rows,
    ) = _build_triage_querysets(cutoff72=cutoff72, cutoff24=cutoff24)

    # 1. Requests waiting on approval + >72h SLA breaches
    for row in approval_rows:
        tid = row["tenant_id"]
        if tid is None:
            continue
        tid_int = int(tid)
        pending = int(row["pending"] or 0)
        bucket = by_tid[tid_int]
        bucket["pendingApprovals"] += pending
        bucket["overdueApprovals72h"] += int(row["overdue"] or 0)
        if pending > 0:
            _record_oldest(oldest_by_tid, tid_int, "approval", row.get("oldest"))

    # 2. Legacy recaps awaiting review + >24h aging
    for row in legacy_recap_rows:
        tid = row["event__tenant_id"]
        if tid is None:
            continue
        tid_int = int(tid)
        pending = int(row["pending"] or 0)
        bucket = by_tid[tid_int]
        bucket["recapsNeedsReview"] += pending
        bucket["overdueRecaps24h"] += int(row["overdue"] or 0)
        if pending > 0:
            _record_oldest(oldest_by_tid, tid_int, "recap", row.get("oldest"))

    # 3. Custom recaps awaiting review + >24h aging
    for row in custom_recap_rows:
        tid = row["event__tenant_id"]
        if tid is None:
            continue
        tid_int = int(tid)
        pending = int(row["pending"] or 0)
        bucket = by_tid[tid_int]
        bucket["recapsNeedsReview"] += pending
        bucket["overdueRecaps24h"] += int(row["overdue"] or 0)
        if pending > 0:
            _record_oldest(oldest_by_tid, tid_int, "recap", row.get("oldest"))

    # 4. Walk-up shifts awaiting confirmation
    for row in walkup_rows:
        tid = row["tenant_id"]
        if tid is None:
            continue
        tid_int = int(tid)
        pending = int(row["pending"] or 0)
        by_tid[tid_int]["pendingWalkups"] += pending
        if pending > 0:
            _record_oldest(oldest_by_tid, tid_int, "walkup", row.get("oldest"))

    # 5. Consumer receipts awaiting review or validated awaiting payout
    for row in receipt_rows:
        tid = row["tenant_id"]
        if tid is None:
            continue
        tid_int = int(tid)
        pending = int(row["pending"] or 0)
        awaiting = int(row["awaiting_payout"] or 0)
        bucket = by_tid[tid_int]
        bucket["pendingReceipts"] += pending
        bucket["awaitingPayoutReceipts"] += awaiting
        if pending + awaiting > 0:
            _record_oldest(oldest_by_tid, tid_int, "receipt", row.get("oldest"))

    active_tids = [
        tid
        for tid, b in by_tid.items()
        if (
            b["pendingApprovals"]
            + b["recapsNeedsReview"]
            + b["pendingWalkups"]
            + b["pendingReceipts"]
            + b["awaitingPayoutReceipts"]
        )
        > 0
    ]

    tenants = (
        Tenant.objects.filter(pk__in=active_tids)
        .exclude(name__istartswith=ARCHIVED_NAME_PREFIX)
        .only(
            "id",
            "uuid",
            "name",
            "slug",
            "request_url_name",
            "image",
            "checkin_code",
        )
        if active_tids
        else []
    )

    totals = _empty_bucket()
    totals["totalActionable"] = 0
    totals["brandsWithWork"] = 0

    brands: list[dict] = []
    oldest_meta_by_uuid: dict[str, tuple[datetime | None, bool]] = {}
    for tenant in tenants:
        counts = by_tid[tenant.pk]
        total_actionable = (
            counts["pendingApprovals"]
            + counts["recapsNeedsReview"]
            + counts["pendingWalkups"]
            + counts["pendingReceipts"]
            + counts["awaitingPayoutReceipts"]
        )
        if total_actionable <= 0:
            continue

        urgency_score = (
            counts["overdueApprovals72h"] * 10
            + counts["overdueRecaps24h"] * 6
            + counts["pendingApprovals"] * 3
            + counts["recapsNeedsReview"] * 2
            + counts["pendingWalkups"] * 2
            + counts["pendingReceipts"]
            + counts["awaitingPayoutReceipts"]
        )

        for key in (
            "pendingApprovals",
            "overdueApprovals72h",
            "recapsNeedsReview",
            "overdueRecaps24h",
            "pendingWalkups",
            "pendingReceipts",
            "awaitingPayoutReceipts",
        ):
            totals[key] += counts[key]
        totals["totalActionable"] += total_actionable
        totals["brandsWithWork"] += 1

        oldest_fields, oldest_dt, oldest_overdue = _pick_oldest_pending(
            oldest_by_tid.get(tenant.pk),
            now=now_utc,
        )
        tenant_uuid_str = str(tenant.uuid)
        oldest_meta_by_uuid[tenant_uuid_str] = (oldest_dt, oldest_overdue)

        brands.append(
            {
                "id": to_base64("TenantType", tenant.pk),
                "uuid": tenant_uuid_str,
                "name": tenant.name,
                "tenantSlug": tenant.slug,
                "requestUrlName": tenant.request_url_name,
                "checkinCode": tenant.checkin_code,
                "logo": _tenant_image_url(tenant),
                "pendingApprovals": counts["pendingApprovals"],
                "overdueApprovals72h": counts["overdueApprovals72h"],
                "recapsNeedsReview": counts["recapsNeedsReview"],
                "overdueRecaps24h": counts["overdueRecaps24h"],
                "pendingWalkups": counts["pendingWalkups"],
                "pendingReceipts": counts["pendingReceipts"],
                "awaitingPayoutReceipts": counts["awaitingPayoutReceipts"],
                "totalActionable": total_actionable,
                "urgencyScore": urgency_score,
                **oldest_fields,
            }
        )

    brands.sort(
        key=lambda item: (
            -item["urgencyScore"],
            -item["totalActionable"],
            (item["name"] or "").lower(),
        )
    )

    returned_brands = brands[:limit]
    oldest_item = _pick_global_oldest_item(returned_brands, oldest_meta_by_uuid)

    return {
        "ok": True,
        "totals": totals,
        "brands": returned_brands,
        "oldestItem": oldest_item,
        "generatedAt": now_utc.isoformat(),
    }


def _admin_ops_triage_sync(request: HttpRequest) -> JsonResponse:
    """Return cross-tenant morning ops triage counts for Ignite platform admins."""
    user = _authenticated_user(request)
    if user is None:
        resp = JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    if not user_grants_ignite_admin(user):
        resp = JsonResponse(
            {
                "ok": False,
                "error": "forbidden",
                "message": "Ignite admin access required.",
            },
            status=403,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    raw_limit = (request.GET.get("limit") or "25").strip()
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        limit = 25
    limit = max(1, min(50, limit))

    payload = get_cross_tenant_ops_triage(limit=limit)
    resp = JsonResponse(payload)
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_GET
async def admin_ops_triage_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for cross-tenant morning ops triage."""
    return await run_offthread(_admin_ops_triage_sync, request)
