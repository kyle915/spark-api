"""Campaign cost view — what a brand's program cost over a date range.

`campaignCost(startDate, endDate, tenantId?)` rolls the per-event P&L
(events/pnl.py: labor = clock-hours × booked rate, + expense-receipt spend)
up to one row per brand/campaign (tenant) so the founder can see, at a glance,
what each program is costing. Margin is intentionally NOT computed here: Spark
doesn't hold the client sell-price/revenue, so the web page takes an optional
revenue the admin types and computes margin there — the cost side stays 100%
real, sourced from the same clock + rate + receipt data as everything else.
"""
from __future__ import annotations

from datetime import date as _date

import strawberry
from strawberry.relay import to_base64

from events.models import Event
from events.staffing_board import _accessible_tenants
from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsClientOrSparkAdmin


def _per(cost: float, count: int) -> float | None:
    """Cost per unit of output; None (not 0) when there is no output."""
    return round(cost / count, 2) if count and count > 0 else None


def _program_output(tenant_id: int, start, end) -> dict:
    """Samples, engagements and units sold from approved recaps over the same
    inclusive event-date window the cost side uses. Never raises."""
    try:
        from recaps.tenant_overview import (
            _inclusive_dates_to_window,
            _tenant_kpi_totals_window,
        )

        totals = _tenant_kpi_totals_window(
            tenant_id, _inclusive_dates_to_window(start, end)
        )
        return {
            "samples": int(totals.samples_distributed or 0)
            or int(totals.consumers_reached or 0),
            "engagements": int(totals.total_engagements or 0),
            "units_sold": int(totals.products_sold or 0),
        }
    except Exception:  # noqa: BLE001
        return {"samples": 0, "engagements": 0, "units_sold": 0}


@strawberry.type
class CampaignCostRow:
    tenant_id: str
    tenant_name: str
    events: int = 0
    # BA-shifts (sum of assigned BAs across the campaign's events).
    shifts: int = 0
    hours: float = 0.0
    labor_cost: float = 0.0
    spend: float = 0.0
    total_cost: float = 0.0
    # How many events had ≥1 BA with no booked rate (labor understated).
    events_missing_rates: int = 0
    # Live agency revenue & gross margin (invoiced actuals + ProviderAgreement
    # rate-card estimates for unbilled events).
    billable_revenue: float | None = None
    invoiced_revenue: float | None = None
    gross_margin: float | None = None
    gross_margin_pct: float | None = None
    unbilled_events_count: int = 0
    unbilled_estimated_revenue: float = 0.0
    # What the program produced over the same event-date window, so cost
    # can be read per sample / per engagement / per unit sold.
    samples: int = 0
    engagements: int = 0
    units_sold: int = 0
    cost_per_sample: float | None = None
    cost_per_engagement: float | None = None
    cost_per_unit_sold: float | None = None


@strawberry.type
class CampaignCostReport:
    start_date: str
    end_date: str
    rows: list[CampaignCostRow] = strawberry.field(default_factory=list)
    total_labor: float = 0.0
    total_spend: float = 0.0
    total_cost: float = 0.0
    billable_revenue: float | None = None
    invoiced_revenue: float | None = None
    gross_margin: float | None = None
    gross_margin_pct: float | None = None
    unbilled_events_count: int = 0
    unbilled_estimated_revenue: float = 0.0


def _compute_tenant_cost_row(
    tid: int,
    tenant_name: str,
    start: _date,
    end: _date,
) -> dict | None:
    """Compute one tenant's campaign cost rollup (and raw totals for aggregation)."""
    from events.pnl import event_pnl_rows

    ev_rows = event_pnl_rows(tid, start, end)
    if not ev_rows:
        return None
    labor = sum(r["labor_cost"] for r in ev_rows)
    spend = sum(r["spend"] for r in ev_rows)
    total = sum(r["total_cost"] for r in ev_rows)
    hours = sum(r["hours"] for r in ev_rows)
    shifts = sum(r["ba_count"] for r in ev_rows)
    missing = sum(1 for r in ev_rows if r.get("missing_rates"))
    # Spend without labor reads as a cheap program. Every event needs somebody
    # booked and every booked person a pay rate before a cost rate is shown.
    labor_known = all(r["ba_count"] and not r.get("missing_rates") for r in ev_rows)

    billable_vals = [
        float(r["billable_revenue"])
        for r in ev_rows
        if r.get("billable_revenue") is not None
    ]
    invoiced_vals = [
        float(r["invoiced_revenue"])
        for r in ev_rows
        if r.get("invoiced_revenue") is not None
    ]
    row_billable = round(sum(billable_vals), 2) if billable_vals else None
    row_invoiced = round(sum(invoiced_vals), 2) if invoiced_vals else None
    if row_billable is not None:
        row_margin = round(row_billable - total, 2)
        row_margin_pct = (
            round((row_margin / row_billable) * 100.0, 1)
            if row_billable > 0
            else None
        )
    else:
        row_margin = None
        row_margin_pct = None

    unbilled_rows = [r for r in ev_rows if not r.get("is_billed")]
    row_unbilled_count = len(unbilled_rows)
    row_unbilled_est = round(
        sum(
            float(r["billable_revenue"])
            for r in unbilled_rows
            if r.get("billable_revenue") is not None
        ),
        2,
    )
    produced = _program_output(tid, start, end)
    return {
        "labor": labor,
        "spend": spend,
        "total": total,
        "billable": row_billable,
        "invoiced": row_invoiced,
        "unbilled_count": row_unbilled_count,
        "unbilled_est": row_unbilled_est,
        "row": CampaignCostRow(
            samples=produced["samples"],
            engagements=produced["engagements"],
            units_sold=produced["units_sold"],
            cost_per_sample=_per(total, produced["samples"]) if labor_known else None,
            cost_per_engagement=_per(total, produced["engagements"]) if labor_known else None,
            cost_per_unit_sold=_per(total, produced["units_sold"]) if labor_known else None,
            tenant_id=to_base64("TenantType", tid),
            tenant_name=tenant_name or "(unnamed)",
            events=len(ev_rows),
            shifts=shifts,
            hours=round(hours, 2),
            labor_cost=round(labor, 2),
            spend=round(spend, 2),
            total_cost=round(total, 2),
            events_missing_rates=missing,
            billable_revenue=row_billable,
            invoiced_revenue=row_invoiced,
            gross_margin=row_margin,
            gross_margin_pct=row_margin_pct,
            unbilled_events_count=row_unbilled_count,
            unbilled_estimated_revenue=row_unbilled_est,
        ),
    }


@strawberry.type
class CampaignPnlQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def campaign_cost(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        tenant_id: strawberry.ID | None = None,
    ) -> CampaignCostReport:
        """Per-campaign (brand) cost roll-up over [start_date, end_date].
        Tenant-scoped; labor + spend are real, margin is left to the caller."""
        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            from recaps.report_cache import cached_tenant_report

            try:
                start = _date.fromisoformat(str(start_date))
                end = _date.fromisoformat(str(end_date))
            except (TypeError, ValueError):
                return CampaignCostReport(
                    start_date=str(start_date), end_date=str(end_date), rows=[]
                )

            # Internal BA labor pay is strictly Ignite ops-only; never expose
            # ambassador hourly pay as brand cost to client or agency roles.
            if not is_admin:
                return CampaignCostReport(
                    start_date=start.isoformat(),
                    end_date=end.isoformat(),
                    rows=[],
                )

            def _compute_for_tenants(target_ids: set[int]) -> CampaignCostReport:
                if not target_ids:
                    return CampaignCostReport(
                        start_date=start.isoformat(),
                        end_date=end.isoformat(),
                        rows=[],
                    )
                from tenants.models import Tenant

                names = dict(
                    Tenant.objects.filter(id__in=target_ids).values_list("id", "name")
                )

                rows: list[CampaignCostRow] = []
                t_labor = t_spend = t_total = 0.0
                t_billable = t_invoiced = 0.0
                any_billable = any_invoiced = False
                t_unbilled_count = 0
                t_unbilled_est = 0.0
                start_iso = start.isoformat()
                end_iso = end.isoformat()
                for tid in sorted(target_ids):
                    tname = names.get(tid) or "(unnamed)"
                    entry = cached_tenant_report(
                        "campaignCostTenantRow",
                        tid,
                        {"s": start_iso, "e": end_iso, "adm": True, "v": 2},
                        lambda _tid=tid, _name=tname: _compute_tenant_cost_row(
                            _tid, _name, start, end
                        ),
                        deepcopy_result=False,
                        domain="pilot_pos",
                    )
                    if entry is None:
                        continue
                    t_labor += entry["labor"]
                    t_spend += entry["spend"]
                    t_total += entry["total"]
                    if entry["billable"] is not None:
                        t_billable += entry["billable"]
                        any_billable = True
                    if entry["invoiced"] is not None:
                        t_invoiced += entry["invoiced"]
                        any_invoiced = True
                    t_unbilled_count += entry["unbilled_count"]
                    t_unbilled_est += entry["unbilled_est"]
                    rows.append(entry["row"])

                rows.sort(key=lambda r: r.total_cost, reverse=True)
                rep_billable = round(t_billable, 2) if any_billable else None
                rep_invoiced = round(t_invoiced, 2) if any_invoiced else None
                if rep_billable is not None:
                    rep_margin = round(rep_billable - t_total, 2)
                    rep_margin_pct = (
                        round((rep_margin / rep_billable) * 100.0, 1)
                        if rep_billable > 0
                        else None
                    )
                else:
                    rep_margin = None
                    rep_margin_pct = None
                return CampaignCostReport(
                    start_date=start_iso,
                    end_date=end_iso,
                    rows=rows,
                    total_labor=round(t_labor, 2),
                    total_spend=round(t_spend, 2),
                    total_cost=round(t_total, 2),
                    billable_revenue=rep_billable,
                    invoiced_revenue=rep_invoiced,
                    gross_margin=rep_margin,
                    gross_margin_pct=rep_margin_pct,
                    unbilled_events_count=t_unbilled_count,
                    unbilled_estimated_revenue=round(t_unbilled_est, 2),
                )

            if resolved_tid is not None:
                return cached_tenant_report(
                    "campaignCost",
                    resolved_tid,
                    {"s": start.isoformat(), "e": end.isoformat(), "adm": True, "v": 2},
                    lambda: _compute_for_tenants(
                        {
                            t
                            for t in Event.objects.filter(
                                tenant_id=resolved_tid,
                                date__date__gte=start,
                                date__date__lte=end,
                            )
                            .values_list("tenant_id", flat=True)
                            .distinct()
                            if t is not None
                        }
                    ),
                    deepcopy_result=False,
                    domain="pilot_pos",
                )

            # Which tenants are in scope AND actually have events in range.
            tid_qs = (
                Event.objects.filter(
                    date__date__gte=start, date__date__lte=end
                )
                .values_list("tenant_id", flat=True)
                .distinct()
            )
            tenant_ids = {t for t in tid_qs if t is not None}
            return _compute_for_tenants(tenant_ids)

        return await run_offthread(_go)
