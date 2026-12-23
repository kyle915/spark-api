"""Approved recaps as visits, for the reports built on ``CanonicalVisit``.

A visit row only exists once a receipt is booked or an import runs, and one
made from a receipt stays "scheduled" with no units. Reports that read visit
rows alone therefore missed most demos and showed no units sold. These
helpers fill the gap when a report is read. Nothing here is saved.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from pilot.models import CanonicalVisit, ProviderSourceInclusionRule
from pilot.visible_rows import (
    cost_lines_prefetch,
    drop_hidden_numbers,
    visits_counted,
)


def recap_outcomes_by_event(tenant_id: int, start: date, end: date) -> dict[int, dict]:
    """``{event id: {day, store, city, state, units, sampled, base}}`` from
    approved recaps, on the same basis as the program report (``recap_facts``).
    ``units`` / ``sampled`` are None when no recap recorded them. ``base`` is
    what the main dashboard divides ``units`` by (people engaged at a dry demo)."""
    from recaps.explain_facts import recap_facts

    out: dict[int, dict] = {}
    for f in recap_facts(tenant_id, start, end):
        event_id = f.get("event_id")
        if not event_id:
            continue
        row = out.setdefault(
            int(event_id),
            {
                "day": f["day"],
                "store": f.get("store") or f.get("title_place") or "",
                "city": f.get("city") or "",
                "state": f.get("state") or "",
                "units": None,
                "sampled": None,
                "base": 0,
            },
        )
        row["base"] += int(f.get("base") or 0)
        for target, source in (("units", "units"), ("sampled", "consumers")):
            if f.get(source) is not None:
                row[target] = (row[target] or 0) + int(f[source])
    return out


def fill_visit_outcomes(visits: list[Any], outcomes: dict[int, dict]) -> None:
    """Set units / samples on in-memory ``visits`` from their event's recaps.

    A number already on any visit of the event wins, and an event with
    several visit rows is filled once, so nothing is counted twice.
    ``recap_rate_base`` is set where no visit row logged samples: a rate
    divides that event's units by it, not by the samples filled in.
    """
    logged = {
        v.event_id
        for v in visits
        if v.event_id and v.samples_distributed is not None
    }
    for v in visits:
        if v.event_id in outcomes and v.event_id not in logged:
            v.recap_rate_base = outcomes[v.event_id]["base"]
            logged.add(v.event_id)
    for field, source in (
        ("rep_observed_units", "units"),
        ("samples_distributed", "sampled"),
    ):
        done = {
            v.event_id for v in visits if v.event_id and getattr(v, field) is not None
        }
        for v in visits:
            if not v.event_id or v.event_id in done:
                continue
            outcome = outcomes.get(v.event_id)
            value = outcome.get(source) if outcome else None
            if value is not None:
                setattr(v, field, int(value))
                done.add(v.event_id)


def count_open_recaps(
    visits: list[Any], tenant_id: int, *, waiting: bool = False
) -> None:
    """Give in-memory ``visits`` that hold a hidden recap's numbers the numbers
    of the event's open recaps instead. The other visits are left alone."""
    changed = drop_hidden_numbers(visits, waiting=waiting)
    if not changed:
        return
    days = [v.visit_date for v in changed]
    events = {v.event_id for v in changed}
    fill_visit_outcomes(
        [v for v in visits if v.event_id in events],
        recap_outcomes_by_event(tenant_id, *recap_window(min(days), max(days))),
    )


def visits_from_recaps(
    tenant,
    start: date,
    end: date,
    outcomes: dict[int, dict],
    *,
    every_recap: bool = False,
) -> list[Any]:
    """Visits for recapped events that no completed visit row covers.

    Uses the event's open visit row when there is one (it holds the booked
    costs), else an unsaved one. An event whose visit was completed,
    cancelled, archived or left out of combined reporting is not re-added.
    """
    from events.models import Event
    from brand_insights.facts import store_identity

    in_window = {eid for eid, o in outcomes.items() if start <= o["day"] <= end}
    if not in_window:
        return []
    excluded_providers: set[Any] = set(
        ProviderSourceInclusionRule.objects.filter(
            tenant=tenant, include_in_combined_reporting=False
        ).values_list("provider_id", flat=True)
    )
    closed = {
        CanonicalVisit.STATUS_COMPLETED,
        CanonicalVisit.STATUS_CANCELLED,
        CanonicalVisit.STATUS_ARCHIVED,
    }
    open_rows: dict[int, Any] = {}
    settled: set[int] = set()
    rows: list[Any] = list(
        visits_counted(
            CanonicalVisit.objects.filter(tenant=tenant, event_id__in=in_window),
            every_recap=every_recap,
        )
        .select_related("primary_provider")
        .prefetch_related(cost_lines_prefetch(every_recap=every_recap))
        .order_by("id")
    )
    for v in rows:
        if (
            v.status in closed
            or v.exclude_from_aggregates
            or v.primary_provider_id in excluded_providers
        ):
            settled.add(v.event_id)
        else:
            open_rows.setdefault(v.event_id, v)

    out: list[Any] = [v for eid, v in open_rows.items() if eid not in settled]
    missing = in_window - settled - set(open_rows)
    for event in Event.objects.filter(tenant=tenant, id__in=missing).select_related(
        "retailer"
    ):
        o = outcomes[event.id]
        name = o["store"] or (event.retailer.name if event.retailer else "")
        s_key, s_label, c_key, c_label = store_identity(
            name, event.address or "", o["city"], o["state"]
        )
        out.append(
            CanonicalVisit(
                tenant=tenant,
                event=event,
                store_key=s_key,
                store_label=s_label,
                chain_key=c_key,
                chain_label=c_label,
                address=event.address or "",
                city=o["city"],
                state_code=o["state"],
                market=o["city"] or o["state"],
                visit_date=o["day"],
                status=CanonicalVisit.STATUS_COMPLETED,
            )
        )
    return out


def recap_window(start: date, end: date) -> tuple[date, date]:
    """A day wider each side: a visit is dated at the venue, a recap by event."""
    return start - timedelta(days=1), end + timedelta(days=1)
