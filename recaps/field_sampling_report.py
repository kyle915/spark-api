"""Field Sampling Report — a consolidated, client-facing rollup for tenants
running a guerrilla field-sampling program across metro markets (Feel
Free/Botanic Tonics being the first — and so far only — one). Kyle's ask,
verbatim: samples per hour, YTD + weekly SKU breakdown, locations hit,
what's coming up next week, and field call-outs.

Reuses the building blocks the rest of the tenant-overview family already
established rather than re-deriving any of them, so these numbers can
never quietly drift from the dashboard card or the P&L lens:
  * the metro-week grid + event-date window filter from
    :mod:`recaps.tenant_overview` (:func:`tenant_metro_breakdown`,
    :func:`_filter_event_window`)
  * the clock-in/scheduled-duration-fallback hours logic from
    :mod:`events.pnl` (:func:`event_pnl_rows`), UNCHANGED
  * the same free-text feedback field-name convention
    :mod:`recaps.tenant_sentiment` uses (duplicated here per this
    codebase's own precedent — recap_quality.py does the same rather than
    cross-importing a private module constant)
"""

from __future__ import annotations

import logging

import json
import re
from datetime import datetime, timedelta

from django.db.models import Sum
from django.utils import timezone

from events.models import Event
from recaps.models import CustomFieldValue, CustomRecap, CustomRecapProductSample
from recaps.shared_answers import shared_answer
from recaps.shared_names import SharedNames
from recaps.tenant_overview import _filter_event_window
from spark_mcp.privacy import Scrubber
from utils.ai_text import generate_summary
from utils.text_clip import clip_words

logger = logging.getLogger(__name__)

# Mirrors recaps.tenant_sentiment._CUSTOM_FEEDBACK_NAME_RE (also duplicated
# in recaps/recap_quality.py) — free-text fields worth surfacing as
# "things to note." A deliberately PLAIN STRING (not re.compile()'d) used
# ONLY as a Postgres `__iregex` filter, with `\y` instead of `\b` for the
# word boundary around "notes?": Postgres's regex engine does NOT treat
# `\b` as a word boundary the way Python's `re` does (confirmed live —
# `'Field Notes' ~* '\bnotes?\b'` is FALSE, silently excluding a field just
# named "Notes"/"Field Notes" from every __iregex query built on the
# original pattern; `\ynotes?\y` is Postgres's correct spelling). Can't be
# `re.compile()`d — Python's `re` rejects `\y` outright (`bad escape \y`).
# The upstream compiled constant can't just switch to `\y` either —
# recap_quality.py reuses the SAME pattern with Python's re.search(), where
# `\y` means nothing. tenant_sentiment.py now carries its own `\y` sibling
# (`_CUSTOM_FEEDBACK_NAME_IREGEX`) for its own `__iregex` use; kept duplicated
# here rather than imported, per this module's own precedent above.
_FEEDBACK_NAME_RE_IREGEX = (
    r"quote|story|stories|highlight|feedback|testimonial|comment|"
    r"reaction|sentiment|verbatim|\ynotes?\y|consumer.*sa(?:id|y)|"
    r"what.*sa(?:id|y)|said"
)

# Matches Feel Free's "Which products were sampled?" choice field (and any
# similarly-worded tenant field) — the categorical fallback used when a
# tenant hasn't turned on structured per-product quantities
# (CustomRecapTemplate.product_samples).
_PRODUCT_CHOICE_NAME_RE = re.compile(r"which.*product|product.*sampl", re.IGNORECASE)

MAX_CALLOUTS = 20
MAX_CALLOUT_CHARS = 1000
MAX_LOCATIONS = 100
MAX_UPCOMING = 20


def _parse_event_name(name: str | None) -> tuple[str | None, str | None]:
    """(market, corridor) from "<Market> — <Corridor> · <date>", e.g.
    "Miami — Wynwood · 9/24" -> ("Miami", "Wynwood").

    See :func:`recaps.tenant_overview._metro_from_event_name` for the
    market-only sibling the metro-week breakdown uses — duplicated (not
    imported) here since this additionally splits out the corridor for
    "locations hit" / call-out reporting, and this module already follows
    this file's regex-duplication convention above.
    """
    if not name:
        return None, None
    parts = name.split(" — ", 1)
    if len(parts) != 2:
        return None, None
    market = parts[0].strip() or None
    corridor = parts[1].split(" · ", 1)[0].strip() or None
    return market, corridor


def _ytd_window() -> tuple[datetime, datetime]:
    """[Jan 1 this year, now) — a FIXED year-to-date window, independent of
    whatever custom range the caller's date selector is set to.
    """
    now = timezone.now()
    start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, now


def _apply_event_territory_and_distributor(
    qs,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    if not states and not chains and not distributor_ids:
        return qs
    from events.distributor_scope import event_distributor_q
    from utils.graphql.territory import event_chains_q, event_states_q

    st_q = event_states_q(states, prefix="")
    if st_q is not None:
        qs = qs.filter(st_q)
    ch_q = event_chains_q(chains, prefix="")
    if ch_q is not None:
        qs = qs.filter(ch_q)
    if distributor_ids:
        qs = qs.filter(event_distributor_q(distributor_ids))
    return qs


def _windowed_recaps(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    approved_only: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    """The ONE recap set every count on this report is built from — the SKU
    rows and the headline samples figure both read it, so the headline can
    never disagree with the rows printed under it.

    Event-date window + the shared dashboard exclusions
    (:func:`recaps.tenant_overview._filter_event_window`), optionally one
    event type, optionally one metro label. Unlike the metro breakdown, an
    event whose name doesn't follow the "<Market> — <Corridor>" convention is
    KEPT when no market filter is set: it has no metro, but its samples still
    happened. Archived recaps are always excluded; ``approved_only=True``
    enforces ``approved=True`` (for client-facing views).
    """
    base = CustomRecap.objects.filter(
        tenant_id=tenant_id,
        archived_at__isnull=True,
    )
    if approved_only:
        base = base.filter(approved=True)
    if event_type_id is not None:
        base = base.filter(event__event_type_id=event_type_id)
    windowed = _filter_event_window(base, "event__", (start, end))
    if states or chains or distributor_ids:
        from recaps.tenant_overview import _apply_recap_territory_and_distributor

        windowed = _apply_recap_territory_and_distributor(
            windowed,
            is_custom=True,
            recap_prefix="",
            event_prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )

    if market is not None:
        recap_ids = [
            rid
            for rid, name in windowed.values_list("id", "event__name")
            if _parse_event_name(name)[0] == market
        ]
        windowed = CustomRecap.objects.filter(id__in=recap_ids)
    return windowed


def _free_text_samples(tenant_id: int, recaps) -> tuple[int, str]:
    """``(total, basis)`` from free-text recap fields, for templates with no
    structured per-SKU quantity rows. Per recap, a "samples given/
    distributed/handed out" count wins (it is the same unit as the SKU
    rows); otherwise the consumers-sampled count. ``basis`` is
    ``"samples_given"``, ``"consumers"`` or ``"none"`` (the most-used basis
    when recaps mix them).
    """
    from recaps import metric_mapping
    from recaps.tenant_overview import _kpi_gate
    from recaps.types import _consumers_sampled_from_fields, _samples_given_from_fields

    gate, confirmed = _kpi_gate(tenant_id)
    per_recap: dict[int, list[tuple[object, str]]] = {}
    for recap_id, field_id, cf_name, value in CustomFieldValue.objects.filter(
        gate, custom_recap__in=recaps
    ).values_list("custom_recap_id", "custom_field_id", "custom_field__name", "value"):
        per_recap.setdefault(recap_id, []).append(
            (metric_mapping.tag_name(cf_name, field_id, confirmed), value)
        )

    total = 0
    given_hits = 0
    consumer_hits = 0
    for pairs in per_recap.values():
        given = _samples_given_from_fields(pairs)
        if given is not None:
            total += int(given)
            given_hits += 1
            continue
        sampled = _consumers_sampled_from_fields(pairs)
        if sampled is not None:
            total += int(sampled)
            consumer_hits += 1
    if not given_hits and not consumer_hits:
        return 0, "none"
    return total, "samples_given" if given_hits >= consumer_hits else "consumers"


def samples_by_product(recaps):
    """Samples per product id of these recaps, most first."""
    return (
        CustomRecapProductSample.objects.filter(custom_recap__in=recaps)
        .values("product_id", "product__name")
        .annotate(total=Sum("quantity"))
        .order_by("-total", "product_id")
    )


def _lines_apart(names: SharedNames, recaps) -> list[dict]:
    """The samples of :func:`sku_breakdown` for a brand where two product lines
    share a name: that name is counted per line and shown with it."""
    totals: dict[str, int] = {}
    for row in samples_by_product(recaps):
        if row["product__name"]:
            label = row["product__name"]
            if names.shared_name(row["product_id"]):
                label = names.label(row["product_id"])
            totals[label] = totals.get(label, 0) + int(row["total"] or 0)
    ranked = sorted(totals.items(), key=lambda item: -item[1])
    return [{"product": label, "total": total} for label, total in ranked]


def sku_breakdown(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    approved_only: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Per-SKU sample totals for one tenant/window, with an honest fallback.

    Two possible ``mode``s, since not every tenant's template captures the
    same granularity:

    * ``"quantity"`` — real summed :class:`CustomRecapProductSample`
      quantities per product (the tenant's template has
      ``product_samples=True`` and BAs log per-SKU counts). ``items`` are
      ``{"product": name, "total": int}`` — a TRUE unit count.
    * ``"sessions"`` — fallback when no structured quantity rows exist in
      window: counts how many DISTINCT recap sessions selected each
      product via a "which products were sampled" choice field
      (:data:`_PRODUCT_CHOICE_NAME_RE`). Same item shape, but ``total`` is
      a SESSION count, not a unit count — deliberately kept in a
      different ``mode`` so a reader can never mistake one for the other.
    * ``"none"`` — neither mechanism has any data in window.

    ``market`` optionally restricts to one metro label (parsed the same
    way :func:`recaps.tenant_overview.tenant_metro_breakdown` does).
    """
    windowed = _windowed_recaps(
        tenant_id,
        start,
        end,
        event_type_id,
        market,
        approved_only=approved_only,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )

    shared = SharedNames.for_tenant(tenant_id)
    if shared:
        structured_items = _lines_apart(shared, windowed)
    else:
        structured = (
            CustomRecapProductSample.objects.filter(custom_recap__in=windowed)
            .values("product__name")
            .annotate(total=Sum("quantity"))
            .order_by("-total")
        )
        structured_items = [
            {"product": row["product__name"], "total": int(row["total"] or 0)}
            for row in structured
            if row["product__name"]
        ]
    if structured_items:
        return {"mode": "quantity", "items": structured_items}

    # Fallback: categorical "which products" choice field. Values are a
    # single option string ("select") or a JSON array of option strings
    # ("multiselect") — see recaps.models.CustomField.options docstring.
    sessions: dict[str, set[int]] = {}
    for recap_id, value in CustomFieldValue.objects.filter(
        custom_recap__in=windowed,
        custom_field__name__iregex=_PRODUCT_CHOICE_NAME_RE.pattern,
    ).values_list("custom_recap_id", "value"):
        names: list[str] = []
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                names = [str(n) for n in parsed if n]
            elif parsed:
                names = [str(parsed)]
        except (TypeError, ValueError):
            if value:
                names = [str(value)]
        for n in names:
            cleaned = n.strip()
            if cleaned:
                sessions.setdefault(cleaned, set()).add(recap_id)

    if sessions:
        items = [
            {"product": name, "total": len(ids)}
            for name, ids in sorted(sessions.items(), key=lambda kv: -len(kv[1]))
        ]
        return {"mode": "sessions", "items": items}

    return {"mode": "none", "items": []}


def samples_per_hour(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    approved_only: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Total samples ÷ total labor hours for one tenant/window.

    Samples are counted on the SAME basis as the SKU rows the page prints
    under this headline (:func:`sku_breakdown` over :func:`_windowed_recaps`):
    when the window has structured per-SKU quantities, the headline IS the
    sum of those rows (``basis="units"``). Only when there are none does it
    fall back to free-text recap counts (:func:`_free_text_samples`).

    This used to read the metro breakdown's ``consumers_reached`` — a
    different metric (people, from a free-text "consumers sampled" field) on
    a narrower recap set (only events named "<Market> — <Corridor>"). A
    template that logs per-SKU quantities and no consumers-sampled field
    showed ``0`` samples above 40+ SKU rows. Hours reuse
    :func:`events.pnl.event_pnl_rows` VERBATIM — the same clock-in/clock-
    out-with-scheduled-duration-fallback logic the P&L lens uses — scoped
    down to this window's qualifying event ids afterward (that function
    isn't event-type/metro aware, and it's shared/proven code we don't
    want to fork or modify for this one caller).

    Returns ``{"samples": int, "hours": float, "per_hour": float | None,
    "estimated": bool, "basis": str}`` — ``estimated`` is True when ANY
    contributing event had no real clock pair and fell back to its
    scheduled duration (rolled up from ``event_pnl_rows``' per-event flag).
    ``basis`` is ``"units"`` (sum of the SKU rows), ``"samples_given"``,
    ``"consumers"`` or ``"none"``, so the page can label what was counted.
    """
    from events.pnl import event_pnl_rows

    windowed = _windowed_recaps(
        tenant_id,
        start,
        end,
        event_type_id,
        market,
        approved_only=approved_only,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    sku = sku_breakdown(
        tenant_id,
        start,
        end,
        event_type_id,
        market,
        approved_only=approved_only,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    if sku["mode"] == "quantity":
        samples = sum(item["total"] for item in sku["items"])
        basis = "units"
    else:
        samples, basis = _free_text_samples(tenant_id, windowed)

    events_qs = Event.objects.filter(tenant_id=tenant_id)
    if event_type_id is not None:
        events_qs = events_qs.filter(event_type_id=event_type_id)
    events_qs = _filter_event_window(events_qs, "", (start, end))
    events_qs = _apply_event_territory_and_distributor(
        events_qs,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    if market is not None:
        qualifying_ids = {
            eid
            for eid, name in events_qs.values_list("id", "name")
            if _parse_event_name(name)[0] == market
        }
    else:
        qualifying_ids = set(events_qs.values_list("id", flat=True))

    hours = 0.0
    estimated = False
    for row in event_pnl_rows(tenant_id, start.date(), end.date()):
        if row["event_id"] not in qualifying_ids:
            continue
        hours += row["hours"]
        estimated = estimated or row["estimated"]

    per_hour = round(samples / hours, 2) if hours > 0 else None
    return {
        "samples": samples,
        "hours": round(hours, 2),
        "per_hour": per_hour,
        "estimated": estimated,
        "basis": basis,
    }


def locations_hit(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """Distinct stops actually run in [start, end) — one row per event
    whose name follows the "<Market> — <Corridor> · <date>" convention;
    events that don't are skipped (same posture as the metro breakdown —
    nothing to show rather than a guess). Sorted oldest-to-newest, capped
    at :data:`MAX_LOCATIONS`.
    """
    qs = Event.objects.filter(tenant_id=tenant_id)
    if event_type_id is not None:
        qs = qs.filter(event_type_id=event_type_id)
    qs = _filter_event_window(qs, "", (start, end))
    qs = _apply_event_territory_and_distributor(
        qs,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )

    rows = []
    for name, evtdate, address in qs.values_list("name", "_evtdate", "address"):
        m, corridor = _parse_event_name(name)
        if not m or not corridor:
            continue
        if market is not None and m != market:
            continue
        rows.append(
            {
                "market": m,
                "corridor": corridor,
                "date": evtdate.date().isoformat() if evtdate else None,
                "address": address or None,
            }
        )
    rows.sort(key=lambda r: r["date"] or "")
    return rows[:MAX_LOCATIONS]


def upcoming_shifts(
    tenant_id: int,
    event_type_id: int | None = None,
    market: str | None = None,
    days: int = 7,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """This tenant's next ``days`` days of scheduled shifts — ALWAYS
    relative to right now, independent of whatever historical window the
    report's date selector is showing. Mirrors
    :func:`recaps.weekly_digest.build_weekly_digest`'s "Coming up" section
    (duplicated rather than imported: that one is a private builder for
    the weekly-digest EMAIL, not exposed for reuse, and isn't
    metro/event-type aware).

    Returns ``{"total": int, "items": [...]}`` — ``items`` capped at
    :data:`MAX_UPCOMING`; ``total`` is the real count so the frontend can
    show "+N more" honestly instead of silently truncating.
    """
    now = timezone.now()
    horizon = now + timedelta(days=days)
    qs = Event.objects.filter(
        tenant_id=tenant_id, start_time__gte=now, start_time__lt=horizon
    )
    if event_type_id is not None:
        qs = qs.filter(event_type_id=event_type_id)
    qs = _apply_event_territory_and_distributor(
        qs,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    qs = qs.order_by("start_time")

    items = []
    for name, start_time, address in qs.values_list("name", "start_time", "address"):
        m, corridor = _parse_event_name(name)
        if market is not None and m != market:
            continue
        items.append(
            {
                "market": m,
                "corridor": corridor,
                "name": name,
                "start_time": start_time.isoformat() if start_time else None,
                "address": address or None,
            }
        )
    return {"total": len(items), "items": items[:MAX_UPCOMING]}


def field_callouts(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    approved_only: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """Free-text BA notes/feedback from recaps in [start, end), tagged with
    their event's date/market/corridor — the deterministic, no-AI "things
    to note" feed. See :func:`generate_ai_callout_summary` for the
    optional on-demand AI narrative built FROM this same data.

    Hard-capped at :data:`MAX_CALLOUTS`, most-recent-first, deduped on
    cleaned text (mirrors :func:`recaps.tenant_sentiment.
    gather_consumer_feedback`'s dedup posture).

    ``approved_only`` is every reader but Ignite staff, so those notes also
    lose ambassador names, emails and phone numbers, and internal notes.
    """
    base = CustomRecap.objects.filter(
        tenant_id=tenant_id,
        archived_at__isnull=True,
    )
    if approved_only:
        base = base.filter(approved=True)
    if event_type_id is not None:
        base = base.filter(event__event_type_id=event_type_id)
    windowed = _filter_event_window(base, "event__", (start, end))
    if states or chains or distributor_ids:
        from recaps.tenant_overview import _apply_recap_territory_and_distributor

        windowed = _apply_recap_territory_and_distributor(
            windowed,
            is_custom=True,
            recap_prefix="",
            event_prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )

    placement: dict[int, tuple[str | None, str | None, object]] = {}
    for recap_id, name, evtdate in windowed.values_list(
        "id", "event__name", "_evtdate"
    ):
        m, corridor = _parse_event_name(name)
        if market is not None and m != market:
            continue
        placement[recap_id] = (m, corridor, evtdate)

    if not placement:
        return []

    scrub = Scrubber(tenant_id).text if approved_only else None
    seen_text: set[str] = set()
    items: list[dict] = []
    rows = (
        CustomFieldValue.objects.filter(
            custom_recap_id__in=placement.keys(),
            custom_field__name__iregex=_FEEDBACK_NAME_RE_IREGEX,
        )
        .exclude(value="")
        .values_list("custom_recap_id", "custom_field__name", "value")
    )
    for recap_id, label, value in rows:
        if approved_only:
            value = shared_answer(label, value)
        text = re.sub(r"\s+", " ", (value or "")).strip()
        if scrub is not None:
            text = scrub(text)  # before the clip, which could halve a name
        if not text:
            continue
        key = text.lower()
        if key in seen_text:
            continue
        seen_text.add(key)
        m, corridor, evtdate = placement[recap_id]
        items.append(
            {
                "market": m,
                "corridor": corridor,
                "date": evtdate.date().isoformat() if evtdate else None,
                # Word-boundary clip, long enough to show the whole note; the
                # page folds anything long behind "Show more" (was text[:280],
                # which cut a BA's quote mid-word with no ellipsis).
                "text": clip_words(text, MAX_CALLOUT_CHARS),
            }
        )

    items.sort(key=lambda r: r["date"] or "", reverse=True)
    return items[:MAX_CALLOUTS]


def build_field_sampling_report(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    approved_only: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Everything the Field Sampling Report page needs, in one call:
    samples/hour, YTD + selected-window SKU breakdowns, locations hit,
    next-7-days upcoming shifts, and the deterministic call-outs feed.

    ``start``/``end`` scope the "this week" figures (SKU breakdown,
    samples/hour, locations, call-outs) — the caller's date-range
    selector. YTD is ALWAYS Jan 1 of the current year through now,
    regardless of that selection; ``upcoming`` is ALWAYS the real next 7
    days from now, regardless of both.
    """
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in (distributor_ids or [])})
    cache_params: dict = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "event_type_id": event_type_id,
        "market": market,
        "approved_only": bool(approved_only),
        "today": timezone.localdate().isoformat(),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    def _compute() -> dict:
        ytd_start, ytd_end = _ytd_window()
        scope_kw = {
            "states": norm_states or None,
            "chains": norm_chains or None,
            "distributor_ids": norm_dist or None,
        }
        return {
            "samples_per_hour": samples_per_hour(
                tenant_id,
                start,
                end,
                event_type_id,
                market,
                approved_only=approved_only,
                **scope_kw,
            ),
            "ytd_sku_breakdown": sku_breakdown(
                tenant_id,
                ytd_start,
                ytd_end,
                event_type_id,
                market,
                approved_only=approved_only,
                **scope_kw,
            ),
            "week_sku_breakdown": sku_breakdown(
                tenant_id,
                start,
                end,
                event_type_id,
                market,
                approved_only=approved_only,
                **scope_kw,
            ),
            "locations_hit": locations_hit(
                tenant_id, start, end, event_type_id, market, **scope_kw
            ),
            "upcoming": upcoming_shifts(
                tenant_id, event_type_id, market, **scope_kw
            ),
            "callouts": field_callouts(
                tenant_id,
                start,
                end,
                event_type_id,
                market,
                approved_only=approved_only,
                **scope_kw,
            ),
        }

    return cached_tenant_report(
        "tenant_field_sampling_report_v2",  # v2: names two product lines share
        int(tenant_id),
        cache_params,
        _compute,
        ttl=300,
        domain="core_recaps",
    )


def generate_ai_callout_summary(
    tenant_name: str,
    callouts: list[dict],
    context: dict,
) -> str | None:
    """On-demand AI narrative over the deterministic call-outs feed —
    NEVER called automatically; only from an explicit "Summarize with AI"
    action, so a client-facing report's numbers are never gated behind an
    AI call. Matches this codebase's own precedent
    (recaps/tenant_insights.py replaced free-form AI themes with fixed
    deterministic buckets for exactly this reliability reason).

    ``callouts`` is :func:`field_callouts`'s output; ``context`` is this
    same window's headline numbers (samples/hours/per_hour) so the model
    references real figures instead of inventing its own math. Returns
    None (never raises) if OpenAI is unavailable or the call fails — the
    caller always has the deterministic feed to show either way.
    """
    if not callouts:
        return None
    lines = [
        f"- {c['market'] or 'Unknown market'} · {c['corridor'] or ''} · "
        f"{c['date'] or ''}: {c['text']}"
        for c in callouts
    ]
    system = (
        f"You are summarizing one period of field sampling activity for "
        f"{tenant_name}, a guerrilla field-marketing program, for an "
        "internal report a client will read. This period: "
        f"{context.get('samples', 0)} samples across "
        f"{context.get('hours', 0)} labor hours "
        f"({context.get('per_hour')} samples/hour). "
        "The message holds raw field notes/feedback submitted by brand "
        "ambassadors. Write a SHORT plain-text summary (3-5 bullet "
        "points, no markdown headers) of what's actually worth the "
        "client knowing: notable wins, problems, weather/turnout issues, "
        "anything unusual. Do not invent facts not present in the notes. "
        "If the notes are mundane, say so briefly rather than padding."
    )
    try:
        text = generate_summary(
            system, "\n".join(lines), max_tokens=1200, service_tier="flex"
        )
    except Exception:
        # Unconfigured, timed out, or a bad response: the caller shows the
        # call-outs feed on its own.
        logger.warning("AI call-out summary failed", exc_info=True)
        return None
    return text or None
