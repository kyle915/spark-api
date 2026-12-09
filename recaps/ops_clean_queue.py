"""Cross-brand Ops Clean Recap Queue (staff-only).

Surfaces per-tenant pending recap counts split by deterministic triage
(``clean`` vs ``needs_eyes``) so Ignite ops can see which brands have clean
batches ready for one-click ``bulkApproveCleanRecaps(tenantId)`` while
strictly preserving the human approval gate (never auto-approves).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Count, Min
from django.utils import timezone

from recaps.models import CustomRecap, Recap
from recaps.recap_review_checks import MAX_REVIEW_FLAG_BATCH
from recaps.review_triage import LABEL_CLEAN, recap_review_triage
from tenants.models import Tenant
from utils.graphql.permissions import IsSparkAdminAccess

DEFAULT_PER_TENANT_LIMIT = 50
MAX_PER_TENANT_LIMIT = MAX_REVIEW_FLAG_BATCH
DEFAULT_MAX_TENANTS = 50
MAX_TENANTS_LIMIT = 100
SAMPLE_UUID_LIMIT = 5


@strawberry.type(name="OpsCleanRecapTenantGroup")
class OpsCleanRecapTenantGroupType:
    tenant_id: strawberry.ID
    tenant_name: str
    clean_count: int
    needs_eyes_count: int
    total_pending_count: int
    oldest_pending_days: int
    sample_recap_uuids: list[str]


def pending_custom_tenant_rollup_qs():
    return (
        CustomRecap.objects.filter(
            approved=False,
            archived_at__isnull=True,
            tenant_id__isnull=False,
        )
        .values("tenant_id")
        .annotate(total=Count("id"), oldest=Min("created_at"))
    )


def pending_legacy_tenant_rollup_qs():
    return (
        Recap.objects.filter(
            approved=False,
            archived_at__isnull=True,
            event__tenant_id__isnull=False,
        )
        .values("event__tenant_id")
        .annotate(total=Count("id"), oldest=Min("created_at"))
    )


def pending_custom_recaps_for_tenant_qs(tenant_id: int):
    return CustomRecap.objects.filter(
        tenant_id=tenant_id,
        approved=False,
        archived_at__isnull=True,
    ).order_by("created_at", "id")


def pending_legacy_recaps_for_tenant_qs(tenant_id: int):
    return Recap.objects.filter(
        event__tenant_id=tenant_id,
        approved=False,
        archived_at__isnull=True,
    ).order_by("created_at", "id")


def build_ops_clean_recap_queue(
    *,
    per_tenant_limit: int = DEFAULT_PER_TENANT_LIMIT,
    max_tenants: int = DEFAULT_MAX_TENANTS,
    now: datetime | None = None,
) -> list[OpsCleanRecapTenantGroupType]:
    """Group pending unarchived recaps across active tenants by clean vs needs-eyes triage."""
    ref_now = now or timezone.now()
    per_cap = max(1, min(int(per_tenant_limit or DEFAULT_PER_TENANT_LIMIT), MAX_PER_TENANT_LIMIT))
    tenant_cap = max(1, min(int(max_tenants or DEFAULT_MAX_TENANTS), MAX_TENANTS_LIMIT))

    rollups: dict[int, dict[str, Any]] = {}
    for row in pending_custom_tenant_rollup_qs():
        tid = int(row["tenant_id"])
        entry = rollups.setdefault(tid, {"total": 0, "oldest": None})
        entry["total"] += int(row["total"] or 0)
        oldest = row.get("oldest")
        if oldest is not None and (entry["oldest"] is None or oldest < entry["oldest"]):
            entry["oldest"] = oldest

    for row in pending_legacy_tenant_rollup_qs():
        tid = int(row["event__tenant_id"])
        entry = rollups.setdefault(tid, {"total": 0, "oldest": None})
        entry["total"] += int(row["total"] or 0)
        oldest = row.get("oldest")
        if oldest is not None and (entry["oldest"] is None or oldest < entry["oldest"]):
            entry["oldest"] = oldest

    if not rollups:
        return []

    tenant_names = {
        int(tid): (name or "").strip()
        for tid, name in Tenant.objects.filter(id__in=list(rollups)).values_list("id", "name")
    }
    ordered_tids = sorted(
        (tid for tid in rollups if tid in tenant_names),
        key=lambda tid: (
            rollups[tid]["oldest"] or ref_now,
            -rollups[tid]["total"],
            tid,
        ),
    )[:tenant_cap]

    groups: list[OpsCleanRecapTenantGroupType] = []
    for tid in ordered_tids:
        custom_rows = list(
            pending_custom_recaps_for_tenant_qs(tid).values_list("id", "uuid")[:per_cap]
        )
        legacy_rows = list(
            pending_legacy_recaps_for_tenant_qs(tid).values_list("id", "uuid")[:per_cap]
        )
        clean_count = 0
        needs_eyes_count = 0
        clean_uuids: list[str] = []
        fallback_uuids: list[str] = []

        for pk, u in custom_rows:
            u_str = str(u)
            if len(fallback_uuids) < SAMPLE_UUID_LIMIT:
                fallback_uuids.append(u_str)
            triage = recap_review_triage(int(pk), is_custom=True)
            if triage.get("label") == LABEL_CLEAN:
                clean_count += 1
                if len(clean_uuids) < SAMPLE_UUID_LIMIT:
                    clean_uuids.append(u_str)
            else:
                needs_eyes_count += 1

        for pk, u in legacy_rows:
            u_str = str(u)
            if len(fallback_uuids) < SAMPLE_UUID_LIMIT:
                fallback_uuids.append(u_str)
            triage = recap_review_triage(int(pk), is_custom=False)
            if triage.get("label") == LABEL_CLEAN:
                clean_count += 1
                if len(clean_uuids) < SAMPLE_UUID_LIMIT:
                    clean_uuids.append(u_str)
            else:
                needs_eyes_count += 1

        oldest_dt = rollups[tid]["oldest"]
        oldest_days = (
            max(0, int((ref_now - oldest_dt).total_seconds() // 86400))
            if oldest_dt is not None
            else 0
        )
        groups.append(
            OpsCleanRecapTenantGroupType(
                tenant_id=strawberry.ID(str(tid)),
                tenant_name=tenant_names[tid] or f"Brand #{tid}",
                clean_count=clean_count,
                needs_eyes_count=needs_eyes_count,
                total_pending_count=int(rollups[tid]["total"]),
                oldest_pending_days=oldest_days,
                sample_recap_uuids=clean_uuids or fallback_uuids,
            )
        )

    groups.sort(
        key=lambda g: (
            g.clean_count == 0,
            -g.clean_count,
            -g.oldest_pending_days,
            -g.total_pending_count,
            g.tenant_name.lower(),
        )
    )
    return groups


@strawberry.type
class OpsCleanQueueQueries:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def ops_clean_recap_queue(
        self,
        info: strawberry.Info,
        per_tenant_limit: int = DEFAULT_PER_TENANT_LIMIT,
        max_tenants: int = DEFAULT_MAX_TENANTS,
    ) -> list[OpsCleanRecapTenantGroupType]:
        """Staff-only cross-brand clean recap triage queue (read-only; preserves human approval gate)."""
        return await sync_to_async(
            build_ops_clean_recap_queue, thread_sensitive=True
        )(
            per_tenant_limit=per_tenant_limit,
            max_tenants=max_tenants,
        )
