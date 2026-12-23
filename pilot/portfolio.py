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

from django.db.models import Case, Count, DecimalField, Q, Sum, When
from django.db.models.functions import Abs
from django.utils import timezone

from brand_insights.models import DemoBudgetTarget
from events.cancelled import active_event_q
from events.models import Event, UserDistributor
from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    ProviderSourceInclusionRule,
    RetailerSalesImport,
    WorkspaceMembership,
)
from pilot.permissions import is_ignite_staff_user
from pilot.visible_rows import cost_lines_counted, visits_counted
from recaps.models import CustomRecap, Recap
from recaps.period_change import percent_change, point_change, previous_window
from recaps.report_cache import cached_tenant_report
from recaps.tenant_overview import (
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
    _tenant_kpi_totals_window,
    conversion_window_totals,
)
from tenants.models import BrandGroupAccess, Role, Tenant, TenantedUser

logger = logging.getLogger(__name__)


def _resolve_user_role_slug(user) -> str:
    role = getattr(user, "role", None)
    slug = (getattr(role, "slug", None) or "").strip().lower()
    if slug:
        return slug
    pk = getattr(user, "pk", None)
    if pk is not None:
        from django.contrib.auth import get_user_model

        slug = (
            get_user_model()
            .objects.filter(pk=pk)
            .values_list("role__slug", flat=True)
            .first()
            or ""
        ).strip().lower()
    return slug


def accessible_portfolio_tenants(
    user,
    *,
    requested_tenant_ids: list[int] | None = None,
    limit: int = 30,
) -> tuple[list[Tenant], bool]:
    """Return ``(tenants, is_staff)`` accessible for executive portfolio rollups.

    Only Ignite staff (``is_staff`` / ``is_superuser`` / ``spark-admin``) and
    brand-side ``client`` users without any active ``PROVIDER_ROLES`` agency
    membership may access multi-brand portfolio rollups. Ambassadors and
    external agency/provider users are explicitly rejected across every step.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return [], False

    is_staff = is_ignite_staff_user(user)
    base_qs = Tenant.active().order_by("name")

    if is_staff:
        qs = base_qs
        if requested_tenant_ids:
            qs = qs.filter(id__in=requested_tenant_ids)
        return list(qs[:limit]), True

    # Explicitly reject ambassadors and any non-client user.
    role_slug = _resolve_user_role_slug(user)
    if role_slug == Role.AMBASSADOR_SLUG or role_slug != Role.CLIENT_SLUG:
        return [], False

    # Explicitly reject external agency / provider users across both
    # WorkspaceMembership and TenantedUser paths.
    provider_memberships_qs = WorkspaceMembership.objects.filter(user=user).filter(
        Q(workspace_role__in=WorkspaceMembership.PROVIDER_ROLES)
        | Q(provider__isnull=False)
    )
    if provider_memberships_qs.filter(
        status=WorkspaceMembership.STATUS_ACTIVE
    ).exists():
        return [], False

    provider_tenant_ids = {
        int(tid)
        for tid in provider_memberships_qs.values_list("tenant_id", flat=True)
        if tid
    }
    revoked_ids = {
        int(tid)
        for tid in WorkspaceMembership.objects.filter(
            user=user,
            status=WorkspaceMembership.STATUS_REVOKED,
        ).values_list("tenant_id", flat=True)
        if tid
    }
    excluded_ids = provider_tenant_ids | revoked_ids

    allowed_ids: set[int] = set()

    # 1. Active brand-side WorkspaceMemberships (never PROVIDER_ROLES / agency)
    for tid in WorkspaceMembership.objects.filter(
        user=user,
        status=WorkspaceMembership.STATUS_ACTIVE,
        provider__isnull=True,
        workspace_role__in=WorkspaceMembership.BRAND_ROLES,
    ).values_list("tenant_id", flat=True):
        if tid and int(tid) not in provider_tenant_ids:
            allowed_ids.add(int(tid))

    # 2. Active TenantedUser memberships for client users only (never revoked or provider-scoped)
    for tid in TenantedUser.objects.filter(
        user=user,
        is_active=True,
        user__role__slug=Role.CLIENT_SLUG,
    ).values_list("tenant_id", flat=True):
        if tid and int(tid) not in excluded_ids:
            allowed_ids.add(int(tid))

    # 3. Explicit BrandGroupAccess sibling brands (never revoked or provider-scoped)
    group_ids = list(
        BrandGroupAccess.objects.filter(user=user).values_list(
            "brand_group_id", flat=True
        )
    )
    if group_ids:
        for tid in Tenant.active().filter(
            brand_group_id__in=group_ids
        ).values_list("id", flat=True):
            if tid and int(tid) not in excluded_ids:
                allowed_ids.add(int(tid))

    # The rollup is of whole brands: spend, budget and every event. A brand
    # where this login stands for a distributor is not one of them.
    allowed_ids -= set(
        UserDistributor.objects.filter(user=user).values_list(
            "distributor__tenant_id", flat=True
        )
    )

    if requested_tenant_ids:
        allowed_ids &= set(int(x) for x in requested_tenant_ids)

    if not allowed_ids:
        return [], False

    return list(base_qs.filter(id__in=allowed_ids)[:limit]), False


def _bulk_budget_targets(tenant_ids: list[int], month_start: date) -> dict[int, Decimal]:
    if not tenant_ids:
        return {}
    qs = DemoBudgetTarget.objects.filter(
        tenant_id__in=tenant_ids,
        month=month_start,
        scope_type=DemoBudgetTarget.SCOPE_WORKSPACE,
    ).order_by("tenant_id", "-updated_at", "-id")
    if not hasattr(qs, "values_list"):
        return {}
    out: dict[int, Decimal] = {}
    for tid, target_amount in qs.values_list("tenant_id", "target_amount"):
        tid_int = int(tid)
        if tid_int not in out and target_amount is not None:
            out[tid_int] = Decimal(target_amount)
    return out


def _bulk_spend_by_tenant(
    tenant_ids: list[int],
    eff_start: date,
    eff_end: date,
    *,
    every_recap: bool = False,
) -> dict[int, Decimal]:
    if not tenant_ids:
        return {}
    qs = BrandCostLine.objects.filter(
        tenant_id__in=tenant_ids,
        canonical_visit__status=CanonicalVisit.STATUS_COMPLETED,
        canonical_visit__exclude_from_aggregates=False,
        canonical_visit__visit_date__gte=eff_start,
        canonical_visit__visit_date__lte=eff_end,
        amount__isnull=False,
    )
    if not hasattr(qs, "values"):
        return {}

    disabled_qs = ProviderSourceInclusionRule.objects.filter(
        tenant_id__in=tenant_ids,
        include_in_combined_reporting=False,
    )
    if hasattr(disabled_qs, "values_list"):
        disabled_pairs = [
            (int(tid), int(pid))
            for tid, pid in disabled_qs.values_list("tenant_id", "provider_id")
            if tid is not None and pid is not None
        ]
        if disabled_pairs:
            excluded_q = Q()
            for tid, pid in disabled_pairs:
                excluded_q |= Q(
                    tenant_id=tid,
                    canonical_visit__primary_provider_id=pid,
                )
            qs = qs.filter(
                Q(canonical_visit__primary_provider_id__isnull=True) | ~excluded_q
            )
    if not every_recap:
        qs = cost_lines_counted(qs, every_recap=False).filter(
            canonical_visit__in=visits_counted(
                CanonicalVisit.objects.filter(tenant_id__in=tenant_ids),
                every_recap=False,
            )
        )

    signed_amount = Case(
        When(category=BrandCostLine.CAT_CREDIT, then=-Abs("amount")),
        default=Abs("amount"),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    return {
        int(row["tenant_id"]): Decimal(row["total"] or 0)
        for row in qs.values("tenant_id").annotate(total=Sum(signed_amount))
        if row.get("tenant_id") is not None
    }


def _bulk_upcoming_shifts(
    tenant_ids: list[int], today: date, upcoming_end: date
) -> dict[int, int]:
    if not tenant_ids:
        return {}
    qs = Event.objects.filter(
        active_event_q(""),
        tenant_id__in=tenant_ids,
        date__date__gte=today,
        date__date__lte=upcoming_end,
    )
    if not hasattr(qs, "values"):
        return {}
    return {
        int(row["tenant_id"]): int(row["cnt"] or 0)
        for row in qs.values("tenant_id").annotate(cnt=Count("id"))
        if row.get("tenant_id") is not None
    }


def _bulk_pending_recaps(tenant_ids: list[int]) -> dict[int, int]:
    if not tenant_ids:
        return {}
    out: dict[int, int] = {}
    legacy_qs = Recap.objects.filter(
        event__tenant_id__in=tenant_ids,
        approved=False,
        archived_at__isnull=True,
    )
    if hasattr(legacy_qs, "values"):
        for row in legacy_qs.values("event__tenant_id").annotate(cnt=Count("id")):
            tid = row.get("event__tenant_id")
            if tid is not None:
                out[int(tid)] = out.get(int(tid), 0) + int(row["cnt"] or 0)

    custom_qs = CustomRecap.objects.filter(
        tenant_id__in=tenant_ids,
        approved=False,
        archived_at__isnull=True,
    )
    if hasattr(custom_qs, "values"):
        for row in custom_qs.values("tenant_id").annotate(cnt=Count("id")):
            tid = row.get("tenant_id")
            if tid is not None:
                out[int(tid)] = out.get(int(tid), 0) + int(row["cnt"] or 0)
    return out


def _bulk_pos_active_imports(tenant_ids: list[int]) -> dict[int, int]:
    if not tenant_ids:
        return {}
    qs = RetailerSalesImport.objects.filter(
        tenant_id__in=tenant_ids,
        is_active_version=True,
    )
    if not hasattr(qs, "values"):
        return {}
    return {
        int(row["tenant_id"]): int(row["cnt"] or 0)
        for row in qs.values("tenant_id").annotate(cnt=Count("id"))
        if row.get("tenant_id") is not None
    }


def _portfolio_tenant_rollup(
    tid: int,
    eff_start: date,
    eff_end: date,
    window: tuple | None,
) -> dict[str, int]:
    """Compute (and cache via ``cached_tenant_report``) per-tenant KPIs for one window."""
    cache_params = {
        "start": eff_start.isoformat(),
        "end": eff_end.isoformat(),
    }

    def _compute() -> dict[str, int]:
        kpis = _tenant_kpi_totals_window(tid, window)
        counts = _tenant_event_recap_counts_window(tid, window)
        conv = conversion_window_totals(tid, eff_start, eff_end)
        events_approved = recaps_approved = 0
        if isinstance(counts, tuple) and len(counts) >= 2:
            events_approved = int(counts[0] or 0)
            recaps_approved = int(counts[1] or 0)
        elif isinstance(counts, dict):
            events_approved = int(counts.get("events_approved", 0) or 0)
            recaps_approved = int(counts.get("recaps_approved", 0) or 0)
        conv_dict = conv if isinstance(conv, dict) else {}
        return {
            "events_approved": events_approved,
            "recaps_approved": recaps_approved,
            "consumers_sampled": int(kpis.consumers_reached or 0),
            "units_sold": int(kpis.products_sold or 0),
            "conv_base": int(
                conv_dict.get("base") or conv_dict.get("consumers_sampled") or 0
            ),
            "conv_sold": int(
                conv_dict.get("sold") or conv_dict.get("units_sold") or 0
            ),
        }

    return cached_tenant_report(
        # v2: adds events_approved.
        "portfolio_tenant_rollup_v2",
        tid,
        cache_params,
        _compute,
        domain="pilot_pos",
    )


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
    prior_start, prior_end = previous_window(eff_start, eff_end)
    prior_window = _inclusive_dates_to_window(prior_start, prior_end)
    month_start = date(eff_end.year, eff_end.month, 1)
    upcoming_end = today + timedelta(days=30)

    tenant_ids = [int(t.id) for t in tenants]
    budgets_by_tenant = _bulk_budget_targets(tenant_ids, month_start)
    spend_by_tenant = _bulk_spend_by_tenant(
        tenant_ids, eff_start, eff_end, every_recap=is_staff
    )
    upcoming_by_tenant = _bulk_upcoming_shifts(tenant_ids, today, upcoming_end)
    pending_by_tenant = _bulk_pending_recaps(tenant_ids)
    pos_by_tenant = _bulk_pos_active_imports(tenant_ids)

    brand_rows: list[dict[str, Any]] = []
    tot_events = 0
    tot_recaps = 0
    tot_sampled = 0
    tot_sold = 0
    tot_spend = Decimal("0.00")
    tot_budget = Decimal("0.00")
    tot_upcoming = 0
    tot_pending = 0
    conv_sampled = 0
    conv_sold = 0
    prior_tot_events = 0
    prior_tot_recaps = 0
    prior_tot_sampled = 0
    prior_tot_sold = 0
    prior_conv_sampled = 0
    prior_conv_sold = 0

    for tenant in tenants:
        tid = int(tenant.id)
        try:
            rollup = _portfolio_tenant_rollup(tid, eff_start, eff_end, window)
        except Exception:  # noqa: BLE001
            logger.warning("portfolio KPI lookup skipped tenant=%s", tid, exc_info=True)
            continue

        events_approved = int(rollup.get("events_approved", 0) or 0)
        recaps_approved = int(rollup.get("recaps_approved", 0) or 0)
        sampled = int(rollup.get("consumers_sampled", 0) or 0)
        sold = int(rollup.get("units_sold", 0) or 0)
        c_sampled = int(rollup.get("conv_base", 0) or 0)
        c_sold = int(rollup.get("conv_sold", 0) or 0)
        conv_pct = (
            round((c_sold / float(c_sampled)) * 100.0, 1) if c_sampled > 0 else None
        )

        budget_amt = budgets_by_tenant.get(tid, Decimal("0.00"))
        spend_amt = spend_by_tenant.get(tid, Decimal("0.00"))
        pacing_pct = (
            round(float(spend_amt / budget_amt) * 100.0, 1)
            if budget_amt > 0
            else None
        )

        upcoming_shifts = upcoming_by_tenant.get(tid, 0)
        pending_recaps = pending_by_tenant.get(tid, 0)
        pos_active_imports = pos_by_tenant.get(tid, 0)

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

        tot_events += events_approved
        tot_recaps += recaps_approved
        tot_sampled += sampled
        tot_sold += sold
        tot_spend += spend_amt
        tot_budget += budget_amt
        tot_upcoming += upcoming_shifts
        tot_pending += pending_recaps
        conv_sampled += c_sampled
        conv_sold += c_sold

        try:
            prior_rollup = _portfolio_tenant_rollup(
                tid, prior_start, prior_end, prior_window
            )
            prior_tot_events += int(prior_rollup.get("events_approved", 0) or 0)
            prior_tot_recaps += int(prior_rollup.get("recaps_approved", 0) or 0)
            prior_tot_sampled += int(prior_rollup.get("consumers_sampled", 0) or 0)
            prior_tot_sold += int(prior_rollup.get("units_sold", 0) or 0)
            prior_conv_sampled += int(prior_rollup.get("conv_base", 0) or 0)
            prior_conv_sold += int(prior_rollup.get("conv_sold", 0) or 0)
        except Exception:  # noqa: BLE001
            logger.debug("portfolio prior rollup skipped tenant=%s", tid, exc_info=True)

        brand_rows.append(
            {
                "tenant_id": str(tid),
                "tenant_uuid": str(tenant.uuid),
                "tenant_name": tenant.name or "",
                "events_approved": events_approved,
                "recaps_approved": recaps_approved,
                "consumers_sampled": sampled,
                "units_sold": sold,
                "conversion_pct": conv_pct,
                "conversion_sold": c_sold,
                "conversion_base": c_sampled,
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
    prior_overall_conv = (
        round((prior_conv_sold / float(prior_conv_sampled)) * 100.0, 1)
        if prior_conv_sampled > 0
        else None
    )

    def _pct_delta(cur: int, prev: int) -> float | None:
        return percent_change(
            cur, prev, current_count=tot_recaps, previous_count=prior_tot_recaps
        ).shown_value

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
        "total_events_approved": tot_events,
        "total_recaps_approved": tot_recaps,
        "total_consumers_sampled": tot_sampled,
        "total_units_sold": tot_sold,
        "overall_conversion_pct": overall_conv,
        "total_conversion_sold": conv_sold,
        "total_conversion_base": conv_sampled,
        "total_spend_amount": float(tot_spend),
        "total_budget_target": float(tot_budget),
        "overall_pacing_pct": overall_pacing,
        "total_upcoming_shifts": tot_upcoming,
        "total_pending_recaps": tot_pending,
        "prior_total_events_approved": prior_tot_events,
        "prior_total_recaps_approved": prior_tot_recaps,
        "prior_total_consumers_sampled": prior_tot_sampled,
        "prior_total_units_sold": prior_tot_sold,
        "prior_overall_conversion_pct": prior_overall_conv,
        "recaps_delta_pct": _pct_delta(tot_recaps, prior_tot_recaps),
        "consumers_sampled_delta_pct": _pct_delta(tot_sampled, prior_tot_sampled),
        "units_sold_delta_pct": _pct_delta(tot_sold, prior_tot_sold),
        "conversion_delta_pp": point_change(
            overall_conv,
            prior_overall_conv,
            current_count=tot_recaps,
            previous_count=prior_tot_recaps,
            current_base=conv_sampled,
            previous_base=prior_conv_sampled,
        ).shown_value,
        "brands": brand_rows,
        "caveat": (
            "Co-activated multi-brand events share shopper foot traffic; compare "
            "per-brand rows alongside portfolio totals."
        ),
    }


def accessible_provider_portfolio_scopes(
    user,
    *,
    requested_tenant_ids: list[int] | None = None,
    limit: int = 30,
) -> list[tuple[Tenant, int]]:
    """Return ``(tenant, provider_id)`` pairs strictly for active ``PROVIDER_ROLES`` memberships.

    Never widens brand-side :func:`accessible_portfolio_tenants` access: agency
    users remain strictly scoped to their own ``primary_provider_id`` visits with
    zero visibility into sibling providers or internal brand budgets.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return []
    if _resolve_user_role_slug(user) == Role.AMBASSADOR_SLUG:
        return []

    revoked_pairs = {
        (int(tid), int(pid))
        for tid, pid in WorkspaceMembership.objects.filter(
            user=user,
            status=WorkspaceMembership.STATUS_REVOKED,
            provider__isnull=False,
        ).values_list("tenant_id", "provider_id")
        if tid and pid
    }
    wm_qs = WorkspaceMembership.objects.filter(
        user=user,
        status=WorkspaceMembership.STATUS_ACTIVE,
        workspace_role__in=WorkspaceMembership.PROVIDER_ROLES,
        provider__isnull=False,
    )
    if requested_tenant_ids:
        wm_qs = wm_qs.filter(tenant_id__in=[int(x) for x in requested_tenant_ids])

    tenant_provider_pairs: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for tid, pid in wm_qs.order_by("tenant__name", "provider_id").values_list(
        "tenant_id", "provider_id"
    ):
        if not tid or not pid:
            continue
        pair = (int(tid), int(pid))
        if pair in revoked_pairs or pair in seen:
            continue
        seen.add(pair)
        tenant_provider_pairs.append(pair)
        if len(tenant_provider_pairs) >= max(1, int(limit)):
            break

    if not tenant_provider_pairs:
        return []

    tenants_by_id = {
        int(t.id): t
        for t in Tenant.active().filter(
            id__in={tid for tid, _pid in tenant_provider_pairs}
        )
    }
    out: list[tuple[Tenant, int]] = []
    for tid, pid in tenant_provider_pairs:
        tenant = tenants_by_id.get(tid)
        if tenant is not None:
            out.append((tenant, pid))
    return out


def build_provider_scoped_portfolio(
    user,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    requested_tenant_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Scoped agency multi-brand visit rollup limited strictly to own provider visits.

    Excludes internal brand budgets, spend pacing, and sibling providers.
    """
    today = timezone.localdate()
    eff_end = end_date or today
    eff_start = start_date or (eff_end - timedelta(days=29))
    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start

    scopes = accessible_provider_portfolio_scopes(
        user, requested_tenant_ids=requested_tenant_ids
    )
    if not scopes:
        return {
            "can_access_portfolio": False,
            "scope": "provider_only",
            "brand_count": 0,
            "start_date": eff_start.isoformat(),
            "end_date": eff_end.isoformat(),
            "total_visits": 0,
            "completed_visits": 0,
            "scheduled_visits": 0,
            "needs_review_visits": 0,
            "brands": [],
        }

    scope_q = Q()
    for tenant, provider_id in scopes:
        scope_q |= Q(tenant_id=int(tenant.id), primary_provider_id=int(provider_id))

    counts_by_pair: dict[tuple[int, int], dict[str, int]] = {}
    visit_qs = CanonicalVisit.objects.filter(
        scope_q,
        exclude_from_aggregates=False,
        visit_date__gte=eff_start,
        visit_date__lte=eff_end,
    )
    for row in (
        visit_qs.values("tenant_id", "primary_provider_id", "status").annotate(
            cnt=Count("id")
        )
    ):
        tid = row.get("tenant_id")
        pid = row.get("primary_provider_id")
        if tid is None or pid is None:
            continue
        key = (int(tid), int(pid))
        bucket = counts_by_pair.setdefault(
            key,
            {
                "total_visits": 0,
                "completed_visits": 0,
                "scheduled_visits": 0,
                "needs_review_visits": 0,
            },
        )
        cnt = int(row["cnt"] or 0)
        status = str(row.get("status") or "")
        bucket["total_visits"] += cnt
        if status == CanonicalVisit.STATUS_COMPLETED:
            bucket["completed_visits"] += cnt
        elif status == CanonicalVisit.STATUS_SCHEDULED:
            bucket["scheduled_visits"] += cnt
        elif status == CanonicalVisit.STATUS_NEEDS_REVIEW:
            bucket["needs_review_visits"] += cnt

    brand_rows: list[dict[str, Any]] = []
    tot_visits = 0
    tot_completed = 0
    tot_scheduled = 0
    tot_needs_review = 0
    for tenant, provider_id in scopes:
        tid = int(tenant.id)
        counts = counts_by_pair.get(
            (tid, provider_id),
            {
                "total_visits": 0,
                "completed_visits": 0,
                "scheduled_visits": 0,
                "needs_review_visits": 0,
            },
        )
        tot_visits += counts["total_visits"]
        tot_completed += counts["completed_visits"]
        tot_scheduled += counts["scheduled_visits"]
        tot_needs_review += counts["needs_review_visits"]
        brand_rows.append(
            {
                "tenant_id": str(tid),
                "tenant_uuid": str(tenant.uuid),
                "tenant_name": tenant.name or "",
                "provider_id": str(provider_id),
                **counts,
            }
        )

    brand_rows.sort(
        key=lambda r: (
            -r["completed_visits"],
            -r["total_visits"],
            r["tenant_name"].lower(),
        )
    )
    return {
        "can_access_portfolio": True,
        "scope": "provider_only",
        "brand_count": len(brand_rows),
        "start_date": eff_start.isoformat(),
        "end_date": eff_end.isoformat(),
        "total_visits": tot_visits,
        "completed_visits": tot_completed,
        "scheduled_visits": tot_scheduled,
        "needs_review_visits": tot_needs_review,
        "brands": brand_rows,
    }


def build_staff_margin_ar_summary(
    user,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    tenant_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Staff-only ``Invoice.total`` vs ``PayrollApproval.estimated_pay`` margin & AR rollup."""
    today = timezone.localdate()
    eff_end = end_date or today
    eff_start = start_date or (eff_end - timedelta(days=29))
    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start

    if not user or not getattr(user, "is_authenticated", False) or not is_ignite_staff_user(user):
        return {
            "allowed": False,
            "start_date": eff_start.isoformat(),
            "end_date": eff_end.isoformat(),
            "total_invoiced": 0.0,
            "total_payroll_estimated_pay": 0.0,
            "total_gross_margin": 0.0,
            "overall_margin_pct": None,
            "total_overdue_ar": 0.0,
            "brands": [],
        }

    from billing.models import Invoice
    from events.models import PayrollApproval

    inv_qs = Invoice.objects.filter(deleted_at__isnull=True).exclude(
        status=Invoice.STATUS_VOID
    )
    pay_qs = PayrollApproval.objects.filter(
        period_start__lte=eff_end,
        period_end__gte=eff_start,
    )
    if tenant_ids:
        clean_tids = [int(t) for t in tenant_ids]
        inv_qs = inv_qs.filter(tenant_id__in=clean_tids)
        pay_qs = pay_qs.filter(tenant_id__in=clean_tids)

    inv_in_window = inv_qs.filter(
        Q(issue_date__gte=eff_start, issue_date__lte=eff_end)
        | Q(issue_date__isnull=True, created_at__date__gte=eff_start, created_at__date__lte=eff_end)
    )
    overdue_qs = inv_qs.filter(status=Invoice.STATUS_SENT, due_date__lt=today)

    invoiced_by_tenant: dict[int, Decimal] = {
        int(row["tenant_id"]): Decimal(row["total"] or 0)
        for row in inv_in_window.values("tenant_id").annotate(total=Sum("total"))
        if row.get("tenant_id") is not None
    }
    overdue_by_tenant: dict[int, Decimal] = {
        int(row["tenant_id"]): Decimal(row["total"] or 0)
        for row in overdue_qs.values("tenant_id").annotate(total=Sum("total"))
        if row.get("tenant_id") is not None
    }
    payroll_by_tenant: dict[int, Decimal] = {
        int(row["tenant_id"]): Decimal(row["total"] or 0)
        for row in pay_qs.values("tenant_id").annotate(total=Sum("estimated_pay"))
        if row.get("tenant_id") is not None
    }

    all_tids = sorted(
        set(invoiced_by_tenant) | set(overdue_by_tenant) | set(payroll_by_tenant)
    )
    names_by_id = {
        int(tid): (name or "")
        for tid, name in Tenant.objects.filter(id__in=all_tids).values_list("id", "name")
    } if all_tids else {}

    tot_inv = Decimal("0.00")
    tot_pay = Decimal("0.00")
    tot_overdue = Decimal("0.00")
    rows: list[dict[str, Any]] = []
    for tid in all_tids:
        inv_amt = invoiced_by_tenant.get(tid, Decimal("0.00"))
        pay_amt = payroll_by_tenant.get(tid, Decimal("0.00"))
        overdue_amt = overdue_by_tenant.get(tid, Decimal("0.00"))
        margin = inv_amt - pay_amt
        margin_pct = round(float(margin / inv_amt) * 100.0, 1) if inv_amt > 0 else None
        tot_inv += inv_amt
        tot_pay += pay_amt
        tot_overdue += overdue_amt
        rows.append(
            {
                "tenant_id": str(tid),
                "tenant_name": names_by_id.get(tid, ""),
                "invoiced_total": float(inv_amt),
                "payroll_estimated_pay": float(pay_amt),
                "gross_margin": float(margin),
                "margin_pct": margin_pct,
                "overdue_ar_total": float(overdue_amt),
            }
        )

    rows.sort(key=lambda r: (-r["invoiced_total"], -r["payroll_estimated_pay"], r["tenant_name"].lower()))
    tot_margin = tot_inv - tot_pay
    overall_margin_pct = (
        round(float(tot_margin / tot_inv) * 100.0, 1) if tot_inv > 0 else None
    )
    return {
        "allowed": True,
        "start_date": eff_start.isoformat(),
        "end_date": eff_end.isoformat(),
        "total_invoiced": float(tot_inv),
        "total_payroll_estimated_pay": float(tot_pay),
        "total_gross_margin": float(tot_margin),
        "overall_margin_pct": overall_margin_pct,
        "total_overdue_ar": float(tot_overdue),
        "brands": rows,
    }
