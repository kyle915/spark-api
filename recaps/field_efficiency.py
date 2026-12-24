"""Where and when a program performs: samples and units per staffed hour.

Answers "which stores and time slots convert" for the program report:

* totals — samples per hour and units sold per hour across the window
* conversion — the program's own rate, from the recaps that count in it, so
  this table and the Conversion figure never print two rates for one window
* by weekday and by part of day (venue-local time)
* top stores by units sold, one row per physical store, with their own
  per-hour rates

Built from the same sources as everything else so the figures agree:
sampled / sold come from the recap field matchers the recap cards use
(``_consumers_sampled_from_fields`` / ``_sold_units_from_fields``), and
staffed hours come from the clock punches behind Campaign Cost
(``events.pnl.event_pnl_rows``). Approved, non-archived custom recaps only,
windowed by EVENT date.

An event with no clocked hours still counts toward sampled/sold totals but
is left out of every per-hour rate — dividing by zero hours, or by an
assumed shift length, would invent a number.

A rate the clock cannot support is held (returned as null) rather than
printed. One person cannot sustain more than one sample every 30 seconds
(120 samples an hour) or one unit sold a minute (60 an hour) across the
clocked time. Chevron at 5,500 samples an hour and Albertsons at 294 are
held; the units-sold count on that row stays.

The Friday / midday sentence is worded from the day and shift rows after
those rates are held. Spark still owns samples per hour and units per hour.

READ-ONLY.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from datetime import date

from recaps.consumer_breakdown import name_stores
from recaps.models import CustomFieldValue, CustomRecap
from recaps.tenant_overview import (
    _approved_only,
    _conversion_pct,
    _filter_event_window,
    _inclusive_dates_to_window,
    conversion_window_totals,
    kpi_field_map_for_templates,
)
from recaps.types import (
    _consumers_sampled_from_fields,
    _samples_given_from_fields,
    _sold_units_from_fields,
)

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAYPARTS = ["Morning", "Midday", "Afternoon", "Evening"]
TOP_STORES = 10
# Faster than this, the clock does not support the rate.
MAX_SAMPLES_PER_HOUR = 120
MAX_UNITS_PER_HOUR = 60
_DAY_NAMES = {
    "Mon": "Mondays",
    "Tue": "Tuesdays",
    "Wed": "Wednesdays",
    "Thu": "Thursdays",
    "Fri": "Fridays",
    "Sat": "Saturdays",
    "Sun": "Sundays",
}


def daypart_for_hour(hour: int) -> str:
    """Morning <11, Midday 11–2, Afternoon 2–5, Evening 5+ (venue local)."""
    if hour < 11:
        return "Morning"
    if hour < 14:
        return "Midday"
    if hour < 17:
        return "Afternoon"
    return "Evening"


def _rate(amount: int, hours: float) -> float | None:
    return round(amount / hours, 1) if hours > 0 else None


def _hold(rate: float | None, ceiling: float) -> tuple[float | None, bool]:
    """Null a per-hour figure the clocked time cannot support."""
    if rate is None or rate <= ceiling:
        return rate, False
    return None, True


def _bucket() -> dict:
    return {
        "recaps": 0,
        "sampled": 0,
        "sold": 0,
        "conv_sold": 0,
        "conv_base": 0,
        "hours": 0.0,
        "timed_sampled": 0,
        "timed_sold": 0,
    }


def _finish(label: str, b: dict) -> tuple[dict, bool]:
    samples, held_samples = _hold(
        _rate(b["timed_sampled"], b["hours"]), MAX_SAMPLES_PER_HOUR
    )
    units, held_units = _hold(_rate(b["timed_sold"], b["hours"]), MAX_UNITS_PER_HOUR)
    recaps = b["recaps"]
    sampled_total = b["sampled"]
    sold_total = b["sold"]
    return {
        "label": label,
        "recaps": recaps,
        "sampled": sampled_total,
        "sold": sold_total,
        "hours": round(b["hours"], 1),
        # Rates use only the recaps that have clocked hours behind them.
        "samples_per_hour": samples,
        "units_per_hour": units,
        # The program's own conversion: only the recaps that count in its rate.
        "conversion_sold": b["conv_sold"],
        "conversion_base": b["conv_base"],
        "conversion_pct": _conversion_pct(b["conv_sold"], b["conv_base"]),
        "avg_units_per_visit": round(sold_total / recaps, 1) if recaps > 0 else None,
        "avg_consumers_per_visit": round(sampled_total / recaps, 1) if recaps > 0 else None,
    }, held_samples or held_units


def summarize_efficiency(rows: list[dict]) -> dict:
    """Pure roll-up. Each row: ``sampled``, ``sold``, ``hours`` (0 when no
    clock data), ``weekday`` (0=Mon or None), ``hour`` (0–23 or None),
    ``store`` (display name) and, for a physical store, ``door`` (its
    identity), ``where`` and ``address``
    (:func:`recaps.consumer_breakdown.locate_rows`). Rows without a ``door``
    group by name. ``conv_sold`` and ``conv_base`` are the recap's share of
    the program's conversion
    (:func:`recaps.tenant_overview.conversion_window_totals`), left out when
    the recap is not in that rate."""
    total = _bucket()
    by_day = OrderedDict((d, _bucket()) for d in WEEKDAYS)
    by_part = OrderedDict((p, _bucket()) for p in DAYPARTS)
    grid: dict[tuple[str, str], dict] = {
        (d, p): _bucket() for d in WEEKDAYS for p in DAYPARTS
    }
    stores: dict[str, dict] = {}

    def add(b: dict, r: dict) -> None:
        b["recaps"] += 1
        b["sampled"] += r["sampled"]
        b["sold"] += r["sold"]
        b["conv_sold"] += r.get("conv_sold", 0)
        b["conv_base"] += r.get("conv_base", 0)
        if r["hours"] > 0:
            b["hours"] += r["hours"]
            b["timed_sampled"] += r["sampled"]
            b["timed_sold"] += r["sold"]

    for r in rows:
        add(total, r)
        day_lbl = WEEKDAYS[r["weekday"]] if r.get("weekday") is not None else None
        part_lbl = daypart_for_hour(r["hour"]) if r.get("hour") is not None else None
        if day_lbl is not None:
            add(by_day[day_lbl], r)
        if part_lbl is not None:
            add(by_part[part_lbl], r)
        if day_lbl is not None and part_lbl is not None:
            add(grid[(day_lbl, part_lbl)], r)
        name = (r.get("store") or "").strip()
        if name:
            add(stores.setdefault(r.get("door") or name.casefold(), _bucket()), r)
    # Named as the store ranking names them, so one store reads the same in both.
    labels = name_stores(rows)

    top = sorted(
        ((labels[key], bucket) for key, bucket in stores.items()),
        key=lambda kv: (-kv[1]["sold"], -kv[1]["sampled"], kv[0].casefold()),
    )

    def _rows(pairs) -> tuple[list[dict], int]:
        finished: list[dict] = []
        held = 0
        for label, bucket in pairs:
            row, was_held = _finish(label, bucket)
            finished.append(row)
            held += int(was_held)
        return finished, held

    total_row, total_held = _finish("All activations", total)
    by_weekday, weekday_held = _rows((d, b) for d, b in by_day.items() if b["recaps"])
    by_daypart, daypart_held = _rows((p, b) for p, b in by_part.items() if b["recaps"])
    top_stores, store_held = _rows(top[:TOP_STORES])

    heatmap: list[dict] = []
    for d in WEEKDAYS:
        for p in DAYPARTS:
            b = grid[(d, p)]
            row, _ = _finish(f"{d} {p}", b)
            heatmap.append(
                {
                    "weekday": d,
                    "daypart": p,
                    "recaps": row["recaps"],
                    "sampled": row["sampled"],
                    "sold": row["sold"],
                    "hours": row["hours"],
                    "samples_per_hour": row["samples_per_hour"],
                    "units_per_hour": row["units_per_hour"],
                    "conversion_sold": row["conversion_sold"],
                    "conversion_base": row["conversion_base"],
                    "conversion_pct": row["conversion_pct"],
                    "avg_units_per_visit": row["avg_units_per_visit"],
                    "avg_consumers_per_visit": row["avg_consumers_per_visit"],
                }
            )

    return {
        "total": total_row,
        "by_weekday": by_weekday,
        "by_daypart": by_daypart,
        "top_stores": top_stores,
        "heatmap": heatmap,
        "recaps_without_hours": sum(1 for r in rows if r["hours"] <= 0),
        "rates_held": total_held + weekday_held + daypart_held + store_held,
    }


def _best_slice(rows: list[dict], min_recaps: int = 2) -> dict | None:
    """The slice with the best units-per-hour among rows whose rate was kept.
    Falls back to samples per hour when nothing was sold."""
    solid = [r for r in rows if r["recaps"] >= min_recaps and r["hours"] > 0]
    by_sold = [r for r in solid if (r["units_per_hour"] or 0) > 0]
    pool = by_sold or [r for r in solid if (r["samples_per_hour"] or 0) > 0]
    if not pool:
        return None
    key = (
        (lambda r: r["units_per_hour"] or 0)
        if by_sold
        else (lambda r: r["samples_per_hour"] or 0)
    )
    return max(pool, key=key)


def _slice_sold(row: dict | None) -> bool:
    return row is not None and (row["units_per_hour"] or 0) > 0


def _slice_line(row: dict, *, sold: bool) -> str:
    verb = "sell the most per hour" if sold else "sample the most per hour"
    if row["label"] in _DAY_NAMES:
        return f"{_DAY_NAMES[row['label']]} {verb}."
    return f"{row['label']} shifts {verb}."


def efficiency_headline(summary: dict) -> str:
    """The day and shift line, from rows whose per-hour figures were kept.

    A day picked by units sold and a shift picked by samples are two
    sentences. One verb would call the samples shift a sales leader.
    """
    day = _best_slice(summary["by_weekday"])
    part = _best_slice(summary["by_daypart"])
    day_sold = _slice_sold(day)
    part_sold = _slice_sold(part)
    if day and part and day_sold != part_sold:
        return f"{_slice_line(day, sold=day_sold)} {_slice_line(part, sold=part_sold)}"
    verb = "sell the most per hour" if day_sold or part_sold else "sample the most per hour"
    if day and part:
        name = _DAY_NAMES.get(day["label"], day["label"])
        return f"{name} and {part['label'].lower()} shifts {verb}."
    if day:
        return _slice_line(day, sold=day_sold)
    if part:
        return _slice_line(part, sold=part_sold)
    return ""


def efficiency_draft(summary: dict):
    """Facts for the day/shift sentence: cleaned day and shift rows only."""
    from recaps.explain_text import Draft

    template = efficiency_headline(summary)
    if not template:
        return None
    lines = [
        "Day and shift rows after per-hour figures the clock cannot support were removed.",
        "Do not mention a store. Do not mention a rate that is not listed.",
    ]
    for group, rows in (
        ("Day", summary["by_weekday"]),
        ("Shift", summary["by_daypart"]),
    ):
        for row in rows:
            if row["samples_per_hour"] is None and row["units_per_hour"] is None:
                continue
            bits = [f"{group} {row['label']}: {row['recaps']} activations"]
            if row["samples_per_hour"] is not None:
                bits.append(f"{row['samples_per_hour']} samples per hour")
            if row["units_per_hour"] is not None:
                bits.append(f"{row['units_per_hour']} units sold per hour")
            lines.append(", ".join(bits) + ".")
    return Draft("headline", template, "\n".join(lines))


def _with_headline(tenant_id: int, start: date | None, end: date | None, summary: dict) -> dict:
    """Word the day/shift line. The template is used when the model is out
    or adds a number that is not in the cleaned tables."""
    draft = efficiency_draft(summary)
    if draft is None:
        summary["headline"] = ""
        summary["headline_source"] = "template"
        return summary
    try:
        from recaps import explain_text

        written = explain_text.write(
            tenant_id,
            "field_efficiency",
            explain_text.window_key(start, end),
            [draft],
        )[0]
        summary["headline"] = written.text
        summary["headline_source"] = written.source
    except Exception:  # noqa: BLE001 — the tables still stand without the sentence
        summary["headline"] = draft.template
        summary["headline_source"] = "template"
    return summary


def _resolve_efficiency_store(recap, aliases: dict[str, str]) -> str:
    """The name half of :func:`_efficiency_place`."""
    return _efficiency_place(recap, aliases)[0]


def _efficiency_place(recap, aliases: dict[str, str]) -> tuple[str, bool]:
    """A recap's display store in the same order as consumer_breakdown,
    falling back to a clean walk-in place/address without leading dates, and
    whether it names a store (not an event venue, an event or an address)."""
    from events.retailer_aliases import is_junk_name
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.consumer_breakdown import (
        KIND_VENUE,
        _PROGRAM_SEP,
        _WALKIN_DATE,
        _store,
        place_from_walkin_title,
    )

    event = recap.event
    req = getattr(event, "request", None) if event is not None else None
    number = getattr(recap, "store_number", None)
    named = _store(
        getattr(getattr(recap, "retailer", None), "name", None),
        getattr(getattr(event, "retailer", None), "name", None),
        getattr(getattr(req, "retailer", None), "name", None),
        getattr(req, "retailer_name", None),
        aliases=aliases,
        store_number=number,
    )
    if named:
        return named, True

    if event is None:
        return "", False
    raw_name = (getattr(event, "name", None) or "").strip()
    if not raw_name:
        return "", False
    if not _WALKIN_DATE.match(raw_name):
        return clean_store_display_name(raw_name, aliases), False

    event_type_name = getattr(getattr(event, "event_type", None), "name", None)
    label, kind = place_from_walkin_title(
        raw_name, getattr(event, "address", None), event_type_name
    )
    if label:
        if kind == KIND_VENUE:
            return label, False
        named = _store(label, aliases=aliases, store_number=number)
        if named:
            return named, True

    # Bare street-address walk-in: strip "M/D/YYYY - " and trailing " · <program>".
    stripped = _WALKIN_DATE.sub("", raw_name).strip()
    while _PROGRAM_SEP in stripped:
        cut = stripped.rfind(_PROGRAM_SEP)
        tail = stripped[cut + len(_PROGRAM_SEP) :]
        if tail.count("(") != tail.count(")"):
            break
        stripped = stripped[:cut].rstrip()
    if stripped and is_junk_name(stripped):
        return "", False
    return stripped, False


def tenant_field_efficiency(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    from django.conf import settings
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in (distributor_ids or [])})
    cache_params: dict = {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "ai": bool(getattr(settings, "OPENAI_API_KEY", "")),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist
    return cached_tenant_report(
        # v2: one row per physical store, the program's own conversion.
        "tenant_field_efficiency_v2",
        tenant_id,
        cache_params,
        lambda: _compute_tenant_field_efficiency(
            tenant_id,
            start,
            end,
            states=norm_states,
            chains=norm_chains,
            distributor_ids=norm_dist or None,
        ),
        domain="core_recaps",
        # Its sentence comes from the AI service.
        share=False,
    )


_EVENT_ONLY_FIELDS = (
    "event__id",
    "event__name",
    "event__date",
    "event__start_time",
    "event__end_time",
    "event__address",
    "event__timezone_id",
    "event__timezone__code",
    "event__timezone__name",
    "event__state_id",
    "event__state__code",
    "event__retailer_id",
    "event__retailer__name",
    "event__event_type_id",
    "event__event_type__name",
    "event__request_id",
    "event__request__retailer_id",
    "event__request__retailer__name",
    "event__request__retailer_name",
)


def _clock_hours_by_event(
    event_ids: set[int],
    sched_hours_by_event: dict[int, float],
) -> dict[int, float]:
    """Lightweight staffed-hours lookup per event using only ``AmbassadorEvent``
    and ``Attendance`` + already-loaded ``Event`` scheduled durations.

    Avoids ``events.pnl.event_pnl_rows`` (which also pulls AmbassadorJob rates,
    expense receipts, InvoiceLineItems, and ProviderAgreements).
    """
    if not event_ids:
        return {}
    from ambassadors.models import AmbassadorEvent, Attendance

    id_list = list(event_ids)
    roster: dict[int, set[int]] = defaultdict(set)
    for ev_id, amb_id in AmbassadorEvent.objects.filter(
        event_id__in=id_list, is_approved=True
    ).values_list("event_id", "ambassador_id"):
        if ev_id is not None and amb_id is not None:
            roster[int(ev_id)].add(int(amb_id))

    ins: dict[tuple[int, int], object] = {}
    outs: dict[tuple[int, int], object] = {}
    clocked_bas: dict[int, set[int]] = defaultdict(set)
    for ev_id, amb_id, src, when in Attendance.objects.filter(
        event_id__in=id_list,
        source__name__in=["clock_in", "clock_out"],
    ).values_list("event_id", "ambassador_id", "source__name", "clock_time"):
        if ev_id is None or amb_id is None or when is None:
            continue
        key = (int(ev_id), int(amb_id))
        if src == "clock_in":
            if key not in ins or when < ins[key]:
                ins[key] = when
        else:
            if key not in outs or when > outs[key]:
                outs[key] = when
        if key in ins and key in outs:
            clocked_bas[int(ev_id)].add(int(amb_id))

    hours_by_event: dict[int, float] = {}
    for ev_id in event_ids:
        bas = roster.get(ev_id) or clocked_bas.get(ev_id)
        if not bas:
            continue
        sched = sched_hours_by_event.get(ev_id)
        total_h = 0.0
        for amb_id in bas:
            key = (ev_id, amb_id)
            t_in, t_out = ins.get(key), outs.get(key)
            if t_in is not None and t_out is not None and t_out > t_in:
                total_h += (t_out - t_in).total_seconds() / 3600.0
            elif ev_id in roster and sched is not None:
                total_h += sched
        if total_h > 0:
            hours_by_event[ev_id] = round(total_h, 2)
    return hours_by_event


def _compute_tenant_field_efficiency(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.consumer_breakdown import locate_rows
    from recaps.models import ConsumerEngagements, Recap
    from utils.graphql.territory import recap_chains_q, recap_states_q
    from utils.tz import iana_for_us_state, resolve_zoneinfo, _try_zone

    window = _inclusive_dates_to_window(start, end)
    recaps_qs = _filter_event_window(
        _approved_only(
            CustomRecap.objects.filter(tenant_id=tenant_id, archived_at__isnull=True),
            "",
        ),
        "event__",
        window,
    )
    legacy_qs = _filter_event_window(
        _approved_only(
            Recap.objects.filter(event__tenant_id=tenant_id, archived_at__isnull=True),
            "",
        ),
        "event__",
        window,
    )
    st_q = recap_states_q(states)
    ch_q_custom = recap_chains_q(chains, is_custom=True)
    ch_q_legacy = recap_chains_q(chains, is_custom=False)
    if st_q is not None:
        recaps_qs = recaps_qs.filter(st_q)
        legacy_qs = legacy_qs.filter(st_q)
    if ch_q_custom is not None:
        recaps_qs = recaps_qs.filter(ch_q_custom)
    if ch_q_legacy is not None:
        legacy_qs = legacy_qs.filter(ch_q_legacy)
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        dq = recap_distributor_q(distributor_ids)
        recaps_qs = recaps_qs.filter(dq)
        legacy_qs = legacy_qs.filter(dq)
    recaps = list(
        recaps_qs.select_related(
            "retailer",
            "event",
            "event__timezone",
            "event__retailer",
            "event__state",
            "event__event_type",
            "event__request",
            "event__request__retailer",
        ).only(
            "id",
            "custom_recap_template_id",
            "store_number",
            "retailer_id",
            "retailer__name",
            "event_id",
            *_EVENT_ONLY_FIELDS,
        )
    )
    legacy_recaps = list(
        legacy_qs.select_related(
            "retailer",
            "event",
            "event__timezone",
            "event__retailer",
            "event__state",
            "event__event_type",
            "event__request",
            "event__request__retailer",
        ).only(
            "id",
            "total_engagements",
            "products_sold",
            "retailer_id",
            "retailer__name",
            "event_id",
            *_EVENT_ONLY_FIELDS,
        )
    )
    if not recaps and not legacy_recaps:
        summary = _with_headline(tenant_id, start, end, summarize_efficiency([]))
        summary["retailers"] = []
        return summary

    pairs: dict[int, list[tuple[str | None, str | None]]] = {}
    template_ids = {
        int(r.custom_recap_template_id)
        for r in recaps
        if getattr(r, "custom_recap_template_id", None)
    }
    kpi_tagged_by_fid = kpi_field_map_for_templates(tenant_id, template_ids)
    if kpi_tagged_by_fid and recaps:
        values = (
            CustomFieldValue.objects.filter(
                custom_recap_id__in=[r.id for r in recaps],
                custom_field_id__in=list(kpi_tagged_by_fid),
            )
            .values_list("custom_recap_id", "custom_field_id", "value")
            .order_by("custom_recap_id", "id")
        )
        for recap_id, field_id, value in values.iterator(chunk_size=5000):
            pairs.setdefault(recap_id, []).append(
                (kpi_tagged_by_fid[int(field_id)], value)
            )

    legacy_sampled_by_id: dict[int, int] = {}
    if legacy_recaps:
        for lid, tot_c in ConsumerEngagements.objects.filter(
            recap_id__in=[r.id for r in legacy_recaps]
        ).values_list("recap_id", "total_consumer"):
            legacy_sampled_by_id[int(lid)] = legacy_sampled_by_id.get(int(lid), 0) + max(
                0, int(tot_c or 0)
            )

    all_recap_objs = [*recaps, *legacy_recaps]
    event_ids: set[int] = set()
    sched_hours_by_event: dict[int, float] = {}
    for r in all_recap_objs:
        ev = r.event
        if ev is None:
            continue
        ev_id = int(ev.id)
        event_ids.add(ev_id)
        if ev_id not in sched_hours_by_event:
            st, en = getattr(ev, "start_time", None), getattr(ev, "end_time", None)
            if st is not None and en is not None and en > st:
                sched_hours_by_event[ev_id] = (en - st).total_seconds() / 3600.0
    hours_by_event = _clock_hours_by_event(event_ids, sched_hours_by_event)

    # Accepted store-name aliases ("HEB" shown as "H-E-B"); usually empty.
    from events.retailer_aliases import accepted_alias_map

    aliases = accepted_alias_map(tenant_id)

    # Several recaps can sit on one event (two ambassadors): split the
    # event's clocked hours evenly so they are not counted once per recap.
    per_event: dict[int, int] = {}
    for r in all_recap_objs:
        if r.event_id:
            per_event[r.event_id] = per_event.get(r.event_id, 0) + 1

    def _event_when_hours(r) -> tuple[int | None, int | None, float]:
        event = r.event
        when = None
        hours = 0.0
        if event is not None:
            when = getattr(event, "start_time", None) or getattr(event, "date", None)
            zone = resolve_zoneinfo(getattr(event, "timezone", None))
            if zone is None:
                state_code = getattr(getattr(event, "state", None), "code", None)
                iana = iana_for_us_state(state_code)
                zone = _try_zone(iana) if iana else None
            if when is not None and zone is not None:
                try:
                    when = when.astimezone(zone)
                except (ValueError, OverflowError):
                    pass
            share = per_event.get(event.id, 1) or 1
            hours = hours_by_event.get(event.id, 0.0) / share
        return (
            when.weekday() if when is not None else None,
            when.hour if when is not None else None,
            hours,
        )

    def _store_fields(r) -> dict:
        name, is_store = _efficiency_place(r, aliases)
        event = r.event
        return {
            "store": name,
            "is_store": is_store,
            "event": r.event_id,
            "address": getattr(event, "address", None) or "",
            "state": getattr(getattr(event, "state", None), "code", None),
        }

    in_rate = {
        (row["kind"], row["id"]): {"conv_sold": row["units"], "conv_base": row["base"]}
        for row in conversion_window_totals(
            tenant_id,
            start,
            end,
            detail=True,
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )["recaps"]
        if row["counted"]
    }

    rows: list[dict] = []
    banners_seen: set[str] = set()
    for r in recaps:
        fields = pairs.get(r.id, [])
        sampled = (
            _consumers_sampled_from_fields(fields)
            or _samples_given_from_fields(fields)
            or 0
        )
        sold = _sold_units_from_fields(fields) or 0
        wd, hr, hours = _event_when_hours(r)
        place = _store_fields(r)
        banner = clean_store_display_name(place["store"], aliases, strip_store_number=True)
        if banner:
            banners_seen.add(banner)
        rows.append(
            {
                "sampled": int(sampled),
                "sold": int(sold),
                "hours": hours,
                "weekday": wd,
                "hour": hr,
                **place,
                **in_rate.get(("custom", r.id), {}),
            }
        )
    for r in legacy_recaps:
        sampled = legacy_sampled_by_id.get(r.id, 0) or max(
            0, int(getattr(r, "total_engagements", 0) or 0)
        )
        sold = max(0, int(getattr(r, "products_sold", 0) or 0))
        wd, hr, hours = _event_when_hours(r)
        place = _store_fields(r)
        banner = clean_store_display_name(place["store"], aliases, strip_store_number=True)
        if banner:
            banners_seen.add(banner)
        rows.append(
            {
                "sampled": int(sampled),
                "sold": int(sold),
                "hours": hours,
                "weekday": wd,
                "hour": hr,
                **place,
                **in_rate.get(("legacy", r.id), {}),
            }
        )
    rows = [
        r if r["is_store"] else {**r, "door": ""} for r in locate_rows(tenant_id, rows)
    ]
    summary = _with_headline(tenant_id, start, end, summarize_efficiency(rows))
    summary["retailers"] = sorted(banners_seen, key=str.casefold)[:40]
    return summary
