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
from datetime import timedelta

from django.db.models import Count, Q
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
from utils.graphql.permissions import user_grants_ignite_admin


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


def get_cross_tenant_ops_triage(*, now=None, limit: int = 25) -> dict:
    """Compute cross-tenant actionable queue counts across active brands."""
    now = now or timezone.now()
    cutoff72 = now - timedelta(hours=72)
    cutoff24 = now - timedelta(hours=24)

    by_tid: dict[int, dict[str, int]] = defaultdict(_empty_bucket)

    # 1. Requests waiting on approval + >72h SLA breaches
    approval_rows = (
        Request.objects.filter(deleted_at__isnull=True, tenant_id__isnull=False)
        .filter(_status_q(*APPROVAL_SLUGS))
        .values("tenant_id")
        .annotate(
            pending=Count("pk"),
            overdue=Count("pk", filter=Q(created_at__lte=cutoff72)),
        )
    )
    for row in approval_rows:
        tid = row["tenant_id"]
        if tid is None:
            continue
        bucket = by_tid[int(tid)]
        bucket["pendingApprovals"] += int(row["pending"] or 0)
        bucket["overdueApprovals72h"] += int(row["overdue"] or 0)

    # 2. Legacy recaps awaiting review + >24h aging
    legacy_recap_rows = (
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
        )
    )
    for row in legacy_recap_rows:
        tid = row["event__tenant_id"]
        if tid is None:
            continue
        bucket = by_tid[int(tid)]
        bucket["recapsNeedsReview"] += int(row["pending"] or 0)
        bucket["overdueRecaps24h"] += int(row["overdue"] or 0)

    # 3. Custom recaps awaiting review + >24h aging
    custom_recap_rows = (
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
        )
    )
    for row in custom_recap_rows:
        tid = row["event__tenant_id"]
        if tid is None:
            continue
        bucket = by_tid[int(tid)]
        bucket["recapsNeedsReview"] += int(row["pending"] or 0)
        bucket["overdueRecaps24h"] += int(row["overdue"] or 0)

    # 4. Walk-up shifts awaiting confirmation
    walkup_rows = (
        AmbassadorEvent.objects.filter(
            source=AmbassadorEvent.SOURCE_WALKUP,
            is_approved=False,
            tenant_id__isnull=False,
        )
        .values("tenant_id")
        .annotate(pending=Count("pk"))
    )
    for row in walkup_rows:
        tid = row["tenant_id"]
        if tid is None:
            continue
        by_tid[int(tid)]["pendingWalkups"] += int(row["pending"] or 0)

    # 5. Consumer receipts awaiting review or validated awaiting payout
    receipt_rows = (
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
        )
    )
    for row in receipt_rows:
        tid = row["tenant_id"]
        if tid is None:
            continue
        bucket = by_tid[int(tid)]
        bucket["pendingReceipts"] += int(row["pending"] or 0)
        bucket["awaitingPayoutReceipts"] += int(row["awaiting_payout"] or 0)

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

        brands.append(
            {
                "id": to_base64("TenantType", tenant.pk),
                "uuid": str(tenant.uuid),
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
            }
        )

    brands.sort(
        key=lambda item: (
            -item["urgencyScore"],
            -item["totalActionable"],
            (item["name"] or "").lower(),
        )
    )

    return {
        "ok": True,
        "totals": totals,
        "brands": brands[:limit],
        "generatedAt": now.isoformat(),
    }


@csrf_exempt
@require_GET
def admin_ops_triage_view(request: HttpRequest) -> JsonResponse:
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
