"""Which physical store an event or a recap belongs to.

Store identity is the Account Map's and only the Account Map's
(:mod:`events.account_stores`): requests of one tenant that share a street
address or a ~11 m map cell are one store, named ``s<lowest request pk>``.
Nothing here defines a store a second way. This module only answers, for
the store profile, the month highlight and the links to them, "which of
those stores is this event at".

A store key is opaque to the browser. It is never trusted: every reader
rebuilds the tenant's own grouping and looks the key up in it, so a key
from another tenant is simply not found.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from events.account_stores import StoreIndex, build_store_identity_index

_KEY_RE = re.compile(r"^[se]\d{1,18}$")

_EVENT_FIELDS = (
    "pk",
    "request_id",
    "retailer_id",
    "request__retailer_id",
    "address",
    "coordinates",
)


def valid_key(raw) -> str | None:
    """``raw`` as a store key when it has the shape of one, else None."""
    text = str(raw or "").strip()
    return text if _KEY_RE.match(text) else None


@dataclass
class Places:
    """One tenant's store grouping, and which store each event is at."""

    tenant_id: int
    index: StoreIndex

    def keys(self) -> set[str]:
        return set(self.index.by_request.values()) | set(self.index.by_event.values())

    def has(self, key: str | None) -> bool:
        return bool(key) and key in self.keys()

    def requests_of(self, key: str) -> list[int]:
        return sorted(pk for pk, store in self.index.by_request.items() if store == key)

    def events_of(self, key: str) -> list[int]:
        return sorted(pk for pk, store in self.index.by_event.items() if store == key)

    def for_events(self, events) -> dict[int, str]:
        """``{event pk: store key}`` for a queryset of this tenant's events.
        An event that cannot be tied to one store is left out."""
        from events.map_points import event_map_point_details, is_lookup_worthy

        rows = list(events.values_list(*_EVENT_FIELDS).iterator())
        need_details_ids = [
            int(pk)
            for pk, request_id, _rid, _rrid, addr, coords in rows
            if not (request_id and request_id in self.index.by_request)
            and int(pk) not in self.index.by_event
            and not is_lookup_worthy(addr)
            and not coords
        ]
        ev_details = {}
        if need_details_ids:
            from events.models import Event

            ev_details = event_map_point_details(
                Event.objects.filter(pk__in=need_details_ids).only(
                    "id", "address", "coordinates"
                )
            )
        out: dict[int, str] = {}
        for pk, request_id, retailer_id, request_retailer_id, address, coordinates in rows:
            detail = ev_details.get(int(pk))
            key = self.index.store_for_event(
                tenant_id=self.tenant_id,
                request_id=request_id,
                retailer_id=retailer_id or request_retailer_id,
                address=address,
                coordinates=coordinates,
                event_id=int(pk),
                resolved_address=detail.resolved_address if detail else None,
                resolved_point=(detail.lat, detail.lng) if detail else None,
            )
            if key:
                out[int(pk)] = key
        return out

    def for_event_ids(self, event_ids) -> dict[int, str]:
        from events.models import Event

        ids = {int(i) for i in event_ids if i}
        if not ids:
            return {}
        return self.for_events(Event.objects.filter(tenant_id=self.tenant_id, id__in=ids))


def tenant_places(tenant_id: int) -> Places:
    """The Account Map's grouping of one tenant's live requests and placed
    filed-recap events into stores.

    Only the identity half of ``build_store_index``: the visit and planned
    tallies the map draws are not needed here and are not computed.
    """
    return Places(tenant_id=tenant_id, index=build_store_identity_index(tenant_id))


def live_events(tenant_id: int):
    """A tenant's events whose request (or co-activation host's request) was
    not soft-deleted (events with no request are kept), the rule every
    client-facing reader uses."""
    from django.db.models import Q

    from events.models import Event

    return (
        Event.objects.filter(tenant_id=tenant_id)
        .filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
        .exclude(co_activation_host__request__deleted_at__isnull=False)
    )


def store_headers_bulk(
    tenant_id: int,
    places: Places,
    keys,
    *,
    aliases: dict[str, str] | None = None,
) -> dict[str, dict]:
    """Batched ``{store_key: {name, address, city, state}}`` for many keys at once.

    Eliminates per-store N+1 queries on Request / Event / CustomRecap / Recap /
    RetailerAlias and O(Stores * AllRequests) scans over ``places.index``.
    """
    from collections import Counter

    from events.map_points import _stored_point, is_lookup_worthy
    from events.market import parse_address_geo, tidy_city
    from events.models import Event, Request
    from events.retailer_aliases import accepted_alias_map
    from events.store_labels import clean_store_label, is_date_only
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    wanted = {str(k) for k in keys if k}
    if not wanted:
        return {}

    aliases_map = aliases if aliases is not None else accepted_alias_map(tenant_id)

    reqs_by_key: dict[str, list[int]] = {}
    for pk, sk in places.index.by_request.items():
        if sk in wanted:
            reqs_by_key.setdefault(sk, []).append(int(pk))
    for rlist in reqs_by_key.values():
        rlist.sort()

    evs_by_key: dict[str, list[int]] = {}
    for pk, sk in places.index.by_event.items():
        if sk in wanted:
            evs_by_key.setdefault(sk, []).append(int(pk))
    for elist in evs_by_key.values():
        elist.sort()

    all_req_ids = sorted({pk for rlist in reqs_by_key.values() for pk in rlist})
    req_by_id: dict[int, object] = {}
    if all_req_ids:
        for req in (
            Request.objects.filter(tenant_id=tenant_id, pk__in=all_req_ids)
            .select_related("retailer", "location", "state", "map_point")
            .order_by("pk")
        ):
            req_by_id[int(req.pk)] = req

    acc: dict[str, dict] = {}
    fallback_keys: list[str] = []

    for key in wanted:
        names: Counter[str] = Counter()
        address = ""
        city = ""
        state = ""
        for rpk in reqs_by_key.get(key, ()):
            req = req_by_id.get(rpk)
            if req is None:
                continue
            mp = getattr(req, "map_point", None)
            mp_ok = mp is not None and _stored_point(req, mp) is not None
            mp_name = (mp.resolved_name or "").strip() if mp_ok else ""
            mp_addr = (mp.resolved_address or "").strip() if mp_ok else ""
            ret_name = getattr(getattr(req, "retailer", None), "name", None)
            label = next(
                (
                    s.strip()
                    for s in (ret_name, req.retailer_name, req.name, mp_name)
                    if s and s.strip()
                ),
                "",
            )
            if label:
                names[clean_store_display_name(label, aliases_map) or label] += 1
            eff_addr = (
                (req.address or "").strip()
                if is_lookup_worthy(req.address)
                else (mp_addr or (req.address or "").strip())
            )
            code = getattr(getattr(req, "state", None), "code", None) or ""
            loc_name = getattr(getattr(req, "location", None), "name", None) or ""
            if not address and eff_addr:
                address = eff_addr
                geo = parse_address_geo(address)
                city = (loc_name or geo.city or "").strip()
                state = (code or geo.state_code or "").upper()
            if not city and loc_name:
                city = loc_name.strip()
            if not state and code:
                state = code.upper()

        acc[key] = {
            "names": names,
            "address": address,
            "city": city,
            "state": state,
        }
        if evs_by_key.get(key) and (not names or not address or not state):
            fallback_keys.append(key)

    if fallback_keys:
        all_ev_ids = sorted({pk for k in fallback_keys for pk in evs_by_key[k]})
        ev_by_id = {
            int(ev.pk): ev
            for ev in Event.objects.filter(tenant_id=tenant_id, pk__in=all_ev_ids)
            .select_related(
                "retailer",
                "retailer__location",
                "retailer__location__state",
                "location",
                "location__state",
                "state",
                "map_point",
            )
            .order_by("pk")
        }
        recap_info: dict[int, tuple[str, str, str, str, str]] = {}
        for ev_id, r_name, t_name, t_addr, loc_n, st_c in (
            CustomRecap.objects.filter(
                custom_filed_q(), event_id__in=all_ev_ids, archived_at__isnull=True
            )
            .values_list(
                "event_id",
                "retailer__name",
                "typed_store_name",
                "typed_store_address",
                "location__name",
                "state__code",
            )
            .order_by("event_id", "-approved", "-submitted_at", "-id")
        ):
            eid = int(ev_id)
            if eid not in recap_info:
                recap_info[eid] = (
                    r_name or "",
                    t_name or "",
                    t_addr or "",
                    loc_n or "",
                    st_c or "",
                )
        for ev_id, r_name, loc_n, st_c in (
            Recap.objects.filter(
                legacy_filed_q(), event_id__in=all_ev_ids, archived_at__isnull=True
            )
            .values_list("event_id", "retailer__name", "location__name", "state__code")
            .order_by("event_id", "-approved", "-submited_at", "-id")
        ):
            eid = int(ev_id)
            if eid not in recap_info:
                recap_info[eid] = (r_name or "", "", "", loc_n or "", st_c or "")

        for key in fallback_keys:
            st = acc[key]
            names = st["names"]
            address = st["address"]
            city = st["city"]
            state = st["state"]
            for epk in evs_by_key.get(key, ()):
                ev = ev_by_id.get(epk)
                if ev is None:
                    continue
                r_name, t_name, t_addr, r_loc, r_st = recap_info.get(
                    int(ev.pk), ("", "", "", "", "")
                )
                try:
                    mp = ev.map_point
                except Exception:  # noqa: BLE001
                    mp = None
                mp_ok = mp is not None and _stored_point(ev, mp) is not None
                mp_name = (mp.resolved_name or "").strip() if mp_ok else ""
                mp_addr = (mp.resolved_address or "").strip() if mp_ok else ""
                ev_ret_name = (
                    getattr(getattr(ev, "retailer", None), "name", None) or ""
                )
                ev_label = clean_store_label(ev.name)
                if is_date_only(ev_label):
                    ev_label = ""
                raw_label = next(
                    (
                        s.strip()
                        for s in (r_name, ev_ret_name, mp_name, t_name, ev_label)
                        if s and s.strip()
                    ),
                    "",
                )
                if raw_label:
                    label = clean_store_label(raw_label)
                    names[clean_store_display_name(label, aliases_map) or label] += 1
                eff_addr = (
                    (ev.address or "").strip()
                    if is_lookup_worthy(ev.address)
                    else (
                        mp_addr
                        or (t_addr.strip() if is_lookup_worthy(t_addr) else "")
                        or (ev.address or "").strip()
                    )
                )
                loc = getattr(ev, "location", None) or getattr(
                    getattr(ev, "retailer", None), "location", None
                )
                st_obj = getattr(ev, "state", None) or getattr(loc, "state", None)
                loc_name = (getattr(loc, "name", None) or r_loc or "").strip()
                code = (getattr(st_obj, "code", None) or r_st or "").strip().upper()
                if not address and eff_addr:
                    address = eff_addr
                    geo = parse_address_geo(address)
                    city = (loc_name or geo.city or "").strip()
                    state = (code or geo.state_code or "").upper()
                if not city and loc_name:
                    city = loc_name
                if not state and code:
                    state = code
            st["address"] = address
            st["city"] = city
            st["state"] = state

    return {
        key: {
            "name": st["names"].most_common(1)[0][0] if st["names"] else "",
            "address": st["address"],
            "city": tidy_city(st["city"]),
            "state": st["state"],
        }
        for key, st in acc.items()
    }


def store_header(tenant_id: int, places: Places, key: str) -> dict:
    """Name, address, city and state of a store, from its requests or events."""
    if not key:
        return {"name": "", "address": "", "city": "", "state": ""}
    return store_headers_bulk(tenant_id, places, (key,)).get(
        key, {"name": "", "address": "", "city": "", "state": ""}
    )


def named_store_links(
    tenant_id: int, distributor_ids: list[int] | None = None
) -> list[dict]:
    """Names on the charts that are exactly one store: ``[{name, store_key}]``.

    A store is listed under its own name and its chain's, each as the charts
    write it, and under the spelling it was typed with. A name with several
    locations ("Total Wine & More") is left out: a chart row for the name is
    all of them, not one store.
    ``distributor_ids`` keeps it to stores those distributors have events at.
    """
    from events.distributor_scope import event_distributor_q
    from events.map_points import _stored_point
    from events.models import Event, Request
    from events.retailer_aliases import accepted_alias_map, alias_key
    from recaps.catalog_hygiene import clean_store_display_name

    places = tenant_places(tenant_id)
    aliases = accepted_alias_map(tenant_id)
    by_name: dict[str, dict] = {}
    typed_as: dict[str, tuple[str, str]] = {}

    def add(label: str, address: str | None, key: str | None) -> None:
        shown = clean_store_display_name(label, aliases) or label
        chain = clean_store_display_name(
            shown, aliases, strip_store_number=True, address=address
        )
        for name in {shown, chain or shown}:
            held = by_name.setdefault(name.casefold(), {"name": name, "keys": set()})
            held["keys"].add(key)
        if alias_key(label) not in aliases:
            typed_as.setdefault(label.casefold(), (label, shown.casefold()))

    requests = Request.objects.filter(tenant_id=tenant_id, deleted_at__isnull=True)
    if distributor_ids:
        requests = requests.filter(distributor_id__in=distributor_ids)
    rows = requests.values_list("pk", "retailer__name", "retailer_name", "address")
    for pk, retailer, typed, address in rows.iterator():
        label = next((s.strip() for s in (retailer, typed) if s and s.strip()), "")
        if label:
            add(label, address, places.index.store_for_request(int(pk)))

    if places.index.by_event:
        ev_rows = (
            Event.objects.filter(tenant_id=tenant_id, pk__in=list(places.index.by_event))
            .select_related("retailer", "map_point")
        )
        if distributor_ids:
            ev_rows = ev_rows.filter(event_distributor_q(distributor_ids))
        for ev in ev_rows:
            skey = places.index.by_event.get(int(ev.pk))
            if not skey:
                continue
            try:
                mp = ev.map_point
            except Exception:  # noqa: BLE001
                mp = None
            mp_name = (
                (mp.resolved_name or "").strip()
                if (mp is not None and _stored_point(ev, mp) is not None)
                else ""
            )
            ret_name = getattr(getattr(ev, "retailer", None), "name", None) or ""
            label = next((s.strip() for s in (ret_name, mp_name) if s and s.strip()), "")
            if label:
                add(label, ev.address, skey)

    for typed, (label, shown) in typed_as.items():
        by_name.setdefault(typed, {"name": label, "keys": by_name[shown]["keys"]})

    return sorted(
        (
            {"name": held["name"], "store_key": next(iter(held["keys"]))}
            for held in by_name.values()
            if len(held["keys"]) == 1
        ),
        key=lambda row: row["name"].casefold(),
    )
