"""Which physical store a request or an event belongs to, for the Account Map.

A store is a PLACE: one street address, or one spot on the ground. It is not
a Retailer row. Bulk imports hang every location of a banner off one Retailer
("Total Wine"), and some stores have two Retailer rows spelled differently, so
counting by Retailer gave every Total Wine the whole banner's visit count and
drew them as one account.

Two requests are the same store when, inside one tenant, they share a
normalised street address (and their positions, where known, are within a
kilometre) or sit on the same ~11 m map cell. Visits (events
with a filed recap) and planned work are then counted per store.

Nothing here is estimated: an event that cannot be tied to one store is left
out of every store's count rather than spread across a banner.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from events.map_points import is_lookup_worthy, normalise_address

# 4 decimal places of a degree is about 11 m: the same building.
_CELL_DECIMALS = 4

_GENERIC_RESOLVED_NAMES = frozenset(
    {
        "",
        "store",
        "retail store",
        "demo",
        "sampling",
        "walk-up",
        "walk up",
        "walkup",
        "event",
        "shift",
        "visit",
        "tbd",
        "n/a",
    }
)


def _address_key(tenant_id, address) -> str | None:
    if not is_lookup_worthy(address):
        return None
    return f"{tenant_id}|a|{normalise_address(address)}"


def _cell_key(tenant_id, point) -> str | None:
    if point is None:
        return None
    lat, lng = point
    return f"{tenant_id}|g|{lat:.{_CELL_DECIMALS}f}|{lng:.{_CELL_DECIMALS}f}"


def _name_city_state_key(
    tenant_id, name: str, city: str, state_code: str
) -> str | None:
    clean_name = " ".join((name or "").split()).strip()
    clean_city = " ".join((city or "").split()).strip()
    clean_state = (state_code or "").strip().upper()
    if (
        not clean_name
        or not clean_city
        or not clean_state
        or clean_name.casefold() in _GENERIC_RESOLVED_NAMES
    ):
        return None
    return f"{tenant_id}|n|{clean_name.casefold()}|{clean_city.casefold()}|{clean_state}"


# Two positions further apart than this are not one store, whatever the
# address text says.
_SAME_PLACE_KM = 1.0


def _far_apart(a, b) -> bool:
    """True when both positions are known and more than ~1 km apart."""
    if a is None or b is None:
        return False
    d_lat = (a[0] - b[0]) * 111.0
    d_lng = (a[1] - b[1]) * 111.0 * math.cos(math.radians((a[0] + b[0]) / 2))
    return (d_lat * d_lat + d_lng * d_lng) ** 0.5 > _SAME_PLACE_KM


class _Holder:
    """Anything with ``coordinates`` + ``address``, for trusted map points."""

    __slots__ = ("coordinates", "address")

    def __init__(self, coordinates, address=None):
        self.coordinates = coordinates
        self.address = address


def _point(coordinates, address=None, *, state_code: str | None = None):
    from events.us_state_bounds import trusted_account_map_point

    return trusted_account_map_point(
        _Holder(coordinates, address), state_code=state_code
    )


@dataclass
class StoreIndex:
    """Store identity for every live request and placed filed-recap event of a
    tenant, plus the per-store filed-visit and planned tallies."""

    # request pk -> store key ("s<lowest request pk in the store>")
    by_request: dict[int, str] = field(default_factory=dict)
    # request-less filed-recap event pk -> store key ("s<pk>" or "e<lowest event pk>")
    by_event: dict[int, str] = field(default_factory=dict)
    # place key (address or map cell) -> store key (None = ambiguous)
    by_place: dict[str, str | None] = field(default_factory=dict)
    # retailer pk -> store keys its requests / events sit at
    by_retailer: dict[int, set[str]] = field(default_factory=dict)
    # store key -> distinct events with a filed recap
    visits: dict[str, set[int]] = field(default_factory=dict)
    # store key -> date of its newest filed visit
    last_visits: dict[str, object] = field(default_factory=dict)
    planned: set[str] = field(default_factory=set)

    def store_for_request(self, request_id: int) -> str:
        return self.by_request.get(request_id) or f"s{request_id}"

    def visit_count(self, store_key: str) -> int:
        return len(self.visits.get(store_key, ()))

    def last_visit(self, store_key: str):
        """When this store's newest filed visit happened; None when never."""
        return self.last_visits.get(store_key)

    def is_planned(self, store_key: str) -> bool:
        return store_key in self.planned

    def clone_identity(self) -> StoreIndex:
        """Return a fresh StoreIndex sharing only copied identity maps."""
        return StoreIndex(
            by_request=dict(self.by_request),
            by_event=dict(self.by_event),
            by_place=dict(self.by_place),
            by_retailer={k: set(v) for k, v in self.by_retailer.items()},
            visits={},
            last_visits={},
            planned=set(),
        )

    def store_for_event(
        self,
        *,
        tenant_id,
        request_id,
        retailer_id,
        address,
        coordinates,
        event_id: int | None = None,
        resolved_address: str | None = None,
        resolved_point: tuple[float, float] | None = None,
    ) -> str | None:
        """The store an event happened at, or None when it cannot be told."""
        if request_id and request_id in self.by_request:
            return self.by_request[request_id]
        if event_id and int(event_id) in self.by_event:
            return self.by_event[int(event_id)]
        pt = _point(coordinates, address) or resolved_point
        for key in (
            _address_key(tenant_id, address),
            _address_key(tenant_id, resolved_address),
            _cell_key(tenant_id, pt),
        ):
            if key and self.by_place.get(key):
                return self.by_place[key]
        if retailer_id and not is_lookup_worthy(address) and not is_lookup_worthy(resolved_address) and pt is None:
            stores = self.by_retailer.get(int(retailer_id)) or set()
            if len(stores) == 1:
                return next(iter(stores))
        return None


def _group_requests(
    rows, *, map_details=None, expected_states: dict[int, str] | None = None
) -> StoreIndex:
    """Union requests that share an address or a map cell (per tenant)."""
    from events.us_state_bounds import point_matches_expected_state

    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            # The lowest pk names the store, so the key is stable.
            lo, hi = (ra, rb) if ra < rb else (rb, ra)
            parent[hi] = lo

    # One typed address can be two places ("100 Main St" in two towns), so
    # an address only joins rows whose positions do not disagree.
    at_address: dict[str, list[tuple[int, tuple[float, float] | None]]] = {}
    at_cell: dict[str, int] = {}
    places: dict[int, list[str]] = {}
    retailers: dict[int, int | None] = {}
    for pk, tenant_id, retailer_id, address, coordinates in rows:
        pk = int(pk)
        parent[pk] = pk
        retailers[pk] = retailer_id
        exp_state = (expected_states.get(pk, "") if expected_states else "") or ""
        point = _point(coordinates, address, state_code=exp_state)
        resolved_addr = ""
        if map_details and pk in map_details:
            detail = map_details[pk]
            detail_ok = point_matches_expected_state(
                detail.lat,
                detail.lng,
                expected_state=exp_state,
                raw_address=address,
                resolved_address=detail.resolved_address,
            )
            if point is None and detail_ok:
                point = (detail.lat, detail.lng)
            if (
                detail_ok
                and not is_lookup_worthy(address)
                and is_lookup_worthy(detail.resolved_address)
            ):
                resolved_addr = detail.resolved_address
        keys: list[str] = []
        for candidate_addr in (address, resolved_addr):
            address_key = _address_key(tenant_id, candidate_addr)
            if address_key and address_key not in keys:
                keys.append(address_key)
                held = at_address.setdefault(address_key, [])
                for i, (other, other_point) in enumerate(held):
                    if not _far_apart(point, other_point):
                        union(other, pk)
                        if other_point is None and point is not None:
                            held[i] = (other, point)
                        break
                else:
                    held.append((pk, point))
        cell_key = _cell_key(tenant_id, point)
        if cell_key:
            keys.append(cell_key)
            if cell_key in at_cell:
                union(at_cell[cell_key], pk)
            else:
                at_cell[cell_key] = pk
        places[pk] = keys

    index = StoreIndex()
    for pk in parent:
        store = f"s{find(pk)}"
        index.by_request[pk] = store
        for key in places[pk]:
            # One address text at two places: an event cannot be placed by
            # that text alone, so the key answers "unknown" (None).
            held = index.by_place.get(key, store)
            index.by_place[key] = store if held == store else None
        rid = retailers[pk]
        if rid:
            index.by_retailer.setdefault(int(rid), set()).add(store)
    return index


def _add_requestless_filed_events(index: StoreIndex, tenant_id: int | None) -> None:
    """Attach request-less filed-recap Events to matching ``s<pk>`` stores or
    group them into stable ``e<lowest_event_pk>`` stores."""
    from events.map_points import event_map_point_details
    from events.market import parse_address_geo
    from events.models import Event
    from events.store_labels import clean_store_label, is_date_only
    from events.us_state_bounds import point_matches_expected_state, trusted_account_map_point
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    has_filed_recap = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"), archived_at__isnull=True
        ).filter(legacy_filed_q())
    ) | Exists(
        CustomRecap.objects.filter(
            event_id=OuterRef("pk"), archived_at__isnull=True
        ).filter(custom_filed_q())
    )
    ev_qs = (
        Event.objects.filter(request_id__isnull=True)
        .exclude(co_activation_host__request__deleted_at__isnull=False)
        .filter(has_filed_recap)
        .select_related(
            "location",
            "location__state",
            "state",
            "retailer",
            "retailer__location",
            "retailer__location__state",
        )
        .only(
            "id",
            "tenant_id",
            "retailer_id",
            "name",
            "address",
            "coordinates",
            "location__name",
            "location__state__code",
            "state__code",
            "retailer__name",
            "retailer__location__name",
            "retailer__location__state__code",
        )
        .order_by("id")
    )
    if tenant_id is not None:
        ev_qs = ev_qs.filter(tenant_id=tenant_id)
    events = list(ev_qs)
    if not events:
        return

    ev_ids = [int(ev.pk) for ev in events]
    ev_details = event_map_point_details(events)

    recap_meta: dict[int, tuple[int | None, str, str, str, str]] = {}
    for ev_id, r_id, typed_name, typed_addr, loc_name, st_code in (
        CustomRecap.objects.filter(
            custom_filed_q(), event_id__in=ev_ids, archived_at__isnull=True
        )
        .values_list(
            "event_id",
            "retailer_id",
            "typed_store_name",
            "typed_store_address",
            "location__name",
            "state__code",
        )
        .order_by("event_id", "-approved", "-submitted_at", "-id")
    ):
        eid = int(ev_id)
        if eid not in recap_meta:
            recap_meta[eid] = (
                r_id,
                typed_name or "",
                typed_addr or "",
                loc_name or "",
                st_code or "",
            )

    missing_recap_ids = [eid for eid in ev_ids if eid not in recap_meta]
    if missing_recap_ids:
        for ev_id, r_id, loc_name, st_code in (
            Recap.objects.filter(
                legacy_filed_q(), event_id__in=missing_recap_ids, archived_at__isnull=True
            )
            .values_list("event_id", "retailer_id", "location__name", "state__code")
            .order_by("event_id", "-approved", "-submited_at", "-id")
        ):
            eid = int(ev_id)
            if eid not in recap_meta:
                recap_meta[eid] = (r_id, "", "", loc_name or "", st_code or "")

    # Union-Find for standalone request-less events that don't merge into an s<pk> store.
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            lo, hi = (ra, rb) if ra < rb else (rb, ra)
            parent[hi] = lo

    at_address: dict[str, list[tuple[int, tuple[float, float] | None]]] = {}
    at_cell: dict[str, int] = {}
    at_name_city_state: dict[str, list[tuple[int, tuple[float, float] | None]]] = {}
    ev_place_keys: dict[int, list[str]] = {}
    ev_retailers: dict[int, int | None] = {}
    unplaced_retailer_candidates: list[tuple[int, int]] = []

    for ev in events:
        pk = int(ev.pk)
        r_id, _typed_name, typed_addr, r_loc_name, r_state_code = recap_meta.get(
            pk, (None, "", "", "", "")
        )
        eff_retailer_id = r_id or ev.retailer_id
        raw_addr = (ev.address or "").strip()

        ev_loc = getattr(ev, "location", None)
        ret = getattr(ev, "retailer", None)
        ret_loc = getattr(ret, "location", None) if ret else None
        ev_state = getattr(ev, "state", None)
        loc_state = getattr(ev_loc or ret_loc, "state", None)
        raw_geo = parse_address_geo(raw_addr) if raw_addr else None

        eff_state = (
            r_state_code
            or (ev_state.code if ev_state else "")
            or (loc_state.code if loc_state else "")
            or (raw_geo.state_code if raw_geo else "")
            or ""
        ).strip().upper()

        detail = ev_details.get(pk)
        if detail is not None and not point_matches_expected_state(
            detail.lat,
            detail.lng,
            expected_state=eff_state,
            raw_address=raw_addr,
            resolved_address=detail.resolved_address,
        ):
            detail = None

        resolved_addr = (detail.resolved_address if detail else "") or (
            typed_addr if is_lookup_worthy(typed_addr) else ""
        )
        resolved_name = (detail.resolved_name if detail else "").strip()
        point = trusted_account_map_point(ev, state_code=eff_state)
        if point is None and detail is not None:
            point = (detail.lat, detail.lng)

        # 1. Try merging into an existing s<request_pk> store first.
        matched_req_store: str | None = None
        for key in (
            _address_key(ev.tenant_id, raw_addr),
            _address_key(ev.tenant_id, resolved_addr),
            _cell_key(ev.tenant_id, point),
        ):
            if key and index.by_place.get(key):
                matched_req_store = index.by_place[key]
                break

        if matched_req_store is not None:
            index.by_event[pk] = matched_req_store
            continue

        # 2. Concrete physical placement signal gate (vague unplaceable recaps stay excluded).
        res_geo = parse_address_geo(resolved_addr) if resolved_addr else None
        city = (
            r_loc_name
            or (ev_loc.name if ev_loc else "")
            or (ret_loc.name if ret_loc else "")
            or (res_geo.city if res_geo else "")
            or (raw_geo.city if raw_geo else "")
            or ""
        ).strip()
        if not eff_state and res_geo and res_geo.state_code:
            eff_state = res_geo.state_code.upper()

        clean_res_name = clean_store_label(resolved_name).strip()
        if is_date_only(clean_res_name):
            clean_res_name = ""
        name_city_state_key = _name_city_state_key(
            ev.tenant_id, clean_res_name, city, eff_state
        )
        qualifies = bool(
            is_lookup_worthy(raw_addr)
            or is_lookup_worthy(resolved_addr)
            or point is not None
            or name_city_state_key is not None
        )
        if not qualifies:
            if (
                eff_retailer_id
                and not is_lookup_worthy(raw_addr)
                and not is_lookup_worthy(resolved_addr)
                and point is None
            ):
                unplaced_retailer_candidates.append((pk, int(eff_retailer_id)))
            continue

        parent[pk] = pk
        ev_retailers[pk] = eff_retailer_id
        place_keys: list[str] = []

        for candidate_addr in (raw_addr, resolved_addr):
            addr_key = _address_key(ev.tenant_id, candidate_addr)
            if addr_key and addr_key not in place_keys:
                place_keys.append(addr_key)
                held = at_address.setdefault(addr_key, [])
                for i, (other, other_point) in enumerate(held):
                    if not _far_apart(point, other_point):
                        union(other, pk)
                        if other_point is None and point is not None:
                            held[i] = (other, point)
                        break
                else:
                    held.append((pk, point))

        cell_key = _cell_key(ev.tenant_id, point)
        if cell_key:
            place_keys.append(cell_key)
            if cell_key in at_cell:
                union(at_cell[cell_key], pk)
            else:
                at_cell[cell_key] = pk

        if name_city_state_key:
            held_ncs = at_name_city_state.setdefault(name_city_state_key, [])
            for i, (other, other_point) in enumerate(held_ncs):
                if not _far_apart(point, other_point):
                    union(other, pk)
                    if other_point is None and point is not None:
                        held_ncs[i] = (other, point)
                    break
            else:
                held_ncs.append((pk, point))

        ev_place_keys[pk] = place_keys

    for pk in parent:
        store = f"e{find(pk)}"
        index.by_event[pk] = store
        for key in ev_place_keys[pk]:
            held = index.by_place.get(key, store)
            index.by_place[key] = store if held == store else None
        rid = ev_retailers[pk]
        if rid:
            index.by_retailer.setdefault(int(rid), set()).add(store)

    for pk, rid in unplaced_retailer_candidates:
        stores = index.by_retailer.get(rid) or set()
        if len(stores) == 1:
            index.by_event[pk] = next(iter(stores))


def _compute_store_identity_index(tenant_id: int | None = None) -> StoreIndex:
    """Compute unified store identity for both Request-backed ``s<pk>`` stores
    and request-less filed-recap ``e<pk>`` stores."""
    from events.map_points import request_map_point_details
    from events.models import Request

    requests = Request.objects.filter(deleted_at__isnull=True)
    if tenant_id is not None:
        requests = requests.filter(tenant_id=tenant_id)
    raw_rows = list(
        requests.values_list(
            "pk",
            "tenant_id",
            "retailer_id",
            "address",
            "coordinates",
            "state__code",
            "location__state__code",
            "retailer__location__state__code",
        )
    )
    req_rows = [
        (pk, tid, rid, addr, coords)
        for pk, tid, rid, addr, coords, _st, _loc_st, _ret_loc_st in raw_rows
    ]
    expected_states = {
        int(pk): (st or loc_st or ret_loc_st or "").strip().upper()
        for pk, _tid, _rid, _addr, _coords, st, loc_st, ret_loc_st in raw_rows
    }
    need_rmp = [
        pk
        for pk, _tid, _rid, addr, coords in req_rows
        if _point(coords, addr, state_code=expected_states.get(int(pk), "")) is None
    ]
    rmp_details = (
        request_map_point_details(
            requests.filter(pk__in=need_rmp).only("id", "address", "coordinates")
        )
        if need_rmp
        else {}
    )
    index = _group_requests(
        req_rows, map_details=rmp_details, expected_states=expected_states
    )
    _add_requestless_filed_events(index, tenant_id)
    return index


def build_store_identity_index(tenant_id: int | None = None) -> StoreIndex:
    """Unified store identity for both Request-backed ``s<pk>`` stores and
    request-less filed-recap ``e<pk>`` stores."""
    if tenant_id is None:
        return _compute_store_identity_index(None)
    from recaps.report_cache import cached_tenant_report

    cached = cached_tenant_report(
        "buildStoreIdentityIndex",
        int(tenant_id),
        {},
        lambda: _compute_store_identity_index(int(tenant_id)),
        deepcopy_result=False,
        domain="core_recaps",
    )
    return cached.clone_identity()


def _compute_store_index(
    tenant_id: int | None = None,
    *,
    now=None,
    distributor_ids: list[int] | None = None,
) -> StoreIndex:
    from events.admin_payloads import _status_q
    from events.distributor_scope import event_distributor_q, recap_distributor_q
    from events.models import Event, Request
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    now = now or timezone.now()
    index = build_store_identity_index(tenant_id)
    requests = Request.objects.filter(deleted_at__isnull=True)
    if tenant_id is not None:
        requests = requests.filter(tenant_id=tenant_id)
    if distributor_ids:
        requests = requests.filter(distributor_id__in=distributor_ids)

    event_fields = (
        "event_id",
        "event__tenant_id",
        "event__request_id",
        "retailer_id",
        "event__retailer_id",
        "event__request__retailer_id",
        "event__address",
        "event__coordinates",
        "event__date",
    )
    legacy = Recap.objects.filter(legacy_filed_q(), archived_at__isnull=True)
    custom = CustomRecap.objects.filter(custom_filed_q(), archived_at__isnull=True)
    for qs in (legacy, custom):
        qs = qs.exclude(
            Q(event__request__deleted_at__isnull=False)
            | Q(event__co_activation_host__request__deleted_at__isnull=False)
        )
        if tenant_id is not None:
            qs = qs.filter(event__tenant_id=tenant_id)
        if distributor_ids:
            qs = qs.filter(recap_distributor_q(distributor_ids))
        for (
            event_id,
            ev_tenant,
            request_id,
            recap_retailer,
            event_retailer,
            request_retailer,
            address,
            coordinates,
            event_date,
        ) in qs.values_list(*event_fields).iterator():
            if not event_id:
                continue
            store = index.store_for_event(
                tenant_id=ev_tenant,
                request_id=request_id,
                retailer_id=recap_retailer or event_retailer or request_retailer,
                address=address,
                coordinates=coordinates,
                event_id=int(event_id),
            )
            if store:
                index.visits.setdefault(store, set()).add(int(event_id))
                if event_date is not None:
                    held = index.last_visits.get(store)
                    if held is None or event_date > held:
                        index.last_visits[store] = event_date

    future_events = Event.objects.filter(start_time__gte=now).exclude(
        Q(request__deleted_at__isnull=False)
        | Q(co_activation_host__request__deleted_at__isnull=False)
    )
    if tenant_id is not None:
        future_events = future_events.filter(tenant_id=tenant_id)
    if distributor_ids:
        future_events = future_events.filter(event_distributor_q(distributor_ids))
    for ev_id, ev_tenant, request_id, event_retailer, request_retailer, address, coordinates in (
        future_events.values_list(
            "pk",
            "tenant_id",
            "request_id",
            "retailer_id",
            "request__retailer_id",
            "address",
            "coordinates",
        ).iterator()
    ):
        store = index.store_for_event(
            tenant_id=ev_tenant,
            request_id=request_id,
            retailer_id=event_retailer or request_retailer,
            address=address,
            coordinates=coordinates,
            event_id=int(ev_id),
        )
        if store:
            index.planned.add(store)

    future_requests = requests.filter(date__gte=now).filter(
        _status_q("approved", "scheduled")
    )
    for pk in future_requests.values_list("pk", flat=True).iterator():
        index.planned.add(index.store_for_request(int(pk)))
    return index


def build_store_index(
    tenant_id: int | None = None,
    *,
    now=None,
    distributor_ids: list[int] | None = None,
) -> StoreIndex:
    """Store identity and per-store tallies for one tenant (all when None).

    Soft-deleted requests are not stores, and neither their filed recaps nor
    their future events count towards any store. With ``distributor_ids`` the
    tallies count only those distributors' events; a store keeps its key.
    """
    if tenant_id is None:
        return _compute_store_index(None, now=now)
    from recaps.report_cache import cached_tenant_report

    eff_now = now or timezone.now()
    now_key = (
        now.isoformat()
        if now is not None
        else eff_now.strftime("%Y-%m-%dT%H:%M")
    )
    return cached_tenant_report(
        "buildStoreIndex",
        int(tenant_id),
        {"now": now_key, "distributors": distributor_ids or []},
        lambda: _compute_store_index(
            int(tenant_id), now=eff_now, distributor_ids=distributor_ids
        ),
        deepcopy_result=False,
        domain="core_recaps",
    )
