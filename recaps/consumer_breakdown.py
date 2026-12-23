"""Consumers sampled, split by week, by store and by state.

One pass over a tenant's approved recaps feeds all three splits, so each of
them adds up to the same ``total``: the weekly trend, the store ranking and
the state ranking can sit under one headline without disagreeing with it.

Same basis as :func:`recaps.tenant_overview.tenant_kpi_totals`'s
``consumers_reached`` (which the dashboards print as "consumers sampled"):

* approved recaps only, legacy ``Recap`` (``ConsumerEngagements``) and
  custom ``CustomRecap`` (the shared "consumers sampled" field matcher);
* windowed on the EVENT date (event date, then start time, then the
  request's date), never on when the recap row was created;
* recaps of soft-deleted requests, events kept off the dashboard and agency
  filings kept out of aggregates are left out
  (:func:`recaps.tenant_overview._filter_event_window`). A pending walk-up
  has no approved recap, so it is left out too.

"By store" groups by store NAME, after accepted store-name aliases
(:mod:`events.retailer_aliases`) are applied: "HEB" and "H-E-B" are one row
once staff have accepted that they are the same. A name that carries a store
number ("HEB #725") stays its own row, so it is a physical store; a
banner-only name is one row for the banner, as before. Proposed and dismissed
aliases change nothing here.

A recap's own retailer (``CustomRecap.retailer``) and state win over / fill in for its event's, the same order the recap info
panel uses; the recap location normalizer (:mod:`recaps.recap_location`)
fills them from free text. Its ``store_number`` goes on whichever of these
names is used.

When no retailer resolves at all, a walk-in event's title still names the
place: "M/D/YYYY - <address> (<place>) · <program>". That place is used
(:func:`place_from_walkin_title`): an event activation (festival, venue) is
counted under a row of ``kind="venue"`` so it reads as a venue, not a store;
any other program (a retail store typed at check-in, e.g. "Sunoco") is
counted as a named store. Venue rows rank with named rows by consumers.

A recap whose event has no store or no state is not dropped: it is counted
under a row of ``kind="missing"`` so the split still adds up and the gap in
the data stays visible. Recaps whose event has no date at all cannot be
placed in a week and are left out of every figure here.

Two event counts, never swapped:

* ``events`` / ``recaps`` are the ones that recorded a sampled number. They
  are the base to divide by ("per demo") and nothing else.
* ``approved_events`` / ``approved_recaps`` are every approved recap, sampled
  number or not: what a page prints as "Events". The total is the same count
  as :func:`recaps.tenant_overview._tenant_event_recap_counts_window` for the
  same window and filters.

READ-ONLY. No ambassador names leave this module.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from datetime import date, timedelta
from difflib import SequenceMatcher
from types import SimpleNamespace

from recaps.models import CustomFieldValue, CustomRecap, Recap
from recaps.tenant_overview import (
    _apply_recap_territory_and_distributor,
    _approved_only,
    _event_date_expr,
    _filter_event_window,
    _inclusive_dates_to_window,
    kpi_field_map_for_templates,
)
from recaps.types import _consumers_sampled_from_fields

# Named stores returned before the tail is folded into one "other" row.
TOP_STORES = 30

KIND_NAMED = "named"
KIND_MISSING = "missing"
KIND_OTHER = "other"
# A festival / event-activation venue named only by the walk-in title.
KIND_VENUE = "venue"
# Rows that name a real place (a store, a state, or an event venue).
LABELED_KINDS = (KIND_NAMED, KIND_VENUE)

_WALKIN_DATE = re.compile(r"^\d{1,2}/\d{1,2}/\d{4}\s*-\s*")
_PROGRAM_SEP = " · "
_NOT_A_PLACE = re.compile(r"^(product seeding|walk-in event)\b", re.I)


def place_from_walkin_title(
    name: str | None, address: str | None, event_type_name: str | None = None
) -> tuple[str, str]:
    """``(label, kind)`` for the place a walk-in event's title names, else
    ``("", "")``.

    Walk-in titles read "M/D/YYYY - <address> (<place>) · <program>"; the
    place is the trailing parenthetical once the " · <program>" suffix is
    off. A title with no parenthetical names the place directly
    ("8/16/2026 - Wisconsin State Fair · Event Activation") unless what is
    left is just the street address. ``kind`` is ``venue`` when the event
    type (or the program suffix) is an event activation / guerilla shift,
    otherwise ``named`` (a store typed at check-in).
    """
    from ambassadors.checkin_web import (
        _looks_like_address,
        _trailing_parenthetical,
        is_event_activation_type,
        normalize_place,
    )

    title = (name or "").strip()
    if not _WALKIN_DATE.match(title):
        return "", ""
    programs: list[str] = []
    while _PROGRAM_SEP in title:
        cut = title.rfind(_PROGRAM_SEP)
        tail = title[cut + len(_PROGRAM_SEP) :]
        if tail.count("(") != tail.count(")"):
            break  # the separator sits inside the place's parenthetical
        programs.append(tail.strip())
        title = title[:cut].rstrip()
    addr_key = normalize_place(address or "")
    inner = _trailing_parenthetical(title)
    if inner:
        label = inner.split(_PROGRAM_SEP)[0].strip()
    else:
        label = _WALKIN_DATE.sub("", title).strip()
        if _looks_like_address(label):
            return "", ""
    key = normalize_place(label)
    if (
        not key
        or _NOT_A_PLACE.match(label)
        or (addr_key and (key == addr_key or (label[:1].isdigit() and key in addr_key)))
    ):
        return "", ""
    venue = is_event_activation_type(SimpleNamespace(name=event_type_name)) or any(
        is_event_activation_type(SimpleNamespace(name=p)) for p in programs
    )
    return label, KIND_VENUE if venue else KIND_NAMED


def week_start(day: date) -> date:
    """The Monday of ``day``'s week."""
    return day - timedelta(days=day.weekday())


def months_between(first: date, last: date) -> list[date]:
    """The first day of every calendar month from ``first``'s to ``last``'s."""
    months, month = [], first.replace(day=1)
    while month <= last:
        months.append(month)
        month = (month + timedelta(days=32)).replace(day=1)
    return months


# Distinct event ids while rows are grouped, a count once they leave here.
_EVENT_SETS = ("events", "approved_events")


def _new_tally() -> dict:
    return {
        "consumers": 0,
        "recaps": 0,
        "events": set(),
        "approved_recaps": 0,
        "approved_events": set(),
    }


def _tally(bucket: dict, row: dict) -> None:
    """Add one recap to a :func:`_new_tally` bucket."""
    event = row.get("event")
    bucket["approved_recaps"] += 1
    if event is not None:
        bucket["approved_events"].add(event)
    if not row.get("sampled", True):
        return
    bucket["consumers"] += int(row["consumers"] or 0)
    bucket["recaps"] += 1
    if event is not None:
        bucket["events"].add(event)


def _with_event_counts(row: dict) -> dict:
    return {k: len(v) if k in _EVENT_SETS else v for k, v in row.items()}


def _ranked(groups: dict[str, dict], limit: int | None) -> tuple[list[dict], int]:
    """Named rows largest first, then "other", then "missing" last.

    ``groups`` maps a case-folded key to ``{label, consumers, recaps}`` (and
    ``kind`` for a venue); the ``""`` key is the recaps with nothing
    recorded. Venue rows rank with named rows by consumers. Returns the rows
    and the number of distinct labeled groups. A group may also carry
    ``approved_recaps`` and the event-id sets ``events`` and
    ``approved_events``; rows give the sets as distinct counts.
    """
    named = sorted(
        (g for key, g in groups.items() if key and g["consumers"] > 0),
        key=lambda g: (-g["consumers"], g["label"].casefold()),
    )
    head = named if limit is None else named[:limit]
    tail = [] if limit is None else named[limit:]
    rows = [{**g, "kind": g.get("kind") or KIND_NAMED} for g in head]
    if tail:
        other: dict = {"label": "", "kind": KIND_OTHER}
        for field in ("consumers", "recaps", "approved_recaps", *_EVENT_SETS):
            values = [g[field] for g in tail if field in g]
            if values:
                other[field] = (
                    set().union(*values) if field in _EVENT_SETS else sum(values)
                )
        rows.append(other)
    missing = groups.get("")
    if missing and missing["consumers"] > 0:
        rows.append({**missing, "label": "", "kind": KIND_MISSING})
    return [_with_event_counts(row) for row in rows], len(named)


def _same_store_name(a: str, b: str) -> bool:
    """Two spellings of one store ("Total Wine" / "Total Vine"), as opposed to
    two shops that share a mall's street address."""
    a, b = a.casefold(), b.casefold()
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.7


def locate_rows(tenant_id: int, rows: list[dict]) -> list[dict]:
    """``rows`` with the physical store each recap happened at.

    Adds ``door`` (an identity key, "" when the recap names no store) and
    ``where`` ("Omaha, NE" when the address gives a city). Store identity is
    the Account Map's (:mod:`recaps.store_places`), so "doors hit", the store
    ranking and the map agree. An event the map cannot place falls back to
    its store name + city + state, so two branches of a chain in different
    cities still count as two doors.
    """
    from events.market import parse_address_geo, place_key, tidy_city
    from recaps.store_places import tenant_places

    event_ids = {int(r["event"]) for r in rows if r.get("event")}
    placed = tenant_places(tenant_id).for_event_ids(event_ids) if event_ids else {}
    names_at: dict[str, list[str]] = {}
    out: list[dict] = []
    for r in rows:
        geo = parse_address_geo(r.get("address") or "")
        city = tidy_city(geo.city)
        state = (r.get("state") or geo.state_code or "").strip().upper()
        where = f"{city}, {state}" if city and state else city
        name = (r.get("store") or "").strip()
        key = placed.get(int(r["event"])) if r.get("event") else None
        if key and name:
            seen = names_at.setdefault(key, [])
            known = next((n for n in seen if _same_store_name(n, name)), None)
            if known is None:
                seen.append(name)
                known = name
            door = f"place:{key}|{known.casefold()}"
        elif name:
            door = f"name:{name.casefold()}|{place_key(city, state)}"
        else:
            door = ""
        out.append({**r, "door": door, "where": where, "place_key": key or ""})
    return out


def store_name(names: Counter) -> str:
    """The spelling a store is shown under, of every way its recaps wrote it:
    the most used name, though never one typed all in lower case when there is
    another. "HEB 614" and "H-E-B #614" are one name; the one with a marked
    number is printed. The order of the recaps never decides."""
    from events.retailer_aliases import best_spelling, chain_key

    used: Counter = Counter()
    for name, count in names.items():
        used[chain_key(name)] += count
    most = min(names, key=lambda n: (n == n.lower(), -used[chain_key(n)], n))
    same = {n: c for n, c in names.items() if chain_key(n) == chain_key(most)}
    numbered = {n: c for n, c in same.items() if "#" in n}
    return best_spelling(Counter(numbered or same), set())


def spellings(names: Iterable[str | None]) -> dict[str, str]:
    """The one spelling to print for each name, keyed by the name in lower
    case, from every time a recap wrote it."""
    seen: dict[str, Counter] = {}
    for raw in names:
        name = (raw or "").strip()
        if name:
            seen.setdefault(name.casefold(), Counter())[name] += 1
    return {key: store_name(counted) for key, counted in seen.items()}


def label_stores(stores: list[dict]) -> list[str]:
    """One label for each physical store, never two alike: its name and town
    ("Joe's Liquor — Austin, TX"), with its street when two in one town share
    a name, then its whole address, and last a number.

    Each store has ``name``, ``where`` and ``address`` ("" when unknown)."""

    def _place(name: str, *parts: str) -> str:
        place = ", ".join(filter(None, parts))
        return f"{name} — {place}" if place else name

    def _street(address: str) -> str:
        parts = [p.strip() for p in address.split(",")]
        return next((p for p in parts if any(c.isdigit() for c in p)), parts[0])

    labels = [_place(s["name"], s["where"]) for s in stores]
    for fuller in (
        lambda s: _place(s["name"], _street(s["address"]), s["where"]),
        lambda s: _place(s["name"], s["address"]),
    ):
        shared = Counter(label.casefold() for label in labels)
        labels = [
            fuller(s) if s["address"] and shared[label.casefold()] > 1 else label
            for s, label in zip(stores, labels)
        ]
    used: set[str] = set()
    out: list[str] = []
    for label in labels:
        told_apart, n = label, 1
        while told_apart.casefold() in used:
            n += 1
            told_apart = f"{label} ({n})"
        used.add(told_apart.casefold())
        out.append(told_apart)
    return out


def name_stores(rows: Iterable[dict]) -> dict[str, str]:
    """``{door: label}`` for the stores in ``rows`` (:func:`locate_rows`), a
    row without a door being its own under its name in lower case.

    Every store ranking names its stores here and from all its recaps, sampled
    or not, so one store reads the same in each."""
    named = [r for r in rows if (r.get("store") or "").strip()]
    spelled = spellings(r["store"] for r in named)
    doors: dict[str, dict[str, Counter]] = {}
    for r in named:
        name = r["store"].strip()
        door = r.get("door")
        entry = doors.setdefault(
            door or name.casefold(),
            {"name": Counter(), "where": Counter(), "address": Counter()},
        )
        entry["name"][name] += 1
        for field in ("where", "address") if door else ():
            if r.get(field):
                entry[field][r[field]] += 1

    def most_used(values: Counter) -> str:
        return min(values, key=lambda v: (-values[v], v)) if values else ""

    keys = sorted(doors)
    return dict(
        zip(
            keys,
            label_stores(
                [
                    {
                        "name": spelled[store_name(doors[key]["name"]).casefold()],
                        "where": most_used(doors[key]["where"]),
                        "address": most_used(doors[key]["address"]),
                    }
                    for key in keys
                ]
            ),
        )
    )


def summarize_consumers(
    rows: list[dict],
    start: date | None = None,
    end: date | None = None,
    top_stores: int = TOP_STORES,
) -> dict:
    """Pure roll-up. Each row is one recap: ``consumers`` (int), ``day``
    (date of the event), ``store`` and ``state`` (may be blank), ``event``
    (its id, optional), ``store_kind`` (``"venue"`` when ``store`` is an
    event venue rather than a store; optional), ``chain`` (the chain the
    store belongs to; optional) and ``sampled`` (False for an approved recap
    that recorded no sampled number; it adds to the ``approved_*`` counts
    only). ``by_retailer`` groups by chain, so its row is the sum of that
    chain's ``by_store`` rows.

    Weeks run Monday to Sunday and are contiguous, zero-filled, from the
    first week to the last: the window's own weeks when ``start`` / ``end``
    are given, widened to any recap that falls outside them. Months are
    calendar months by the same rule, counted from the recaps themselves: a
    week that crosses a month is never added to one of them.

    A store, chain or state where nobody was sampled gets no row, so the
    rows' ``approved_events`` can add up to less than the total.
    """
    totals = _new_tally()
    weeks: dict[date, dict] = {}
    months: dict[date, dict] = {}
    stores: dict[str, dict] = {}
    retailers: dict[str, dict] = {}
    states: dict[str, dict] = {}
    door_rows: list[dict] = []
    spelled = spellings(name for r in rows for name in (r.get("store"), r.get("chain")))

    def add(
        groups: dict[str, dict], raw: str | None, row: dict, kind: str | None = None
    ) -> None:
        label = (raw or "").strip()
        label = spelled.get(label.casefold(), label)
        venue = bool(label) and kind == KIND_VENUE
        # A venue never merges into a store row of the same name.
        key = f"venue:{label.casefold()}" if venue else label.casefold()
        bucket = groups.setdefault(
            key,
            {"label": label, **_new_tally(), **({"kind": KIND_VENUE} if venue else {})},
        )
        _tally(bucket, row)

    for r in rows:
        _tally(totals, r)
        _tally(weeks.setdefault(week_start(r["day"]), _new_tally()), r)
        _tally(months.setdefault(r["day"].replace(day=1), _new_tally()), r)
        chain = r.get("chain")
        add(retailers, chain or r.get("store"), r, None if chain else r.get("store_kind"))
        door = r.get("door")
        name = (r.get("store") or "").strip()
        if door and name and r.get("store_kind") != KIND_VENUE:
            # One physical store, whatever each recap called it.
            bucket = stores.setdefault(
                door,
                {"label": name, **_new_tally(), "store_key": r.get("place_key") or ""},
            )
            _tally(bucket, r)
            door_rows.append(r)
        else:
            add(stores, r.get("store"), r, r.get("store_kind"))
        add(states, (r.get("state") or "").upper(), r)

    by_week: list[dict] = []
    by_month: list[dict] = []
    if rows:
        days = [r["day"] for r in rows] + [d for d in (start, end) if d is not None]
        first, last = min(days), max(days)
        cursor = week_start(first)
        while cursor <= last:
            week = weeks.get(cursor) or _new_tally()
            by_week.append({"week_start": cursor.isoformat(), **_with_event_counts(week)})
            cursor += timedelta(days=7)
        for month in months_between(first, last):
            tally = months.get(month) or _new_tally()
            by_month.append({"month_start": month.isoformat(), **_with_event_counts(tally)})

    for door, label in name_stores(door_rows).items():
        stores[door]["label"] = label

    by_store, store_count = _ranked(stores, top_stores)
    by_retailer, retailer_count = _ranked(retailers, top_stores)
    by_state, state_count = _ranked(states, None)
    counted = _with_event_counts(totals)
    return {
        "total": counted["consumers"],
        "recaps": counted["recaps"],
        # Distinct events behind those recaps: the base for "per event".
        "events": counted["events"],
        # Every approved recap, and its events: what a page calls "Events".
        "approved_recaps": counted["approved_recaps"],
        "approved_events": counted["approved_events"],
        "by_week": by_week,
        "by_month": by_month,
        "by_store": by_store,
        # The same recaps grouped by chain (or account with one store).
        "by_retailer": by_retailer,
        "retailer_count": retailer_count,
        "by_state": by_state,
        "store_count": store_count,
        "state_count": state_count,
    }


def _store(
    *names: str | None,
    aliases: dict[str, str] | None = None,
    store_number: str | None = "",
) -> str:
    """The first valid store name recorded, cleaned and shown under its accepted
    alias, with the recap's store number when one is known."""
    from recaps.catalog_hygiene import clean_store_display_name

    for name in names:
        cleaned = clean_store_display_name(name, aliases)
        if cleaned and store_number:
            return clean_store_display_name(_numbered(name, store_number), aliases)
        if cleaned:
            return cleaned
    return ""


def _numbered(name: str | None, store_number: str | None) -> str:
    """ "H-E-B" + "614" -> "H-E-B #614": a recap's store with its store
    number, so a numbered store stays its own row in the store split. A
    name that already carries a number is left alone."""
    from events.retailer_aliases import split_store_number

    cleaned = (name or "").strip()
    number = (store_number or "").strip()
    if not cleaned or not number or split_store_number(cleaned)[1]:
        return cleaned
    return f"{cleaned} #{number}"


def _where(
    aliases: dict[str, str] | None,
    event_name: str | None,
    address: str | None,
    event_type: str | None,
    *names: str | None,
    store_number: str | None = "",
) -> dict:
    """``store`` (and ``store_kind`` for a venue) for one recap: the first
    retailer name recorded, else the place its walk-in title names, with the
    recap's store number. A venue takes none."""
    store = _store(*names, aliases=aliases, store_number=store_number)
    if store:
        return {"store": store}
    label, kind = place_from_walkin_title(event_name, address, event_type)
    if not label:
        return {"store": ""}
    if kind == KIND_VENUE:
        return {"store": label, "store_kind": KIND_VENUE}
    return {"store": _store(label, aliases=aliases, store_number=store_number)}


def _chain(where: dict, aliases: dict[str, str] | None, address: str | None) -> str:
    """The chain row a recap's store is counted in, whatever its number or
    location ("H-E-B #614" -> "H-E-B"). A venue has none, unless it is a store
    of a chain Spark knows."""
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.chain_names import known_chain

    store = where.get("store") or ""
    if where.get("store_kind") == KIND_VENUE and not known_chain(store, address):
        return ""
    return clean_store_display_name(store, aliases, strip_store_number=True, address=address)


def consumer_rows(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    include_archived: bool = True,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    channel: str | None = None,
    include_unsampled: bool = False,
) -> list[dict]:
    """One row per approved recap that recorded consumers sampled.

    Each row: ``kind`` ("custom" / "legacy"), ``id``, ``day``, ``store``,
    ``state``, ``consumers``, ``recap_type`` ("retail" / "onprem" / "event" /
    "guerilla" / "seeding"), and ``store_kind="venue"`` when ``store`` is an
    event venue. ``include_archived=False`` also leaves out archived recaps
    (the dashboard totals count them today; the sentences written from these
    rows must not). ``channel`` optionally narrows to one channel lens
    (``all`` / ``store`` / ``retail`` / ``onprem`` / ``field``).

    A blank is not a zero: a recap whose count was left empty has no row, one
    that recorded 0 does. ``include_unsampled=True`` also returns the
    approved recaps with no recorded count, last, as ``consumers`` 0 and
    ``sampled`` False (every other row has ``sampled`` True).
    """
    from events.retailer_aliases import accepted_alias_map
    from events.routing import extract_state_code
    from recaps.recap_types import (
        FIELD_RECAP_TYPES,
        classify_recap_type_from_names,
        normalize_channel_filter,
    )

    _norm_channel, allowed_types = normalize_channel_filter(channel)

    live = {} if include_archived else {"archived_at__isnull": True}
    scope: dict = {"states": states, "chains": chains, "distributor_ids": distributor_ids}
    window = _inclusive_dates_to_window(start, end)
    # Accepted store-name aliases, and which spellings are one name.
    aliases = accepted_alias_map(tenant_id)
    rows: list[dict] = []
    unsampled: list[dict] = []

    # Custom recaps: where and when each one happened…
    placed: dict[int, dict] = {}
    template_ids: set[int] = set()
    custom = (
        _apply_recap_territory_and_distributor(
            _approved_only(
                _filter_event_window(
                    CustomRecap.objects.filter(tenant_id=tenant_id, **live),
                    "event__",
                    window,
                ),
                "",
            ),
            is_custom=True,
            **scope,
        )
        .annotate(_day=_event_date_expr("event__"))
        .filter(_day__isnull=False)
        .values_list(
            "id",
            "event_id",
            "custom_recap_template_id",
            "_day",
            "retailer__name",
            "store_number",
            "event__retailer__name",
            "event__request__retailer__name",
            "event__request__retailer_name",
            "event__state__code",
            "state__code",
            "event__address",
            "event__name",
            "event__event_type__name",
            "custom_recap_template__name",
            "custom_recap_template__event_type__name",
            "event__custom_recap_template__name",
            "event__request__request_type__name",
        )
    )
    for (
        recap_id,
        event_id,
        template_id,
        day,
        recap_retailer,
        store_number,
        retailer,
        req_retailer,
        req_name,
        state,
        recap_state,
        address,
        event_name,
        event_type,
        tpl_name,
        tpl_event_type,
        ev_tpl_name,
        req_type_name,
    ) in custom.iterator():
        rtype = classify_recap_type_from_names(
            tpl_name, tpl_event_type, event_type, ev_tpl_name, req_type_name
        )
        if allowed_types is not None and rtype not in allowed_types:
            continue
        if template_id:
            template_ids.add(int(template_id))
        where_info = _where(
            aliases,
            event_name,
            address,
            event_type,
            recap_retailer,
            retailer,
            req_retailer,
            req_name,
            store_number=store_number,
        )
        if (
            rtype in FIELD_RECAP_TYPES
            and not (recap_retailer or retailer or req_retailer)
            and where_info.get("store")
        ):
            where_info = {**where_info, "store_kind": KIND_VENUE}
        placed[recap_id] = {
            "event": event_id,
            "kind": "custom",
            "id": recap_id,
            "day": day.date(),
            "recap_type": rtype,
            # The recap's own retailer first (the eventRetailer resolver's
            # order), then the event's, then the place a walk-in title names,
            # with the recap's store number when one is known.
            **where_info,
            "chain": _chain(where_info, aliases, address),
            # The event's state, then the recap's own, then the address.
            "state": state or recap_state or extract_state_code(address) or "",
            "address": address or "",
        }

    # …and how many consumers it sampled, via a single zero-JOIN B-tree index
    # scan over pre-classified KPI field IDs for the tenant's templates.
    if placed:
        sampled_ids: set[int] = set()
        kpi_tagged_by_fid = kpi_field_map_for_templates(tenant_id, template_ids)
        if kpi_tagged_by_fid:
            pairs: dict[int, list[tuple[str | None, str | None]]] = {}
            values = (
                CustomFieldValue.objects.filter(
                    custom_recap_id__in=list(placed),
                    custom_field_id__in=list(kpi_tagged_by_fid),
                )
                .values_list("custom_recap_id", "custom_field_id", "value")
                .order_by("custom_recap_id", "id")
            )
            for recap_id, field_id, value in values.iterator():
                pairs.setdefault(recap_id, []).append(
                    (kpi_tagged_by_fid[int(field_id)], value)
                )
            for recap_id, fields in pairs.items():
                where = placed.get(recap_id)
                if where is None:
                    continue
                consumers = _consumers_sampled_from_fields(fields)
                if consumers is None:
                    continue
                sampled_ids.add(recap_id)
                rows.append({**where, "consumers": int(consumers), "sampled": True})
        if include_unsampled:
            unsampled.extend(
                {**where, "consumers": 0, "sampled": False}
                for recap_id, where in placed.items()
                if recap_id not in sampled_ids
            )

    # Legacy recaps: one row per recap, summing its engagement rows. A recap
    # with no engagement row, or only blank totals, is unsampled.
    legacy: dict[int, dict] = {}
    legacy_qs = _apply_recap_territory_and_distributor(
        _approved_only(
            _filter_event_window(
                Recap.objects.filter(event__tenant_id=tenant_id, **live),
                "event__",
                window,
            ),
            "",
        ),
        is_custom=False,
        **scope,
    )
    if not include_unsampled:
        legacy_qs = legacy_qs.filter(consumer_engagements__total_consumer__isnull=False)
    engagements = (
        legacy_qs
        .annotate(_day=_event_date_expr("event__"))
        .filter(_day__isnull=False)
        .values_list(
            "id",
            "event_id",
            "consumer_engagements__total_consumer",
            "_day",
            "retailer__name",
            "event__retailer__name",
            "event__request__retailer__name",
            "event__request__retailer_name",
            "event__state__code",
            "state__code",
            "event__address",
            "event__name",
            "event__event_type__name",
            "event__custom_recap_template__name",
            "event__request__request_type__name",
        )
    )
    for (
        recap_id,
        event_id,
        consumers,
        day,
        recap_retailer,
        retailer,
        req_retailer,
        req_name,
        state,
        recap_state,
        address,
        event_name,
        event_type,
        ev_tpl_name,
        req_type_name,
    ) in engagements.iterator():
        rtype = classify_recap_type_from_names(
            event_type, ev_tpl_name, req_type_name
        )
        if allowed_types is not None and rtype not in allowed_types:
            continue
        where_info = _where(
            aliases,
            event_name,
            address,
            event_type,
            recap_retailer,
            retailer,
            req_retailer,
            req_name,
        )
        if (
            rtype in FIELD_RECAP_TYPES
            and not (recap_retailer or retailer or req_retailer)
            and where_info.get("store")
        ):
            where_info = {**where_info, "store_kind": KIND_VENUE}
        row = legacy.setdefault(
            recap_id,
            {
                "event": event_id,
                "kind": "legacy",
                "id": recap_id,
                "day": day.date(),
                "recap_type": rtype,
                # Same order as the custom path: the recap's own retailer
                # wins, its own state fills in for the event's.
                **where_info,
                "chain": _chain(where_info, aliases, address),
                "state": state or recap_state or extract_state_code(address) or "",
                "address": address or "",
                "consumers": 0,
                "sampled": False,
            },
        )
        if consumers is not None:
            row["consumers"] += int(consumers)
            row["sampled"] = True
    for row in legacy.values():
        (rows if row["sampled"] else unsampled).append(row)
    # Last, so a store keeps the identity its sampled recaps gave it.
    return rows + unsampled


def consumers_sampled_total(
    tenant_id: int, start: date | None, end: date | None
) -> int:
    """Consumers sampled for one tenant over ``[start, end]`` (inclusive dates)
    — the ``total`` the weekly / store / state charts add up to, from the very
    same rows. Any surface that prints a brand's consumers-sampled headline
    for a date range should read this, so it can't disagree with the chart
    printed under it.
    """
    return sum(int(r["consumers"]) for r in consumer_rows(tenant_id, start, end))


def tenant_consumer_breakdown(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    channel: str | None = None,
) -> dict:
    from recaps.recap_types import CHANNEL_ALL, normalize_channel_filter
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in (distributor_ids or [])})
    norm_channel, _allowed = normalize_channel_filter(channel)
    params: dict = {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    if norm_states:
        params["states"] = norm_states
    if norm_chains:
        params["chains"] = norm_chains
    if norm_dist:
        params["dist"] = norm_dist
    if norm_channel != CHANNEL_ALL:
        params["channel"] = norm_channel
    return cached_tenant_report(
        # v4: adds by_month.
        "tenant_consumer_breakdown_v4",
        tenant_id,
        params,
        lambda: summarize_consumers(
            locate_rows(
                tenant_id,
                consumer_rows(
                    tenant_id,
                    start,
                    end,
                    states=norm_states,
                    chains=norm_chains,
                    distributor_ids=norm_dist or None,
                    channel=norm_channel,
                    include_unsampled=True,
                ),
            ),
            start,
            end,
        ),
        domain="core_recaps",
    )
