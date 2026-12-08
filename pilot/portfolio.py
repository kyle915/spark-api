"""Multi-Brand Executive Portfolio rollup for holding companies, importers & Ignite staff.

Strictly enforces brand isolation:
- Ignite staff see active brands (filtered by ``tenant_ids`` if supplied).
- Non-staff multi-brand stakeholders ONLY see brands where they hold an active
  brand-side ``WorkspaceMembership`` (never ``PROVIDER_ROLES``), an active
  non-revoked ``TenantedUser``, or explicit ``BrandGroupAccess``.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import logging
from typing import Any

from django.db.models import Sum
from django.utils import timezone

from brand_insights.models import DemoBudgetTarget
from events.cancelled import active_event_q
from events.models import Event
from pilot.models import BrandCostLine, RetailerSalesImport, WorkspaceMembership
from pilot.permissions import is_ignite_staff_user
from recaps.models import CustomRecap, Recap
from recaps.tenant_overview import (
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
    _tenant_kpi_totals_window,
    conversion_window_totals,
)
from tenants.models import BrandGroupAccess, Tenant, TenantedUser

logger = logging.getLogger(__name__)


def accessible_portfolio_tenants(
    user,
    *,
    requested_tenant_ids: list[int] | None = None,
    limit: int = 30,
) -> tuple[list[Tenant], bool]:
    """Return ``(tenants, is_staff)`` accessible for executive portfolio rollups."""
    is_staff = is_ignite_staff_user(user)
    base_qs = Tenant.active().order_by("name")

    if is_staff:
        qs = base_qs
        if requested_tenant_ids:
            qs = qs.filter(id__in=requested_tenant_ids)
        return list(qs[:limit]), True

    allowed_ids: set[int] = set()

    # 1. Active brand-side WorkspaceMemberships (never PROVIDER_ROLES)
    for tid in WorkspaceMembership.objects.filter(
        user=user,
        status=WorkspaceMembership.STATUS_ACTIVE,
        workspace_role__in=WorkspaceMembership.BRAND_ROLES,
    ).values_list("tenant_id", flat=True):
        if tid:
            allowed_ids.add(int(tid))

    # 2. Active TenantedUser memberships unless explicitly revoked in WorkspaceMembership
    revoked_ids = set(
        WorkspaceMembership.objects.filter(
            user=user,
            status=WorkspaceMembership.STATUS_REVOKED,
        ).values_list("tenant_id", flat=True)
    )
    for tid in TenantedUser.objects.filter(
        user=user, is_active=True
    ).values_list("tenant_id", flat=True):
        if tid and int(tid) not in revoked_ids:
            allowed_ids.add(int(tid))

    # 3. Explicit BrandGroupAccess sibling brands
    group_ids = list(
        BrandGroupAccess.objects.filter(user=user).values_list(
            "brand_group_id", flat=True
        )
    )
    if group_ids:
        for tid in Tenant.active().filter(
            brand_group_id__in=group_ids
        ).values_list("id", flat=True):
            allowed_ids.add(int(tid))

    if requested_tenant_ids:
        allowed_ids &= set(int(x) for x in requested_tenant_ids)

    if not allowed_ids:
        return [], False

    return list(base_qs.filter(id__in=allowed_ids)[:limit]), False


def build_multi_brand_portfolio(
    user,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    requested_tenant_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Compute a unified cross-brand executive rollup for all accessible brands."""
    today = timezone.localdate()
    eff_end = end_date or today
    eff_start = start_date or (eff_end - timedelta(days=29))
    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start

    tenants, is_staff = accessible_portfolio_tenants(
        user, requested_tenant_ids=requested_tenant_ids
    )
    window = _inclusive_dates_to_window(eff_start, eff_end)
    month_start = date(eff_end.year, eff_end.month, 1)
    upcoming_end = today + timedelta(days=30)

    brand_rows: list[dict[str, Any]] = []
    tot_recaps = 0
    tot_sampled = 0
    tot_sold = 0
    tot_spend = Decimal("0.00")
    tot_budget = Decimal("0.00")
    tot_upcoming = 0
    tot_pending = 0
    conv_sampled = 0
    conv_sold = 0

    for tenant in tenants:
        tid = int(tenant.id)
        try:
            kpis = _tenant_kpi_totals_window(tid, window)
            counts = _tenant_event_recap_counts_window(tid, window)
            conv = conversion_window_totals(tid, eff_start, eff_end)
        except Exception:  # noqa: BLE001
            logger.warning("portfolio KPI lookup skipped tenant=%s", tid, exc_info=True)
            continue

        if isinstance(counts, tuple) and len(counts) >= 2:
            recaps_approved = int(counts[1] or 0)
        elif isinstance(counts, dict):
            recaps_approved = int(counts.get("recaps_approved", 0) or 0)
        else:
            recaps_approved = 0
        sampled = int(kpis.consumers_reached or 0)
        sold = int(kpis.products_sold or 0)
        conv_dict = conv if isinstance(conv, dict) else {}
        c_sampled = int(conv_dict.get("base") or conv_dict.get("consumers_sampled") or 0)
        c_sold = int(conv_dict.get("sold") or conv_dict.get("units_sold") or 0)
        conv_pct = (
            round((c_sold / float(c_sampled)) * 100.0, 1) if c_sampled > 0 else None
        )

        # Monthly workspace budget target + period spend (fail-open across plan tiers)
        budget_row = (
            DemoBudgetTarget.objects.filter(
                tenant_id=tid,
                month=month_start,
                scope_type=DemoBudgetTarget.SCOPE_WORKSPACE,
            )
            .order_by("-updated_at")
            .first()
        )
        budget_amt = Decimal(budget_row.target_amount) if budget_row else Decimal("0.00")
        spend_agg = BrandCostLine.objects.filter(
            tenant_id=tid,
            canonical_visit__visit_date__gte=eff_start,
            canonical_visit__visit_date__lte=eff_end,
            amount__isnull=False,
        ).aggregate(total=Sum("amount"))["total"]
        spend_amt = Decimal(spend_agg or 0)
        pacing_pct = (
            round(float(spend_amt / budget_amt) * 100.0, 1)
            if budget_amt > 0
            else None
        )

        upcoming_shifts = Event.objects.filter(
            active_event_q(),
            tenant_id=tid,
            date__date__gte=today,
            date__date__lte=upcoming_end,
        ).count()
        pending_recaps = (
            Recap.objects.filter(
                event__tenant_id=tid, approved=False, archived_at__isnull=True
            ).count()
            + CustomRecap.objects.filter(
                tenant_id=tid, approved=False, archived_at__isnull=True
            ).count()
        )
        pos_active_imports = RetailerSalesImport.objects.filter(
            tenant_id=tid, is_active_version=True
        ).count()

        # For Ignite staff browsing all brands, skip totally dormant zero-activity brands
        # unless specifically requested.
        if (
            is_staff
            and not requested_tenant_ids
            and recaps_approved == 0
            and upcoming_shifts == 0
            and pending_recaps == 0
            and spend_amt == 0
            and pos_active_imports == 0
        ):
            continue

        tot_recaps += recaps_approved
        tot_sampled += sampled
        tot_sold += sold
        tot_spend += spend_amt
        tot_budget += budget_amt
        tot_upcoming += upcoming_shifts
        tot_pending += pending_recaps
        conv_sampled += c_sampled
        conv_sold += c_sold

        brand_rows.append(
            {
                "tenant_id": str(tid),
                "tenant_uuid": str(tenant.uuid),
                "tenant_name": tenant.name or "",
                "recaps_approved": recaps_approved,
                "consumers_sampled": sampled,
                "units_sold": sold,
                "conversion_pct": conv_pct,
                "spend_amount": float(spend_amt),
                "budget_target": float(budget_amt),
                "pacing_pct": pacing_pct,
                "upcoming_shifts": upcoming_shifts,
                "pending_recaps": pending_recaps,
                "pos_active_imports": pos_active_imports,
            }
        )

    brand_rows.sort(
        key=lambda r: (
            -r["consumers_sampled"],
            -r["recaps_approved"],
            -r["upcoming_shifts"],
            r["tenant_name"].lower(),
        )
    )
    overall_conv = (
        round((conv_sold / float(conv_sampled)) * 100.0, 1)
        if conv_sampled > 0
        else None
    )
    overall_pacing = (
        round(float(tot_spend / tot_budget) * 100.0, 1)
        if tot_budget > 0
        else None
    )

    return {
        "can_access_portfolio": is_staff or len(tenants) >= 2,
        "brand_count": len(brand_rows),
        "start_date": eff_start.isoformat(),
        "end_date": eff_end.isoformat(),
        "total_recaps_approved": tot_recaps,
        "total_consumers_sampled": tot_sampled,
        "total_units_sold": tot_sold,
        "overall_conversion_pct": overall_conv,
        "total_spend_amount": float(tot_spend),
        "total_budget_target": float(tot_budget),
        "overall_pacing_pct": overall_pacing,
        "total_upcoming_shifts": tot_upcoming,
        "total_pending_recaps": tot_pending,
        "brands": brand_rows,
        "caveat": (
            "Co-activated multi-brand events share shopper foot traffic; compare "
            "per-brand rows alongside portfolio totals."
        ),
    }
