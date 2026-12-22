"""Demo budget pacing and ROI leaderboard for a brand workspace.

Honest figures only: spent comes from brand-visible ``BrandCostLine`` rows
(and cached visit supported cost when lines are absent). Committed is the
remaining month's scheduled visits without complete costs, plus open rebook
budgets. Leaderboard ranks by observed units or register sales dollars per
demo dollar — never invents lift when POS/baseline inputs are missing.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from django.db.models import Q
from django.utils import timezone

from pilot.costs import quantize_money, signed_line_amount
from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    RetailerSalesRow,
    StoreRecommendationAction,
)
from pilot.permissions import ResolvedWorkspaceAccess
from pilot.visible_rows import (
    cost_lines_by_visit,
    drop_hidden_numbers,
    visits_counted,
)

GroupBy = Literal["retailer", "market", "sku"]
PaceStatus = Literal["on_track", "under_booked", "over_booked", "no_target"]

PACE_TOLERANCE = Decimal("0.15")
TWOPLACES = Decimal("0.01")
ZERO = Decimal("0.00")


def month_bounds(month: date) -> tuple[date, date]:
    """Inclusive first/last day of the calendar month containing ``month``."""
    first = month.replace(day=1)
    last_day = calendar.monthrange(first.year, first.month)[1]
    return first, first.replace(day=last_day)


def parse_month(raw: str | None, *, today: date | None = None) -> date:
    """Accept ``YYYY-MM`` or ``YYYY-MM-DD``; default to current month start."""
    today = today or timezone.localdate()
    text = (raw or "").strip()
    if not text:
        return today.replace(day=1)
    if len(text) == 7 and text[4] == "-":
        y, m = int(text[:4]), int(text[5:7])
        return date(y, m, 1)
    return date.fromisoformat(text[:10]).replace(day=1)


@dataclass(frozen=True)
class ScopeTarget:
    scope_type: str
    scope_key: str
    scope_label: str
    target_amount: Decimal
    notes: str
    uuid: str


@dataclass(frozen=True)
class PacingSummary:
    month: date
    month_end: date
    target_amount: Decimal | None
    spent_amount: Decimal
    committed_amount: Decimal
    projected_amount: Decimal
    elapsed_days: int
    days_in_month: int
    elapsed_pct: Decimal
    expected_spend_to_date: Decimal | None
    pace_status: PaceStatus
    pace_note: str
    visit_count: int
    incomplete_cost_visits: int
    can_edit_budget: bool
    targets: list[ScopeTarget]
    ntb_consumers: int = 0
    ntb_base: int = 0
    ntb_share_pct: float | None = None
    cost_per_ntb_trier: Decimal | None = None
    labor_missing_visits: int = 0


@dataclass(frozen=True)
class LeaderboardRow:
    group_key: str
    group_label: str
    visit_count: int
    demo_dollars: Decimal
    units: int | None
    sales_dollars: Decimal | None
    units_per_dollar: Decimal | None
    revenue_per_dollar: Decimal | None
    note: str
    ntb_consumers: int | None = None
    ntb_share_pct: float | None = None
    cost_per_ntb_trier: Decimal | None = None


COST_RATES_HELD_NOTE = "Cost rates are hidden until every visit has its demo fee."


def visits_missing_labor(
    visits: list[CanonicalVisit],
    lines_by_visit: dict[int, list[BrandCostLine]],
    today: date,
) -> int:
    """Past visits with no demo fee on file. Their spend is receipts only, so any
    "per dollar" or "cost per" figure over them would look better than it was."""
    return sum(
        1
        for v in visits
        if v.visit_date <= today
        and not any(
            line.category == BrandCostLine.CAT_DEMO_FEE and line.amount is not None
            for line in lines_by_visit.get(v.id, [])
        )
    )


def _withhold_cost_rates(rows: list[LeaderboardRow]) -> list[LeaderboardRow]:
    held = [
        replace(
            r,
            units_per_dollar=None,
            revenue_per_dollar=None,
            cost_per_ntb_trier=None,
            note=COST_RATES_HELD_NOTE,
        )
        for r in rows
    ]
    return sorted(held, key=lambda r: (-(r.units or 0), r.group_label))


def compute_ntb_economics(
    *,
    ft_num: int,
    ft_den: int,
    spend: Decimal,
) -> tuple[int | None, float | None, Decimal | None]:
    """Pure NTB metrics calculator: ``(ntb_consumers, ntb_share_pct, cost_per_ntb_trier)``."""
    if ft_den <= 0:
        return None, None, None
    clean_num = max(0, min(int(ft_num), int(ft_den)))
    share_pct = round((clean_num / int(ft_den)) * 100.0, 1)
    cost_per_ntb = (
        quantize_money(spend / Decimal(clean_num))
        if spend > ZERO and clean_num > 0
        else None
    )
    return clean_num, share_pct, cost_per_ntb


def _tenant_ntb_custom_field_ids(tenant_id: int) -> list[int]:
    """Return CustomField IDs for ``tenant_id`` that track first-time (NTB) consumers."""
    from recaps import metric_mapping
    from recaps.models import CustomField
    from recaps.report_service import _confirmed_metrics_for
    from recaps.tenant_overview import _asks_first_time

    confirmed = _confirmed_metrics_for(tenant_id)
    q = Q(custom_recap_template__tenant_id=tenant_id)
    if confirmed:
        q |= Q(id__in=list(confirmed))
    out: list[int] = []
    for fid, fname in CustomField.objects.filter(q).values_list("id", "name"):
        tagged = metric_mapping.tag_name(fname, fid, confirmed)
        if _asks_first_time(tagged):
            out.append(int(fid))
    return out


def _load_ntb_maps_for_window(
    tenant_id: int,
    start: date,
    end: date,
) -> tuple[dict[int, tuple[int, int]], dict[str, tuple[int, int]]]:
    """Return ``(by_event_id, by_store_key)`` mapping to ``(ft_num, ft_den)``."""
    try:
        from recaps.explain_facts import recap_facts
        from recaps.models import ConsumerEngagements
        from recaps.program_dashboard_insights import load_ntb_by_recap
        from recaps.store_places import tenant_places

        ntb_field_ids = _tenant_ntb_custom_field_ids(tenant_id)
        if not ntb_field_ids:
            has_legacy_ntb = ConsumerEngagements.objects.filter(
                recap__event__tenant_id=tenant_id,
                first_time_consumers__gt=0,
            ).exists()
            if not has_legacy_ntb:
                return {}, {}

        facts = recap_facts(tenant_id, start, end)
        if not facts:
            return {}, {}
        custom_ids = [int(f["id"]) for f in facts if f.get("kind") == "custom"]
        legacy_ids = [int(f["id"]) for f in facts if f.get("kind") != "custom"]
        consumers_by_key = {
            f"{'C' if f.get('kind') == 'custom' else 'L'}{f['id']}": int(
                f.get("consumers") or f.get("base") or 0
            )
            for f in facts
        }
        ntb_by_rkey = load_ntb_by_recap(
            custom_ids,
            legacy_ids,
            consumers_by_key,
            custom_field_ids=ntb_field_ids,
        )
        if not ntb_by_rkey:
            return {}, {}

        event_ids = {int(f["event_id"]) for f in facts if f.get("event_id")}
        places = tenant_places(tenant_id)
        event_store_map = places.for_event_ids(event_ids) if event_ids else {}

        by_event: dict[int, tuple[int, int]] = {}
        by_store: dict[str, tuple[int, int]] = {}
        for f in facts:
            rkey = f"{'C' if f.get('kind') == 'custom' else 'L'}{f['id']}"
            entry = ntb_by_rkey.get(rkey)
            if not entry:
                continue
            ft_n, ft_d = entry
            ev_id = int(f["event_id"]) if f.get("event_id") else None
            if ev_id is not None:
                prev_n, prev_d = by_event.get(ev_id, (0, 0))
                by_event[ev_id] = (prev_n + ft_n, prev_d + ft_d)
                sk = event_store_map.get(ev_id) or ""
            else:
                sk = (f.get("place") or "").strip()
            if sk:
                prev_sn, prev_sd = by_store.get(sk, (0, 0))
                by_store[sk] = (prev_sn + ft_n, prev_sd + ft_d)
        return by_event, by_store
    except Exception:  # noqa: BLE001
        return {}, {}


def _sum_ntb_for_visits(
    visits: list[CanonicalVisit],
    by_event: dict[int, tuple[int, int]],
    by_store: dict[str, tuple[int, int]],
) -> tuple[int, int]:
    seen_events: set[int] = set()
    fallback_stores: set[str] = set()
    ft_num = 0
    ft_den = 0
    for v in visits:
        if v.event_id and int(v.event_id) in by_event:
            ev_id = int(v.event_id)
            if ev_id not in seen_events:
                seen_events.add(ev_id)
                n, d = by_event[ev_id]
                ft_num += n
                ft_den += d
        elif not v.event_id and v.store_key and v.store_key in by_store:
            if v.store_key not in fallback_stores:
                fallback_stores.add(v.store_key)
                n, d = by_store[v.store_key]
                ft_num += n
                ft_den += d
    return ft_num, ft_den


def _can_edit(access: ResolvedWorkspaceAccess) -> bool:
    return bool(
        access.can_edit_brand_ops
        or access.can_edit_finance
        or access.is_brand_admin
    )


def _visits_qs(
    access: ResolvedWorkspaceAccess,
    start: date,
    end: date,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
):
    qs = (
        CanonicalVisit.objects.filter(access.allowed_canonical_visits_q())
        .filter(
            visit_date__gte=start,
            visit_date__lte=end,
            exclude_from_aggregates=False,
        )
        .exclude(status=CanonicalVisit.STATUS_CANCELLED)
        .select_related("retailer")
    )
    qs = visits_counted(qs, every_recap=access.sees_every_recap)
    if states:
        clean_st = [s.strip().upper() for s in states if s and s.strip()]
        if clean_st:
            qs = qs.filter(state_code__in=clean_st)
    if chains:
        ch_q = Q()
        for ch in chains:
            c = (ch or "").strip()
            if c:
                ch_q |= Q(chain_label__icontains=c) | Q(store_label__icontains=c)
        if ch_q:
            qs = qs.filter(ch_q)
    return qs


def _spent_for_visits(
    visits,
    *,
    today: date,
    visit_ids: list[int] | None = None,
    lines_by_visit: dict[int, list[BrandCostLine]] | None = None,
    every_recap: bool = False,
) -> tuple[Decimal, int]:
    """Return (spent, incomplete_visit_count) for the given visit queryset or list.

    Incomplete future-visit estimates are left for ``_committed_amount`` so
    they are not double-counted in projected = spent + committed.
    """
    visits_seq = visits if isinstance(visits, list) else list(visits)
    resolved_ids = (
        visit_ids
        if visit_ids is not None
        else [v.id for v in visits_seq]
    )
    if not resolved_ids:
        return ZERO, 0

    if lines_by_visit is None:
        by_visit = cost_lines_by_visit(
            visits_seq,
            BrandCostLine.objects.filter(canonical_visit_id__in=resolved_ids),
            every_recap=every_recap,
        )
    else:
        by_visit = lines_by_visit

    spent = ZERO
    incomplete = 0
    for visit in visits_seq:
        v_lines = by_visit.get(visit.id, [])
        if v_lines:
            known = False
            for line in v_lines:
                amt = signed_line_amount(line)
                if amt is None:
                    incomplete += 1
                    known = True
                    break
                spent += amt
            else:
                known = True
            if not known:
                incomplete += 1
        elif visit.cached_total_cost is not None and not visit.cached_cost_incomplete:
            spent += quantize_money(visit.cached_supported_cost or ZERO)
        elif visit.cached_supported_cost and visit.cached_supported_cost > ZERO:
            if visit.cached_cost_incomplete and visit.visit_date >= today:
                # Future incomplete estimate belongs in committed only.
                incomplete += 1
            else:
                spent += quantize_money(visit.cached_supported_cost)
                if visit.cached_cost_incomplete:
                    incomplete += 1
        else:
            incomplete += 1
    return quantize_money(spent), incomplete


def _load_open_rebooks(
    access: ResolvedWorkspaceAccess,
) -> list[StoreRecommendationAction]:
    qs = StoreRecommendationAction.objects.filter(
        tenant=access.tenant,
        action_type=StoreRecommendationAction.ACTION_REBOOK,
        budget_amount__isnull=False,
    ).exclude(
        status__in={
            StoreRecommendationAction.STATUS_COMPLETED,
            StoreRecommendationAction.STATUS_CANCELLED,
            StoreRecommendationAction.STATUS_DECLINED,
        }
    )
    if access.is_provider_scoped and access.provider_id:
        qs = qs.filter(provider_id=access.provider_id)
    return list(qs)


def _committed_from_preloaded(
    *,
    visits: list[CanonicalVisit],
    lines_by_visit: dict[int, list[BrandCostLine]],
    open_rebooks: list[StoreRecommendationAction],
    start: date,
    end: date,
    today: date,
) -> Decimal:
    """Pure committed-spend rollup from preloaded visits, cost lines, and rebooks."""
    committed = ZERO
    for visit in visits:
        if visit.visit_date < today:
            continue
        if visit.status not in {
            CanonicalVisit.STATUS_SCHEDULED,
            CanonicalVisit.STATUS_IN_PROGRESS,
        }:
            continue
        v_lines = lines_by_visit.get(visit.id, ())
        if any(line.amount is not None for line in v_lines):
            continue
        if visit.cached_cost_incomplete or visit.cached_total_cost is None:
            if visit.cached_supported_cost and visit.cached_supported_cost > ZERO:
                committed += quantize_money(visit.cached_supported_cost)

    for action in open_rebooks:
        if action.target_date is None or (start <= action.target_date <= end):
            if action.outcome_visit_id:
                continue
            committed += quantize_money(action.budget_amount or ZERO)

    return quantize_money(committed)


def _committed_amount(
    access: ResolvedWorkspaceAccess,
    start: date,
    end: date,
    today: date,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> Decimal:
    """Future scheduled visits this month without complete costs + open rebooks.

    Skips visits that already contributed known ``BrandCostLine`` amounts to
    spent, so incomplete cache estimates are never double-counted.
    """
    future = list(
        _visits_qs(access, start, end, states=states, chains=chains)
        .filter(visit_date__gte=today)
        .filter(
            status__in={
                CanonicalVisit.STATUS_SCHEDULED,
                CanonicalVisit.STATUS_IN_PROGRESS,
            }
        )
    )
    future_ids = [v.id for v in future]
    lines_by_visit: dict[int, list[BrandCostLine]] = {}
    if future_ids:
        lines_by_visit = cost_lines_by_visit(
            future,
            BrandCostLine.objects.filter(
                canonical_visit_id__in=future_ids,
                amount__isnull=False,
            ),
            every_recap=access.sees_every_recap,
        )
    return _committed_from_preloaded(
        visits=future,
        lines_by_visit=lines_by_visit,
        open_rebooks=_load_open_rebooks(access),
        start=start,
        end=end,
        today=today,
    )


def _pace_status(
    *,
    target: Decimal | None,
    projected: Decimal,
    expected: Decimal | None,
) -> tuple[PaceStatus, str]:
    if target is None or target <= ZERO:
        return "no_target", "Set a monthly demo budget to see pacing."
    if expected is None or expected <= ZERO:
        return "on_track", "Early in the month — keep booking."
    ratio = projected / expected
    if ratio < (Decimal("1") - PACE_TOLERANCE):
        return (
            "under_booked",
            "Under pace — book more retail demos or lower the target.",
        )
    if ratio > (Decimal("1") + PACE_TOLERANCE):
        return (
            "over_booked",
            "Ahead of pace — watch early overspend before month-end.",
        )
    return "on_track", "Spending is within about 15% of expected pace."


def _load_targets_for_months(
    tenant_id: int, month_starts: list[date]
) -> dict[date, list[ScopeTarget]]:
    from brand_insights.models import DemoBudgetTarget

    by_month: dict[date, list[ScopeTarget]] = {m: [] for m in month_starts}
    if not month_starts:
        return by_month
    rows = DemoBudgetTarget.objects.filter(
        tenant_id=tenant_id, month__in=month_starts
    ).order_by("month", "scope_type", "scope_key")
    for r in rows:
        ms = r.month.replace(day=1)
        by_month.setdefault(ms, []).append(
            ScopeTarget(
                scope_type=r.scope_type,
                scope_key=r.scope_key,
                scope_label=r.scope_label or r.scope_key or r.scope_type,
                target_amount=quantize_money(r.target_amount),
                notes=r.notes or "",
                uuid=str(r.uuid),
            )
        )
    return by_month


def load_targets(tenant_id: int, month: date) -> list[ScopeTarget]:
    month_start = month.replace(day=1)
    return _load_targets_for_months(tenant_id, [month_start]).get(month_start, [])


def workspace_target(targets: list[ScopeTarget]) -> Decimal | None:
    for t in targets:
        if t.scope_type == "workspace":
            return t.target_amount
    return None


def _month_starts_ending_at(anchor: date, months: int) -> list[date]:
    month_starts: list[date] = []
    y, m = anchor.year, anchor.month
    for _ in range(max(1, min(int(months), 12))):
        month_starts.append(date(y, m, 1))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    month_starts.reverse()
    return month_starts


def _load_bulk_pacing_bundle(
    access: ResolvedWorkspaceAccess,
    *,
    month_starts: list[date],
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch visits, cost lines, open rebooks, and budget targets across ``month_starts``
    in 4 flat queries total (replacing 6+ per-month queries)."""
    overall_start = month_starts[0]
    _, overall_end = month_bounds(month_starts[-1])
    all_visits = list(
        _visits_qs(access, overall_start, overall_end, states=states, chains=chains)
    )
    visits_by_month: dict[date, list[CanonicalVisit]] = {m: [] for m in month_starts}
    for v in all_visits:
        ms = v.visit_date.replace(day=1)
        if ms in visits_by_month:
            visits_by_month[ms].append(v)

    lines_by_visit: dict[int, list[BrandCostLine]] = {}
    if all_visits:
        lines_by_visit = cost_lines_by_visit(
            all_visits,
            BrandCostLine.objects.filter(
                canonical_visit_id__in=[v.id for v in all_visits]
            ),
            every_recap=access.sees_every_recap,
        )

    open_rebooks = _load_open_rebooks(access)
    targets_by_month = _load_targets_for_months(access.tenant.id, month_starts)
    return {
        "month_starts": month_starts,
        "visits_by_month": visits_by_month,
        "lines_by_visit": lines_by_visit,
        "open_rebooks": open_rebooks,
        "targets_by_month": targets_by_month,
    }


def _compute_pacing_from_preloaded(
    access: ResolvedWorkspaceAccess,
    *,
    month_start: date,
    today: date,
    visits_list: list[CanonicalVisit],
    lines_by_visit: dict[int, list[BrandCostLine]],
    open_rebooks: list[StoreRecommendationAction],
    targets: list[ScopeTarget],
    include_ntb: bool = True,
    ntb_maps: tuple[dict[int, tuple[int, int]], dict[str, tuple[int, int]]] | None = None,
) -> PacingSummary:
    start, end = month_bounds(month_start)
    days_in_month = end.day
    elapsed_days = max(1, min((today - start).days + 1, days_in_month))
    if today < start:
        elapsed_days = 1
    if today > end:
        elapsed_days = days_in_month
    elapsed_pct = quantize_money(Decimal(elapsed_days) / Decimal(days_in_month))

    visit_count = len(visits_list)
    spent, incomplete = _spent_for_visits(
        visits_list,
        today=today,
        visit_ids=[v.id for v in visits_list],
        lines_by_visit=lines_by_visit,
    )
    committed = _committed_from_preloaded(
        visits=visits_list,
        lines_by_visit=lines_by_visit,
        open_rebooks=open_rebooks,
        start=start,
        end=end,
        today=today,
    )
    projected = quantize_money(spent + committed)

    if include_ntb and visit_count > 0:
        ntb_by_ev, ntb_by_sk = (
            ntb_maps
            if ntb_maps is not None
            else _load_ntb_maps_for_window(access.tenant.id, start, end)
        )
        ft_num, ft_den = _sum_ntb_for_visits(visits_list, ntb_by_ev, ntb_by_sk)
        ntb_c, ntb_pct, cost_ntb = compute_ntb_economics(
            ft_num=ft_num, ft_den=ft_den, spend=spent
        )
    else:
        ft_den = 0
        ntb_c, ntb_pct, cost_ntb = 0, None, None

    labor_missing = visits_missing_labor(visits_list, lines_by_visit, today)
    if labor_missing:
        cost_ntb = None

    target = workspace_target(targets)
    expected = (
        quantize_money(target * elapsed_pct) if target is not None else None
    )
    status, note = _pace_status(
        target=target, projected=projected, expected=target
    )

    return PacingSummary(
        month=month_start,
        month_end=end,
        target_amount=target,
        spent_amount=spent,
        committed_amount=committed,
        projected_amount=projected,
        elapsed_days=elapsed_days,
        days_in_month=days_in_month,
        elapsed_pct=elapsed_pct,
        expected_spend_to_date=expected,
        pace_status=status,
        pace_note=note,
        visit_count=visit_count,
        incomplete_cost_visits=incomplete,
        can_edit_budget=_can_edit(access),
        targets=targets,
        ntb_consumers=ntb_c or 0,
        ntb_base=ft_den,
        ntb_share_pct=ntb_pct,
        cost_per_ntb_trier=cost_ntb,
        labor_missing_visits=labor_missing,
    )


def compute_budget_pacing(
    access: ResolvedWorkspaceAccess,
    *,
    month: date | None = None,
    today: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    include_ntb: bool = True,
) -> PacingSummary:
    today = today or timezone.localdate()
    month_start = (month or today).replace(day=1)
    bundle = _load_bulk_pacing_bundle(
        access, month_starts=[month_start], states=states, chains=chains
    )
    return _compute_pacing_from_preloaded(
        access,
        month_start=month_start,
        today=today,
        visits_list=bundle["visits_by_month"].get(month_start, []),
        lines_by_visit=bundle["lines_by_visit"],
        open_rebooks=bundle["open_rebooks"],
        targets=bundle["targets_by_month"].get(month_start, []),
        include_ntb=include_ntb,
    )


def _group_identity(visit: CanonicalVisit, group_by: GroupBy) -> tuple[str, str]:
    if group_by == "market":
        key = (visit.market or visit.state_code or "unknown").strip() or "unknown"
        label = visit.market or visit.state_code or "Unknown market"
        return key.lower(), label
    if group_by == "sku":
        # SKU grouping uses POS product when available; fall back to visit store.
        return "visit", "All visits (no SKU breakdown without POS)"
    key = (visit.chain_key or "").strip() or (
        f"store:{visit.store_key}" if visit.store_key else "unknown"
    )
    label = (
        visit.chain_label
        or (visit.retailer.name if visit.retailer_id else "")
        or visit.store_label
        or key
    )
    return key.lower(), label or key


def compute_monthly_pacing_trend(
    access: ResolvedWorkspaceAccess,
    *,
    end_month: date | None = None,
    months: int = 6,
    today: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    preloaded_bundle: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return chronological 6-month budget pacing history ending at ``end_month``
    using a single bulk 6-month fetch (no per-month DB loop)."""
    ref_today = today or timezone.localdate()
    anchor = (end_month or ref_today).replace(day=1)
    month_starts = _month_starts_ending_at(anchor, months)
    bundle = (
        preloaded_bundle
        if preloaded_bundle is not None
        else _load_bulk_pacing_bundle(
            access, month_starts=month_starts, states=states, chains=chains
        )
    )

    out: list[dict[str, Any]] = []
    for ms in month_starts:
        p = _compute_pacing_from_preloaded(
            access,
            month_start=ms,
            today=ref_today,
            visits_list=bundle["visits_by_month"].get(ms, []),
            lines_by_visit=bundle["lines_by_visit"],
            open_rebooks=bundle["open_rebooks"],
            targets=bundle["targets_by_month"].get(ms, []),
            include_ntb=False,
        )
        out.append(
            {
                "month": ms.strftime("%Y-%m"),
                "label": ms.strftime("%b %Y"),
                "target_amount": (
                    str(p.target_amount) if p.target_amount is not None else None
                ),
                "spent_amount": str(p.spent_amount),
                "committed_amount": str(p.committed_amount),
                "projected_amount": str(p.projected_amount),
                "visit_count": p.visit_count,
            }
        )
    return out


def compute_pacing_leaderboard_and_trend(
    access: ResolvedWorkspaceAccess,
    *,
    month: date | None = None,
    group_by: GroupBy = "retailer",
    sort_by: Literal["units_per_dollar", "revenue_per_dollar"] = "units_per_dollar",
    months: int = 6,
    today: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> tuple[PacingSummary, list[LeaderboardRow], list[dict[str, Any]]]:
    """Compute current-month pacing, ROI leaderboard, and 6-month trend sharing
    one bulk 6-month visit/cost/rebook/target fetch and one NTB lookup."""
    ref_today = today or timezone.localdate()
    anchor = (month or ref_today).replace(day=1)
    month_starts = _month_starts_ending_at(anchor, months)
    bundle = _load_bulk_pacing_bundle(
        access, month_starts=month_starts, states=states, chains=chains
    )
    anchor_visits = bundle["visits_by_month"].get(anchor, [])
    start, end = month_bounds(anchor)
    ntb_maps = (
        _load_ntb_maps_for_window(access.tenant.id, start, end)
        if anchor_visits
        else ({}, {})
    )
    pacing = _compute_pacing_from_preloaded(
        access,
        month_start=anchor,
        today=ref_today,
        visits_list=anchor_visits,
        lines_by_visit=bundle["lines_by_visit"],
        open_rebooks=bundle["open_rebooks"],
        targets=bundle["targets_by_month"].get(anchor, []),
        include_ntb=True,
        ntb_maps=ntb_maps,
    )
    board = compute_roi_leaderboard(
        access,
        month=anchor,
        group_by=group_by,
        sort_by=sort_by,
        today=ref_today,
        states=states,
        chains=chains,
        preloaded_visits=anchor_visits,
        preloaded_lines_by_visit=bundle["lines_by_visit"],
        preloaded_ntb_maps=ntb_maps,
    )
    trend = compute_monthly_pacing_trend(
        access,
        end_month=anchor,
        months=months,
        today=ref_today,
        states=states,
        chains=chains,
        preloaded_bundle=bundle,
    )
    return pacing, board, trend


def compute_roi_leaderboard(
    access: ResolvedWorkspaceAccess,
    *,
    month: date | None = None,
    group_by: GroupBy = "retailer",
    sort_by: Literal["units_per_dollar", "revenue_per_dollar"] = "units_per_dollar",
    today: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    preloaded_visits: list[CanonicalVisit] | None = None,
    preloaded_lines_by_visit: dict[int, list[BrandCostLine]] | None = None,
    preloaded_ntb_maps: (
        tuple[dict[int, tuple[int, int]], dict[str, tuple[int, int]]] | None
    ) = None,
) -> list[LeaderboardRow]:
    today = today or timezone.localdate()
    month_start = (month or today).replace(day=1)
    start, end = month_bounds(month_start)
    visits = (
        preloaded_visits
        if preloaded_visits is not None
        else list(_visits_qs(access, start, end, states=states, chains=chains))
    )
    if not visits:
        return []

    # Units sold live on the approved recap; a visit made from a receipt has none.
    from pilot.recap_outcomes import (
        fill_visit_outcomes,
        recap_outcomes_by_event,
        recap_window,
    )

    drop_hidden_numbers(visits)
    fill_visit_outcomes(
        visits, recap_outcomes_by_event(access.tenant.id, *recap_window(start, end))
    )

    if preloaded_lines_by_visit is not None:
        lines_by_visit = preloaded_lines_by_visit
    else:
        visit_ids = [v.id for v in visits]
        lines_by_visit = cost_lines_by_visit(
            visits,
            BrandCostLine.objects.filter(canonical_visit_id__in=visit_ids),
            every_recap=access.sees_every_recap,
        )

    finish = (
        _withhold_cost_rates
        if visits_missing_labor(visits, lines_by_visit, today)
        else list
    )

    # POS sales for the month window (matched rows from active import versions only).
    sales_qs = RetailerSalesRow.objects.filter(
        tenant=access.tenant,
        sales_import__is_active_version=True,
        match_status=RetailerSalesRow.MATCH_MATCHED,
        week_start__lte=end,
    ).filter(Q(week_end__gte=start) | Q(week_end__isnull=True, week_start__gte=start))
    if not access.can_view_brand_consolidated and access.provider_id:
        # Provider-scoped: only sales for stores on their visits.
        store_keys = {v.store_key for v in visits if v.store_key}
        sales_qs = sales_qs.filter(store_key__in=store_keys)

    sales_rows = list(
        sales_qs.select_related("product") if group_by == "sku" else sales_qs
    )
    sales_by_store: dict[str, dict[str, Any]] = {}
    for row in sales_rows:
        dollars = (
            quantize_money(row.sales_dollars)
            if row.sales_dollars is not None
            else ZERO
        )
        if row.store_key:
            bucket = sales_by_store.setdefault(
                row.store_key,
                {"units": 0, "dollars": ZERO, "has_units": False},
            )
            if row.register_units is not None:
                bucket["units"] += int(row.register_units)
                bucket["has_units"] = True
            if dollars > ZERO:
                bucket["dollars"] += dollars

    buckets: dict[str, dict[str, Any]] = {}
    ntb_by_ev, ntb_by_sk = (
        preloaded_ntb_maps
        if preloaded_ntb_maps is not None
        else _load_ntb_maps_for_window(access.tenant.id, start, end)
    )

    for visit in visits:
        if group_by == "sku":
            # SKU ranking is built from POS rows below; skip visit buckets here.
            continue
        v_lines = lines_by_visit.get(visit.id, [])
        cost = ZERO
        cost_known = False
        if v_lines:
            cost_known = True
            for line in v_lines:
                amt = signed_line_amount(line)
                if amt is None:
                    cost_known = False
                    break
                cost += amt
        elif visit.cached_supported_cost is not None:
            cost = quantize_money(visit.cached_supported_cost)
            cost_known = not visit.cached_cost_incomplete

        key, label = _group_identity(visit, group_by)
        b = buckets.setdefault(
            key,
            {
                "label": label,
                "visits": 0,
                "cost": ZERO,
                "units": 0,
                "sales": ZERO,
                "has_units": False,
                "has_sales": False,
                "cost_known": True,
                "store_keys": set(),
                "visit_objs": [],
            },
        )
        b["visits"] += 1
        b["visit_objs"].append(visit)
        if cost_known:
            b["cost"] += cost
        else:
            b["cost_known"] = False
            if cost > ZERO:
                b["cost"] += cost
        if visit.rep_observed_units is not None:
            b["units"] += int(visit.rep_observed_units)
            b["has_units"] = True
            if cost > ZERO:
                b["costed_units"] = b.get("costed_units", 0) + int(
                    visit.rep_observed_units
                )
        if visit.store_key:
            b["store_keys"].add(visit.store_key)

    if group_by == "sku":
        sku_ntb_by_key: dict[str, tuple[int, float]] = {}
        sku_ntb_by_name: dict[str, tuple[int, float]] = {}
        scorecard_items: list[Any] = []
        if not access.is_provider_scoped:
            try:
                from recaps.sku_scorecard import _compute_scorecard_sync

                sc = _compute_scorecard_sync(
                    tenant_id=access.tenant.id,
                    tenant_name=access.tenant.name or "",
                    start_d=start,
                    end_d=end,
                    states=states,
                    chains=chains,
                    product_ids=None,
                    limit=48,
                    skip_ai_themes=True,
                )
                scorecard_items = list(sc.items or [])
                for item in scorecard_items:
                    ft_pct = getattr(item, "first_time_pct", None)
                    if ft_pct is None:
                        continue
                    samples_n = max(0, int(getattr(item, "samples_count", 0) or 0))
                    est_ntb = round(samples_n * (float(ft_pct) / 100.0)) if samples_n > 0 else 0
                    sku_ntb_by_key[f"product:{item.product_id}"] = (est_ntb, round(float(ft_pct), 1))
                    pname = (getattr(item, "product_name", "") or "").strip().casefold()
                    if pname:
                        sku_ntb_by_name[pname] = (est_ntb, round(float(ft_pct), 1))
            except Exception:  # noqa: BLE001
                scorecard_items = []

        # Build from POS SKU buckets; attach proportional demo dollars from
        # visits sharing the same store_key as the POS row's store.
        visit_cost_by_store: dict[str, Decimal] = {}
        total_visit_demo_dollars = ZERO
        for visit in visits:
            v_lines = lines_by_visit.get(visit.id, [])
            cost = ZERO
            if v_lines:
                for line in v_lines:
                    amt = signed_line_amount(line)
                    if amt is not None:
                        cost += amt
            elif visit.cached_supported_cost:
                cost = quantize_money(visit.cached_supported_cost)
            total_visit_demo_dollars += cost
            sk = visit.store_key or ""
            if sk:
                visit_cost_by_store[sk] = visit_cost_by_store.get(sk, ZERO) + cost

        # Reuse already-materialized sales rows (with product selected for SKU buckets).
        sales_by_sku_store: dict[str, dict[str, Any]] = {}
        for row in sales_rows:
            if not row.product_id:
                continue
            key = f"product:{row.product_id}"
            bucket = sales_by_sku_store.setdefault(
                key,
                {
                    "label": row.product.name if row.product else row.raw_sku,
                    "units": 0,
                    "dollars": ZERO,
                    "store_keys": set(),
                    "visits": 0,
                },
            )
            if row.register_units is not None:
                bucket["units"] += int(row.register_units)
            if row.sales_dollars is not None:
                bucket["dollars"] += quantize_money(row.sales_dollars)
            if row.store_key:
                bucket["store_keys"].add(row.store_key)

        if not sales_by_sku_store and scorecard_items:
            total_sku_demos = sum(
                max(0, int(getattr(i, "demos_count", 0) or 0)) for i in scorecard_items
            )
            fallback_rows: list[LeaderboardRow] = []
            for item in scorecard_items:
                demos_n = max(0, int(getattr(item, "demos_count", 0) or 0))
                units_n = int(getattr(item, "units_sold", 0) or 0)
                samples_n = int(getattr(item, "samples_count", 0) or 0)
                if demos_n <= 0 and units_n <= 0 and samples_n <= 0:
                    continue
                demo = (
                    quantize_money(
                        total_visit_demo_dollars * (Decimal(demos_n) / Decimal(total_sku_demos))
                    )
                    if total_visit_demo_dollars > ZERO and total_sku_demos > 0 and demos_n > 0
                    else ZERO
                )
                units_opt = units_n if units_n > 0 else None
                upd = (
                    quantize_money(Decimal(units_opt) / demo)
                    if units_opt is not None and demo > ZERO
                    else None
                )
                key = f"product:{item.product_id}"
                ntb_pair = sku_ntb_by_key.get(key)
                ntb_c = ntb_pair[0] if ntb_pair else None
                ntb_pct = ntb_pair[1] if ntb_pair else None
                cost_ntb = (
                    quantize_money(demo / Decimal(ntb_c))
                    if demo > ZERO and ntb_c and ntb_c > 0
                    else None
                )
                fallback_rows.append(
                    LeaderboardRow(
                        group_key=key,
                        group_label=item.product_name or key,
                        visit_count=demos_n,
                        demo_dollars=demo,
                        units=units_opt,
                        sales_dollars=None,
                        units_per_dollar=upd,
                        revenue_per_dollar=None,
                        note="Field recap SKU attribution (upload POS CSV for register revenue/$).",
                        ntb_consumers=ntb_c,
                        ntb_share_pct=ntb_pct,
                        cost_per_ntb_trier=cost_ntb,
                    )
                )
            fallback_rows.sort(
                key=lambda r: (
                    (r.units_per_dollar or ZERO),
                    Decimal(str(r.ntb_share_pct or 0)),
                    r.demo_dollars,
                ),
                reverse=True,
            )
            return finish(fallback_rows)

        # Count visits per store for visit_count attribution.
        visits_by_store: dict[str, int] = {}
        for visit in visits:
            if visit.store_key:
                visits_by_store[visit.store_key] = (
                    visits_by_store.get(visit.store_key, 0) + 1
                )

        rows: list[LeaderboardRow] = []
        for key, data in sales_by_sku_store.items():
            stores = data["store_keys"]
            # Share of demo dollars: sum of visit costs at those stores,
            # split equally across SKUs present at each store (honest, simple).
            demo = ZERO
            vcount = 0
            for sk in stores:
                store_skus = sum(
                    1
                    for other in sales_by_sku_store.values()
                    if sk in other["store_keys"]
                )
                share = Decimal(store_skus) if store_skus else Decimal("1")
                demo += visit_cost_by_store.get(sk, ZERO) / share
                vcount += visits_by_store.get(sk, 0)
            demo = quantize_money(demo)
            units = int(data["units"]) if data["units"] else None
            sales = (
                quantize_money(data["dollars"])
                if data["dollars"] > ZERO
                else None
            )
            upd = (
                quantize_money(Decimal(units) / demo)
                if units is not None and demo > ZERO
                else None
            )
            rpd = (
                quantize_money(sales / demo)
                if sales is not None and demo > ZERO
                else None
            )
            note = ""
            if demo <= ZERO:
                note = "Demo dollars incomplete — rate withheld."
            elif sales is None and units is None:
                note = "No matched retailer sales for this SKU."
            ntb_pair = sku_ntb_by_key.get(key) or sku_ntb_by_name.get(
                (data["label"] or "").strip().casefold()
            )
            ntb_c = ntb_pair[0] if ntb_pair else None
            ntb_pct = ntb_pair[1] if ntb_pair else None
            cost_ntb = (
                quantize_money(demo / Decimal(ntb_c))
                if demo > ZERO and ntb_c and ntb_c > 0
                else None
            )
            rows.append(
                LeaderboardRow(
                    group_key=key,
                    group_label=data["label"] or key,
                    visit_count=vcount,
                    demo_dollars=demo,
                    units=units,
                    sales_dollars=sales,
                    units_per_dollar=upd,
                    revenue_per_dollar=rpd,
                    note=note,
                    ntb_consumers=ntb_c,
                    ntb_share_pct=ntb_pct,
                    cost_per_ntb_trier=cost_ntb,
                )
            )
        reverse = True
        rows.sort(
            key=lambda r: (
                (r.revenue_per_dollar or ZERO)
                if sort_by == "revenue_per_dollar"
                else (r.units_per_dollar or ZERO),
                r.demo_dollars,
            ),
            reverse=reverse,
        )
        return finish(rows)

    # retailer / market buckets: fold in POS sales by store_key.
    rows = []
    for key, data in buckets.items():
        pos_units = 0
        pos_dollars = ZERO
        has_pos_rows = False
        has_pos_units = False
        for sk in data.get("store_keys") or []:
            s = sales_by_store.get(sk)
            if not s:
                continue
            has_pos_rows = True
            if s.get("has_units"):
                has_pos_units = True
                pos_units += int(s["units"])
            pos_dollars += s["dollars"]

        # Prefer POS units only when at least one row actually had units;
        # otherwise fall back to rep-observed (sales dollars may still exist).
        units: int | None
        if has_pos_units:
            units = pos_units
        elif data["has_units"]:
            units = int(data["units"])
        else:
            units = None

        sales = (
            quantize_money(pos_dollars)
            if has_pos_rows and pos_dollars > ZERO
            else None
        )
        demo = quantize_money(data["cost"])
        # Only demos with a recorded cost go in the rate: units from a demo
        # nobody costed would make every dollar look better than it was.
        rate_units = units if has_pos_units else data.get("costed_units")
        upd = (
            quantize_money(Decimal(rate_units) / demo)
            if rate_units is not None and demo > ZERO
            else None
        )
        rpd = (
            quantize_money(sales / demo)
            if sales is not None and demo > ZERO
            else None
        )
        note = ""
        if not data["cost_known"] or demo <= ZERO:
            note = "Demo dollars incomplete — efficiency rates may be understated."
        elif units is None and sales is None:
            note = "No observed units or retailer sales for this group."
        elif sales is None:
            note = "Revenue/dollar withheld — retailer sales unavailable."

        b_ft_num, b_ft_den = _sum_ntb_for_visits(
            data.get("visit_objs") or [], ntb_by_ev, ntb_by_sk
        )
        ntb_c, ntb_pct, cost_ntb = compute_ntb_economics(
            ft_num=b_ft_num, ft_den=b_ft_den, spend=demo
        )

        rows.append(
            LeaderboardRow(
                group_key=key,
                group_label=data["label"],
                visit_count=int(data["visits"]),
                demo_dollars=demo,
                units=units,
                sales_dollars=sales,
                units_per_dollar=upd,
                revenue_per_dollar=rpd,
                note=note,
                ntb_consumers=ntb_c,
                ntb_share_pct=ntb_pct,
                cost_per_ntb_trier=cost_ntb,
            )
        )

    rows.sort(
        key=lambda r: (
            (r.revenue_per_dollar or ZERO)
            if sort_by == "revenue_per_dollar"
            else (r.units_per_dollar or ZERO),
            r.demo_dollars,
        ),
        reverse=True,
    )
    return finish(rows)


def upsert_budget_target(
    access: ResolvedWorkspaceAccess,
    *,
    month: date,
    target_amount: Decimal,
    scope_type: str = "workspace",
    scope_key: str = "",
    scope_label: str = "",
    notes: str = "",
) -> ScopeTarget:
    from brand_insights.models import DemoBudgetTarget

    if not _can_edit(access):
        raise PermissionError("Not allowed to edit demo budget targets.")
    if scope_type not in {
        DemoBudgetTarget.SCOPE_WORKSPACE,
        DemoBudgetTarget.SCOPE_RETAILER,
        DemoBudgetTarget.SCOPE_MARKET,
    }:
        raise ValueError("scope_type must be workspace, retailer, or market.")
    month = month.replace(day=1)
    amount = quantize_money(target_amount)
    if amount < ZERO:
        raise ValueError("target_amount cannot be negative.")
    key = (scope_key or "").strip()
    if scope_type == DemoBudgetTarget.SCOPE_WORKSPACE:
        key = ""
    label = (scope_label or "").strip()
    if scope_type == DemoBudgetTarget.SCOPE_WORKSPACE and not label:
        label = "Workspace"
    row, _ = DemoBudgetTarget.objects.update_or_create(
        tenant=access.tenant,
        month=month,
        scope_type=scope_type,
        scope_key=key,
        defaults={
            "scope_label": label,
            "target_amount": amount,
            "notes": (notes or "").strip(),
            "updated_by": access.user,
        },
    )
    return ScopeTarget(
        scope_type=row.scope_type,
        scope_key=row.scope_key,
        scope_label=row.scope_label,
        target_amount=quantize_money(row.target_amount),
        notes=row.notes or "",
        uuid=str(row.uuid),
    )


def delete_budget_target(access: ResolvedWorkspaceAccess, *, uuid: str) -> bool:
    from brand_insights.models import DemoBudgetTarget

    if not _can_edit(access):
        raise PermissionError("Not allowed to edit demo budget targets.")
    deleted, _ = DemoBudgetTarget.objects.filter(
        tenant=access.tenant, uuid=uuid
    ).delete()
    return deleted > 0
