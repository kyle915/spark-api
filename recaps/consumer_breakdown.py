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

A recap's own retailer (``CustomRecap.retailer``, with its ``store_number``)
and state win over / fill in for its event's, the same order the recap info
panel uses; the recap location normalizer (:mod:`recaps.recap_location`)
fills them from free text.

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

READ-ONLY. No ambassador names leave this module.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, timedelta
from difflib import SequenceMatcher
from types import SimpleNamespace

from recaps.models import ConsumerEngagements, CustomFieldValue, CustomRecap
from recaps.tenant_overview import (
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


def _ranked(groups: dict[str, dict], limit: int | None) -> tuple[list[dict], int]:
    """Named rows largest first, then "other", then "missing" last.

    ``groups`` maps a case-folded key to ``{label, consumers, recaps}`` (and
    ``kind`` for a venue); the ``""`` key is the recaps with nothing
    recorded. Venue rows rank with named rows by consumers. Returns the rows
    and the number of distinct labeled groups.
    """
    named = sorted(
        (g for key, g in groups.items() if key and g["consumers"] > 0),
        key=lambda g: (-g["consumers"], g["label"].casefold()),
    )
    head = named if limit is None else named[:limit]
    tail = [] if limit is None else named[limit:]
    rows = [{**g, "kind": g.get("kind") or KIND_NAMED} for g in head]
    if tail:
        rows.append(
            {
                "label": "",
                "kind": KIND_OTHER,
                "consumers": sum(g["consumers"] for g in tail),
                "recaps": sum(g["recaps"] for g in tail),
            }
        )
    missing = groups.get("")
    if missing and missing["consumers"] > 0:
        rows.append({**missing, "label": "", "kind": KIND_MISSING})
    return rows, len(named)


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
    from events.market import parse_address_geo
    from recaps.store_places import tenant_places

    event_ids = {int(r["event"]) for r in rows if r.get("event")}
    placed = tenant_places(tenant_id).for_event_ids(event_ids) if event_ids else {}
    names_at: dict[str, list[str]] = {}
    out: list[dict] = []
    for r in rows:
        geo = parse_address_geo(r.get("address") or "")
        city = (geo.city or "").strip()
        if city.isupper() or city.islower():
            city = city.title()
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
            door = f"name:{name.casefold()}|{city.casefold()}|{state}"
        else:
            door = ""
        out.append({**r, "door": door, "where": where, "place_key": key or ""})
    return out


def summarize_consumers(
    rows: list[dict],
    start: date | None = None,
    end: date | None = None,
    top_stores: int = TOP_STORES,
) -> dict:
    """Pure roll-up. Each row is one recap: ``consumers`` (int), ``day``
    (date of the event), ``store`` and ``state`` (may be blank), ``event``
    (its id, optional) and ``store_kind`` (``"venue"`` when ``store`` is an
    event venue rather than a store; optional).

    Weeks run Monday to Sunday and are contiguous, zero-filled, from the
    first week to the last: the window's own weeks when ``start`` / ``end``
    are given, widened to any recap that falls outside them.
    """
    total = 0
    weeks: dict[date, dict] = {}
    stores: dict[str, dict] = {}
    retailers: dict[str, dict] = {}
    states: dict[str, dict] = {}
    door_names: dict[str, Counter] = {}
    door_where: dict[str, str] = {}

    def add(
        groups: dict[str, dict], raw: str | None, consumers: int, kind: str | None = None
    ) -> None:
        label = (raw or "").strip()
        venue = bool(label) and kind == KIND_VENUE
        # A venue never merges into a store row of the same name.
        key = f"venue:{label.casefold()}" if venue else label.casefold()
        bucket = groups.setdefault(
            key,
            {"label": label, "consumers": 0, "recaps": 0, **({"kind": KIND_VENUE} if venue else {})},
        )
        bucket["consumers"] += consumers
        bucket["recaps"] += 1

    for r in rows:
        consumers = int(r["consumers"] or 0)
        total += consumers
        monday = week_start(r["day"])
        week = weeks.setdefault(monday, {"consumers": 0, "recaps": 0})
        week["consumers"] += consumers
        week["recaps"] += 1
        add(retailers, r.get("store"), consumers, r.get("store_kind"))
        door = r.get("door")
        name = (r.get("store") or "").strip()
        if door and name and r.get("store_kind") != KIND_VENUE:
            # One physical store, whatever each recap called it.
            bucket = stores.setdefault(
                door,
                {
                    "label": name,
                    "consumers": 0,
                    "recaps": 0,
                    "store_key": r.get("place_key") or "",
                },
            )
            bucket["consumers"] += consumers
            bucket["recaps"] += 1
            door_names.setdefault(door, Counter())[name] += 1
            if r.get("where") and not door_where.get(door):
                door_where[door] = r["where"]
        else:
            add(stores, r.get("store"), consumers, r.get("store_kind"))
        add(states, (r.get("state") or "").upper(), consumers)

    mondays = list(weeks)
    if start is not None:
        mondays.append(week_start(start))
    if end is not None:
        mondays.append(week_start(end))
    by_week: list[dict] = []
    if mondays and rows:
        cursor, last = min(mondays), max(mondays)
        while cursor <= last:
            week = weeks.get(cursor, {"consumers": 0, "recaps": 0})
            by_week.append({"week_start": cursor.isoformat(), **week})
            cursor += timedelta(days=7)

    for door, names in door_names.items():
        label = names.most_common(1)[0][0]
        where = door_where.get(door)
        stores[door]["label"] = f"{label} — {where}" if where else label

    by_store, store_count = _ranked(stores, top_stores)
    by_retailer, retailer_count = _ranked(retailers, top_stores)
    by_state, state_count = _ranked(states, None)
    return {
        "total": total,
        "recaps": len(rows),
        # Distinct events behind those recaps: the base for "per event".
        "events": len({r["event"] for r in rows if r.get("event") is not None}),
        "by_week": by_week,
        "by_store": by_store,
        # The same recaps grouped by the name on the door (chain or account).
        "by_retailer": by_retailer,
        "retailer_count": retailer_count,
        "by_state": by_state,
        "store_count": store_count,
        "state_count": state_count,
    }


def _store(*names: str | None, aliases: dict[str, str] | None = None) -> str:
    """The first valid store name recorded, cleaned and shown under its accepted alias."""
    from recaps.catalog_hygiene import clean_store_display_name

    for name in names:
        cleaned = clean_store_display_name(name, aliases)
        if cleaned:
            return cleaned
    return ""


def _numbered(name: str | None, store_number: str | None) -> str:
    """ "H-E-B" + "614" -> "H-E-B #614": a recap's retailer with its store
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
) -> dict:
    """``store`` (and ``store_kind`` for a venue) for one recap: the first
    retailer name recorded, else the place its walk-in title names."""
    store = _store(*names, aliases=aliases)
    if store:
        return {"store": store}
    label, kind = place_from_walkin_title(event_name, address, event_type)
    if not label:
        return {"store": ""}
    if kind == KIND_VENUE:
        return {"store": label, "store_kind": KIND_VENUE}
    return {"store": _store(label, aliases=aliases)}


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
) -> list[dict]:
    """One row per approved recap that recorded consumers sampled.

    Each row: ``kind`` ("custom" / "legacy"), ``id``, ``day``, ``store``,
    ``state``, ``consumers``, ``recap_type`` ("retail" / "onprem" / "event" /
    "guerilla" / "seeding"), and ``store_kind="venue"`` when ``store`` is an
    event venue. ``include_archived=False`` also leaves out archived recaps
    (the dashboard totals count them today; the sentences written from these
    rows must not). ``channel`` optionally narrows to one channel lens
    (``all`` / ``store`` / ``retail`` / ``onprem`` / ``field``).
    """
    from events.distributor_scope import recap_distributor_q
    from events.retailer_aliases import accepted_alias_map
    from events.routing import extract_state_code
    from recaps.recap_types import (
        FIELD_RECAP_TYPES,
        classify_recap_type_from_names,
        normalize_channel_filter,
    )
    from utils.graphql.territory import recap_chains_q, recap_states_q

    _norm_channel, allowed_types = normalize_channel_filter(channel)

    live = {} if include_archived else {"archived_at__isnull": True}
    custom_st_q = recap_states_q(states)
    custom_ch_q = recap_chains_q(chains, is_custom=True)
    legacy_st_q = recap_states_q(states, recap_prefix="recap__", event_prefix="recap__event__")
    legacy_ch_q = recap_chains_q(
        chains, is_custom=False, recap_prefix="recap__", event_prefix="recap__event__"
    )

    window = _inclusive_dates_to_window(start, end)
    # Accepted store-name aliases only; empty for most tenants.
    aliases = accepted_alias_map(tenant_id)
    rows: list[dict] = []

    # Custom recaps: where and when each one happened…
    placed: dict[int, dict] = {}
    template_ids: set[int] = set()
    custom_base = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(tenant_id=tenant_id, **live),
            "event__",
            window,
        ),
        "",
    )
    if custom_st_q is not None:
        custom_base = custom_base.filter(custom_st_q)
    if custom_ch_q is not None:
        custom_base = custom_base.filter(custom_ch_q)
    if distributor_ids:
        custom_base = custom_base.filter(recap_distributor_q(distributor_ids))
    custom = (
        custom_base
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
            _numbered(recap_retailer, store_number),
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
        placed[recap_id] = {
            "event": event_id,
            "kind": "custom",
            "id": recap_id,
            "day": day.date(),
            "recap_type": rtype,
            # The recap's own retailer first (the eventRetailer resolver's
            # order), with its store number when one is known; then the
            # place a walk-in title names.
            **where_info,
            # The event's state, then the recap's own, then the address.
            "state": state or recap_state or extract_state_code(address) or "",
            "address": address or "",
        }

    # …and how many consumers it sampled, via a single zero-JOIN B-tree index
    # scan over pre-classified KPI field IDs for the tenant's templates.
    if placed:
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
                rows.append({**where, "consumers": int(consumers)})

    # Legacy recaps: one row per recap, summing its engagement rows.
    legacy: dict[int, dict] = {}
    engagements_base = _approved_only(
        _filter_event_window(
            ConsumerEngagements.objects.filter(
                recap__event__tenant_id=tenant_id,
                **{f"recap__{k}": v for k, v in live.items()},
            ),
            "recap__event__",
            window,
        ),
        "recap__",
    )
    if legacy_st_q is not None:
        engagements_base = engagements_base.filter(legacy_st_q)
    if legacy_ch_q is not None:
        engagements_base = engagements_base.filter(legacy_ch_q)
    if distributor_ids:
        engagements_base = engagements_base.filter(
            recap_distributor_q(distributor_ids, event_prefix="recap__event__")
        )
    engagements = (
        engagements_base
        .annotate(_day=_event_date_expr("recap__event__"))
        .filter(_day__isnull=False)
        .values_list(
            "recap_id",
            "recap__event_id",
            "total_consumer",
            "_day",
            "recap__retailer__name",
            "recap__event__retailer__name",
            "recap__event__request__retailer__name",
            "recap__event__request__retailer_name",
            "recap__event__state__code",
            "recap__state__code",
            "recap__event__address",
            "recap__event__name",
            "recap__event__event_type__name",
            "recap__event__custom_recap_template__name",
            "recap__event__request__request_type__name",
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
                "state": state or recap_state or extract_state_code(address) or "",
                "address": address or "",
                "consumers": 0,
            },
        )
        row["consumers"] += int(consumers or 0)
    rows.extend(legacy.values())
    return rows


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
        # v2: stores are physical locations; adds by_retailer.
        "tenant_consumer_breakdown_v2",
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
                ),
            ),
            start,
            end,
        ),
        domain="core_recaps",
    )
