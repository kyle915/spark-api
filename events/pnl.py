"""Per-event labor cost + spend + live gross margin roll-up ("P&L lens").

Spark already records everything needed to know what an activation
COST — clock-in/clock-out attendance, the booked hourly rate on
AmbassadorJob, and the expense receipts in recaps — AND what it EARNED
(actual non-void ``InvoiceLineItem`` totals, or the contracted
``ProviderAgreement`` rate card when unbilled). This module does the
join, honestly:

  * hours — first clock_in → last clock_out per (event, ambassador)
    from Attendance (Source name based, the modern mobile path). A
    booked BA with no clock pair falls back to the event's SCHEDULED
    duration and the row is flagged ``estimated``.
  * rate — the BA's booked AmbassadorJob.rate.amount for that event's
    job (latest row wins). No rate → that BA contributes 0 and the
    event is flagged ``missing_rates`` (the admin sees the gap instead
    of a silently-wrong number).
  * spend — the expense-receipts collector's per-recap amounts
    (custom 'Account Spend Amount'-style fields + legacy
    account_spend_amount), grouped by event.
  * revenue & margin — batched non-void ``InvoiceLineItem`` sum when
    billed, else estimated billable amount from ``ProviderAgreement``;
    ``gross_margin = billable_revenue - total_cost`` and
    ``gross_margin_pct = round((gross_margin / billable_revenue) * 100, 1)``.

Pure read-side; returns plain dicts for the GraphQL layer.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from django.db.models import Sum


def estimate_event_billable_revenue(
    agreement,
    *,
    hours_total: float,
    spend: float = 0.0,
) -> float | None:
    """Estimate client-billable revenue for one event from a ``ProviderAgreement``
    rate card (contracted demo fee + extra hours + pass-through spend + admin
    fee on configured bases). Returns ``None`` when no rate card applies."""
    if agreement is None:
        return None

    demo_fee_raw = getattr(agreement, "contracted_demo_fee", None)
    extra_rate_raw = getattr(agreement, "extra_hour_rate", None)
    included_h = float(getattr(agreement, "included_hours", 0) or 0)

    cat_totals: dict[str, float] = {}
    if demo_fee_raw is not None:
        demo_fee = float(demo_fee_raw)
        cat_totals["demo_fee"] = demo_fee
        rev = demo_fee
        if extra_rate_raw is not None and hours_total > included_h:
            extra_amt = (hours_total - included_h) * float(extra_rate_raw)
            if extra_amt > 0:
                cat_totals["extra_hours"] = extra_amt
                rev += extra_amt
    elif extra_rate_raw is not None:
        eff_hours = hours_total if hours_total > 0 else included_h
        if eff_hours <= 0:
            return None
        rev = eff_hours * float(extra_rate_raw)
        cat_totals["demo_fee"] = rev
    else:
        return None

    if spend > 0:
        cat_totals["product"] = float(spend)
        rev += float(spend)

    admin_pct = float(getattr(agreement, "admin_fee_percent", 0) or 0)
    admin_bases = getattr(agreement, "admin_fee_bases", None) or []
    if admin_pct > 0 and admin_bases:
        base_sum = sum(cat_totals.get(str(b), 0.0) for b in admin_bases)
        if base_sum > 0:
            rev += base_sum * (admin_pct / 100.0)

    return round(rev, 2)


def _compute_event_pnl_rows(tenant_id: int | None, start: date, end: date) -> list[dict]:
    from ambassadors.models import AmbassadorEvent, Attendance
    from billing.models import Invoice, InvoiceLineItem
    from billing.mutations import _match_provider_agreement
    from events.models import Event
    from jobs.models import AmbassadorJob
    from pilot.models import ProviderAgreement
    from recaps.receipts_export import collect_expense_rows

    events = list(
        Event.objects.filter(
            tenant_id=tenant_id,
            date__date__gte=start,
            date__date__lte=end,
        ).values(
            "id",
            "uuid",
            "name",
            "date",
            "start_time",
            "end_time",
            "event_type_id",
        )
    )
    if not events:
        return []
    event_ids = [e["id"] for e in events]

    # Scheduled duration fallback (hours) per event.
    sched_hours: dict[int, float] = {}
    for e in events:
        st, en = e["start_time"], e["end_time"]
        if st and en and en > st:
            sched_hours[e["id"]] = (en - st).total_seconds() / 3600.0

    # Approved roster per event.
    roster: dict[int, set[int]] = defaultdict(set)
    for ev_id, amb_id in AmbassadorEvent.objects.filter(
        event_id__in=event_ids, is_approved=True
    ).values_list("event_id", "ambassador_id"):
        roster[ev_id].add(amb_id)

    # Clock pairs per (event, ambassador): first in, last out.
    ins: dict[tuple[int, int], object] = {}
    outs: dict[tuple[int, int], object] = {}
    for ev_id, amb_id, src, when in Attendance.objects.filter(
        event_id__in=event_ids,
        source__name__in=["clock_in", "clock_out"],
    ).values_list("event_id", "ambassador_id", "source__name", "clock_time"):
        key = (ev_id, amb_id)
        if src == "clock_in":
            if key not in ins or when < ins[key]:
                ins[key] = when
        else:
            if key not in outs or when > outs[key]:
                outs[key] = when

    # Booked hourly rate per (event, ambassador) — latest AmbassadorJob.
    rates: dict[tuple[int, int], float] = {}
    for ev_id, amb_id, amount in (
        AmbassadorJob.objects.filter(job__event_id__in=event_ids)
        .exclude(rate__isnull=True)
        .order_by("created_at")
        .values_list("job__event_id", "ambassador_id", "rate__amount")
    ):
        rates[(ev_id, amb_id)] = float(amount)

    # Spend per event from the receipts collector (its rows carry the
    # event date/name; we re-key by event via a uuid map).
    spend_by_event: dict[int, float] = defaultdict(float)
    uuid_to_id = {str(e["uuid"]): e["id"] for e in events}
    for row in collect_expense_rows(tenant_id, start, end):
        ev_id = uuid_to_id.get(row.get("event_uuid") or "")
        if ev_id and row["amount"] is not None:
            spend_by_event[ev_id] += float(row["amount"])

    # 1 bulk InvoiceLineItem query (non-void, non-deleted) across all events.
    invoiced_by_event: dict[int, float] = {}
    for row in (
        InvoiceLineItem.objects.filter(
            event_id__in=event_ids,
            invoice__deleted_at__isnull=True,
        )
        .exclude(invoice__status=Invoice.STATUS_VOID)
        .values("event_id")
        .annotate(total_amt=Sum("amount"))
    ):
        ev_id = row["event_id"]
        if ev_id is not None:
            invoiced_by_event[int(ev_id)] = float(row["total_amt"] or 0.0)

    # 1 bulk ProviderAgreement query for this tenant's active rate cards.
    agreements = list(
        ProviderAgreement.objects.filter(
            tenant_id=tenant_id,
            is_active=True,
        )
        .select_related("provider")
        .order_by("-id")
    )

    rows: list[dict] = []
    for e in events:
        ev_id = e["id"]
        labor = 0.0
        hours_total = 0.0
        estimated = False
        missing_rates = 0
        for amb_id in roster.get(ev_id, set()):
            key = (ev_id, amb_id)
            t_in, t_out = ins.get(key), outs.get(key)
            if t_in and t_out and t_out > t_in:
                hours = (t_out - t_in).total_seconds() / 3600.0
            elif ev_id in sched_hours:
                hours = sched_hours[ev_id]
                estimated = True
            else:
                hours = 0.0
                estimated = True
            rate = rates.get(key)
            if rate is None:
                missing_rates += 1
            else:
                labor += hours * rate
            hours_total += hours
        spend = spend_by_event.get(ev_id, 0.0)
        total_cost = round(labor + spend, 2)

        ev_date = e["date"].date() if e["date"] else None
        is_billed = ev_id in invoiced_by_event
        invoiced_revenue = (
            round(invoiced_by_event[ev_id], 2) if is_billed else None
        )
        if is_billed:
            billable_revenue = invoiced_revenue
        else:
            agreement = _match_provider_agreement(
                agreements,
                event_type_id=e.get("event_type_id"),
                ev_date=ev_date,
            )
            billable_revenue = estimate_event_billable_revenue(
                agreement,
                hours_total=hours_total,
                spend=spend,
            )

        if billable_revenue is not None:
            gross_margin = round(billable_revenue - total_cost, 2)
            gross_margin_pct = (
                round((gross_margin / billable_revenue) * 100.0, 1)
                if billable_revenue > 0
                else None
            )
        else:
            gross_margin = None
            gross_margin_pct = None

        rows.append(
            {
                "event_id": ev_id,
                "uuid": str(e["uuid"]),
                "name": e["name"] or "(unnamed)",
                "date": ev_date.isoformat() if ev_date else None,
                "ba_count": len(roster.get(ev_id, set())),
                "hours": round(hours_total, 2),
                "labor_cost": round(labor, 2),
                "spend": round(spend, 2),
                "total_cost": total_cost,
                "estimated": estimated,
                "missing_rates": missing_rates,
                "billable_revenue": billable_revenue,
                "invoiced_revenue": invoiced_revenue,
                "is_billed": is_billed,
                "gross_margin": gross_margin,
                "gross_margin_pct": gross_margin_pct,
            }
        )

    # Cost-bearing, staffed, or billed events only — empty shells are noise.
    rows = [
        r
        for r in rows
        if r["ba_count"] or r["total_cost"] or r["spend"] or r["is_billed"]
    ]
    rows.sort(key=lambda r: (r["date"] or "", r["name"]))
    return rows


def event_pnl_rows(tenant_id: int, start: date, end: date) -> list[dict]:
    if tenant_id is not None:
        from recaps.report_cache import cached_tenant_report

        return cached_tenant_report(
            "event_pnl",
            int(tenant_id),
            {"start": start.isoformat(), "end": end.isoformat()},
            lambda: _compute_event_pnl_rows(tenant_id, start, end),
            ttl=300,
            domain="pilot_pos",
        )
    return _compute_event_pnl_rows(tenant_id, start, end)
