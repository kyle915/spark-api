"""Skinny admin payloads: sidebar badge counts and Account Map pins.

The sidebar used to download up to 2,000 fat Request rows on every admin
page just to tally a handful of integers. Account Map reused the Master
Tracker connection (products, open shifts, recap rollups) for lat/lng
pins. These helpers query only what those surfaces need.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone
from strawberry.relay import to_base64

from events.cancelled import live_event_q
from events.distributor_scope import event_distributor_q, recap_distributor_q
from events.models import Event, Request, Retailer
from events.types import _serialize_dt
from recaps.filed import (
    custom_filed_q,
    legacy_filed_q,
    missing_recap_events_queryset,
)
from recaps.models import CustomRecap, Recap

DONE_SLUGS = ("done", "completed")
APPROVAL_SLUGS = ("pending", "queue")
UPCOMING_SLUGS = ("approved", "scheduled")
ALERT_REVIEW_SLUGS = ("approved", "declined")

ACCOUNT_MAP_CAP = 2000


def _status_q(*slugs: str) -> Q:
    q = Q()
    for slug in slugs:
        q |= Q(status__slug__iexact=slug) | Q(status__name__iexact=slug)
    return q


def scoped_requests(
    tenant_id: int | None, distributor_ids: list[int] | None = None
) -> QuerySet[Request]:
    qs = Request.objects.filter(deleted_at__isnull=True)
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    if distributor_ids:
        qs = qs.filter(distributor_id__in=distributor_ids)
    qs._spark_tenant_id = tenant_id
    return qs


@dataclass(frozen=True)
class SidebarRequestCountsData:
    tracker: int
    approvals: int
    approvals_sla_breach: int
    upcoming: int
    done_30d: int
    recaps_due: int


def compute_sidebar_request_counts(
    qs: QuerySet[Request],
    *,
    now=None,
    tenant_id: int | None = None,
    skip_missing_recaps: bool = False,
    distributor_ids: list[int] | None = None,
) -> SidebarRequestCountsData:
    """Badge integers that used to be tallied client-side off 2,000 rows.

    ``recaps_due`` is the number of rows on the /recaps/missing page the
    badge links to — it counts the SAME queryset the list resolver renders
    (``recaps.filed.missing_recap_events_queryset``), scoped by ``tenant_id``
    (None = every tenant, matching an unscoped ``qs``). It used to be its own
    Request-based tally and disagreed with the page: it never saw walk-in
    shifts (no request), missed a shift that ended earlier today, and
    counted requests whose event had not wrapped.

    ``done_30d`` is filed (submitted) recaps in the last 30 days — legacy +
    custom, empty clock-out shells excluded — not Request rows with a Done
    status. Torch-style programs stay APPROVED with filed recaps; counting
    Done-status requests under-reports to zero.

    ``distributor_ids`` holds the recap tallies to those distributors' events;
    ``qs`` is already narrowed by the caller (``scoped_requests``).
    """
    now = now or timezone.now()
    today = now.date()
    cutoff72 = now - timedelta(hours=72)
    horizon14 = now + timedelta(days=14)
    lookback30 = today - timedelta(days=30)
    done_q = _status_q(*DONE_SLUGS)
    approval_q = _status_q(*APPROVAL_SLUGS)
    upcoming_q = _status_q(*UPCOMING_SLUGS)

    own_events_q = event_distributor_q(distributor_ids) if distributor_ids else Q()
    own_recaps_q = recap_distributor_q(distributor_ids) if distributor_ids else Q()
    recaps_due = (
        0
        if skip_missing_recaps
        else missing_recap_events_queryset(
            now=now, lookback_days=30, tenant_id=tenant_id
        )
        .filter(own_events_q)
        .count()
    )

    req_ids = qs.values("pk")
    # Event.date window = program activity in the last 30 calendar days
    # (inclusive of shifts completed earlier today).
    event_in_window = Q(
        event__date__date__gte=lookback30, event__date__date__lte=today
    ) | Q(
        # Some events only carry start_time; fall back so they still count.
        event__date__isnull=True,
        event__start_time__date__gte=lookback30,
        event__start_time__date__lte=today,
    )
    not_deleted_req = Q(event__request_id__isnull=True) | Q(
        event__request__deleted_at__isnull=True
    )
    if tenant_id is not None:
        legacy_scope_q = Q(event__tenant_id=tenant_id) | Q(
            event__request_id__in=req_ids
        )
        custom_scope_q = (
            Q(tenant_id=tenant_id)
            | Q(event__tenant_id=tenant_id)
            | Q(event__request_id__in=req_ids)
        )
    else:
        legacy_scope_q = Q(event__request_id__in=req_ids) | Q(
            event__request_id__isnull=True
        )
        custom_scope_q = Q(event__request_id__in=req_ids) | Q(
            event__request_id__isnull=True
        )
    done_30d = (
        Recap.objects.filter(legacy_scope_q)
        .filter(not_deleted_req, own_recaps_q, archived_at__isnull=True)
        .filter(legacy_filed_q())
        .filter(event_in_window)
        .count()
        + CustomRecap.objects.filter(custom_scope_q)
        .filter(not_deleted_req, own_recaps_q, archived_at__isnull=True)
        .filter(custom_filed_q())
        .filter(event_in_window)
        .count()
    )

    agg = qs.aggregate(
        tracker=Count("pk", filter=~done_q),
        approvals=Count("pk", filter=approval_q),
        approvals_sla_breach=Count(
            "pk", filter=approval_q & Q(created_at__lte=cutoff72)
        ),
        upcoming=Count(
            "pk", filter=upcoming_q & Q(date__gt=now) & Q(date__lt=horizon14)
        ),
    )
    return SidebarRequestCountsData(
        tracker=int(agg["tracker"] or 0),
        approvals=int(agg["approvals"] or 0),
        approvals_sla_breach=int(agg["approvals_sla_breach"] or 0),
        upcoming=int(agg["upcoming"] or 0),
        done_30d=int(done_30d),
        recaps_due=recaps_due,
    )


@dataclass(frozen=True)
class AlertCandidate:
    id: str
    created_at: str
    updated_at: str
    status_slug: str


def list_alert_candidates(qs: QuerySet[Request], *, now=None) -> list[AlertCandidate]:
    """Rows the sidebar unread-alerts chip still keys off localStorage for."""
    now = now or timezone.now()
    cutoff48 = now - timedelta(hours=48)
    pending = qs.filter(_status_q("pending"), created_at__gte=cutoff48)
    reviewed = qs.filter(
        _status_q(*ALERT_REVIEW_SLUGS),
        updated_at__gte=cutoff48,
        updated_at__gt=F("created_at") + timedelta(seconds=5),
    )
    rows = list(
        (pending | reviewed)
        .select_related("status")
        .order_by("-updated_at")[:200]
    )
    out: list[AlertCandidate] = []
    for row in rows:
        slug = (row.status.slug or row.status.name or "") if row.status else ""
        out.append(
            AlertCandidate(
                id=to_base64("Request", row.pk),
                created_at=_serialize_dt(row.created_at, offset_minutes=0) or "",
                updated_at=_serialize_dt(row.updated_at, offset_minutes=0) or "",
                status_slug=slug.lower(),
            )
        )
    return out


def is_plottable_lat_lng(lat: float, lng: float) -> bool:
    return (
        lat == lat
        and lng == lng
        and not (lat == 0 and lng == 0)
        and -90 <= lat <= 90
        and -180 <= lng <= 180
    )


COVERAGE_SAMPLED = "sampled"
COVERAGE_REPEAT = "repeat"
COVERAGE_NEVER = "never_visited"


def coverage_class_for(visit_count: int) -> str:
    """Classify a roster account by distinct events with a filed recap."""
    if visit_count > 1:
        return COVERAGE_REPEAT
    if visit_count == 1:
        return COVERAGE_SAMPLED
    return COVERAGE_NEVER


@dataclass(frozen=True)
class AccountMapCoverageData:
    roster_total: int
    sampled: int
    repeat: int
    never_visited: int
    planned: int


def _filed_retailer_event_pairs_qs(
    model, filed_q, tenant_id: int | None, distributor_ids: list[int] | None = None
):
    """Distinct SQL (retailer_id, event_id) pairs for filed, non-archived recaps
    whose request was not deleted (the map leaves those pins out too)."""
    qs = model.objects.filter(
        filed_q,
        live_event_q(),
        archived_at__isnull=True,
        event_id__isnull=False,
    )
    if tenant_id is not None:
        qs = qs.filter(event__tenant_id=tenant_id)
    if distributor_ids:
        qs = qs.filter(recap_distributor_q(distributor_ids))
    return (
        qs.annotate(
            _resolved_retailer_id=Coalesce(
                "retailer_id",
                "event__retailer_id",
                "event__request__retailer_id",
            )
        )
        .filter(_resolved_retailer_id__isnull=False)
        .values("_resolved_retailer_id", "event_id")
        .distinct()
        .order_by()
    )


def _filed_request_event_pairs_qs(model, filed_q, tenant_id: int | None):
    """Distinct SQL (request_id, event_id) pairs for filed, non-archived recaps."""
    qs = model.objects.filter(
        filed_q,
        archived_at__isnull=True,
        event_id__isnull=False,
        event__request_id__isnull=False,
    )
    if tenant_id is not None:
        qs = qs.filter(event__tenant_id=tenant_id)
    return qs.values("event__request_id", "event_id").distinct().order_by()


def retailer_visit_counts(
    tenant_id: int | None = None, distributor_ids: list[int] | None = None
) -> dict[int, int]:
    """Distinct filed-recap events per roster Retailer id. Nothing estimated."""
    events_by_retailer: dict[int, set[int]] = {}
    for model, filed_q in (
        (Recap, legacy_filed_q()),
        (CustomRecap, custom_filed_q()),
    ):
        for row in _filed_retailer_event_pairs_qs(
            model, filed_q, tenant_id, distributor_ids
        ):
            rid = row["_resolved_retailer_id"]
            ev_id = row["event_id"]
            if rid and ev_id:
                events_by_retailer.setdefault(int(rid), set()).add(int(ev_id))
    return {rid: len(ids) for rid, ids in events_by_retailer.items()}


def request_visit_counts(tenant_id: int | None = None) -> dict[int, int]:
    counts: dict[int, set[int]] = {}
    for model, filed_q in (
        (Recap, legacy_filed_q()),
        (CustomRecap, custom_filed_q()),
    ):
        for row in _filed_request_event_pairs_qs(model, filed_q, tenant_id):
            req_id = row["event__request_id"]
            ev_id = row["event_id"]
            if req_id and ev_id:
                counts.setdefault(int(req_id), set()).add(int(ev_id))
    return {rid: len(ids) for rid, ids in counts.items()}


def planned_retailer_ids(
    tenant_id: int | None = None,
    *,
    now=None,
    distributor_ids: list[int] | None = None,
) -> set[int]:
    """Retailers with a future event/request — labelled Planned, never Sampled."""
    now = now or timezone.now()
    out: set[int] = set()
    events = Event.objects.filter(start_time__gte=now)
    requests = Request.objects.filter(deleted_at__isnull=True, date__gte=now).filter(
        _status_q("approved", "scheduled")
    )
    if tenant_id is not None:
        events = events.filter(tenant_id=tenant_id)
        requests = requests.filter(tenant_id=tenant_id)
    if distributor_ids:
        events = events.filter(event_distributor_q(distributor_ids))
        requests = requests.filter(distributor_id__in=distributor_ids)
    for rid in events.values_list("retailer_id", "request__retailer_id").distinct():
        out.update(int(v) for v in rid if v)
    for rid in (
        requests.filter(retailer_id__isnull=False)
        .values_list("retailer_id", flat=True)
        .distinct()
    ):
        out.add(int(rid))
    return out


def _compute_account_map_coverage_uncached(
    tenant_id: int | None = None,
    distributor_ids: list[int] | None = None,
) -> AccountMapCoverageData:
    roster = Retailer.objects.all()
    if tenant_id is not None:
        roster = roster.filter(tenant_id=tenant_id)
    if distributor_ids:
        # A distributor's accounts are the stores its own requests and events
        # name: a Retailer row itself has no distributor.
        roster = roster.filter(
            Q(pk__in=scoped_requests(tenant_id, distributor_ids).values("retailer_id"))
            | Q(
                pk__in=Event.objects.filter(
                    event_distributor_q(distributor_ids)
                ).values("retailer_id")
            )
        )
    roster_ids = list(roster.values_list("id", flat=True))
    if not roster_ids:
        return AccountMapCoverageData(
            roster_total=0,
            sampled=0,
            repeat=0,
            never_visited=0,
            planned=0,
        )
    visits = retailer_visit_counts(tenant_id, distributor_ids)
    planned = planned_retailer_ids(tenant_id, distributor_ids=distributor_ids)
    sampled = repeat = never = 0
    for rid in roster_ids:
        cls = coverage_class_for(visits.get(int(rid), 0))
        if cls == COVERAGE_REPEAT:
            repeat += 1
        elif cls == COVERAGE_SAMPLED:
            sampled += 1
        else:
            never += 1
    return AccountMapCoverageData(
        roster_total=len(roster_ids),
        sampled=sampled,
        repeat=repeat,
        never_visited=never,
        planned=sum(1 for rid in roster_ids if int(rid) in planned),
    )


def compute_account_map_coverage(
    tenant_id: int | None = None, distributor_ids: list[int] | None = None
) -> AccountMapCoverageData:
    """Roster-wide coverage counts for one tenant (all tenants when None), or
    for the accounts of ``distributor_ids``."""
    if tenant_id is None:
        return _compute_account_map_coverage_uncached(None)
    from recaps.report_cache import cached_tenant_report

    return cached_tenant_report(
        "accountMapCoverage",
        int(tenant_id),
        {
            "day": timezone.localdate().isoformat(),
            "distributors": distributor_ids or [],
        },
        lambda: _compute_account_map_coverage_uncached(
            int(tenant_id), distributor_ids
        ),
        deepcopy_result=False,
        domain="core_recaps",
    )


@dataclass(frozen=True)
class AccountMapPinData:
    id: str
    name: str
    address: str
    lat: float
    lng: float
    status_slug: str
    date: str | None
    retailer_name: str
    location_name: str
    state_code: str
    coverage_class: str = COVERAGE_NEVER
    visit_count: int = 0
    planned: bool = False
    # Rows with the same store_key are one physical store (one pin).
    store_key: str = ""
    # "request" = the request's own coordinates, "event" = its event's
    # coordinates, "geocoded" = looked up from the event's (or, failing that,
    # the request's own) address.
    location_source: str = "request"
    # Date of the store's newest filed visit (an event with a filed recap).
    last_visit_date: str | None = None
    channel: str = "retail"


LOCATION_REQUEST = "request"


def _has_coordinates_q() -> Q:
    return Q(coordinates__isnull=False) & ~Q(coordinates=[])


def _account_map_pin_queryset(qs: QuerySet[Request]) -> QuerySet[Request]:
    """Requests the map might draw: the request has coordinates of its own,
    or one of its events has a position (its own, or looked up from its
    address into ``EventMapPoint``)."""
    event_position = Event.objects.filter(request_id=OuterRef("pk")).filter(
        _has_coordinates_q() | Q(map_point__status="ok")
    )
    from events.models import RequestMapPoint

    # Failing both: the request's own address, looked up by geocode_account_map.
    own_address_position = RequestMapPoint.objects.filter(
        request_id=OuterRef("pk"), status=RequestMapPoint.STATUS_OK
    )
    return qs.filter(
        _has_coordinates_q()
        | Exists(event_position)
        | Exists(own_address_position)
    )


_GENERIC_PIN_LABELS = frozenset(
    {
        "visit",
        "demo",
        "shift",
        "sampling",
        "retail sampling",
        "walk-up",
        "walk up",
        "walkup",
        "event",
        "activation",
    }
)


def _infer_tenant_id(qs: QuerySet[Request], explicit: int | None = None) -> int | None:
    if explicit is not None:
        return explicit
    marked = getattr(qs, "_spark_tenant_id", None)
    if marked is not None:
        return int(marked)
    try:
        for child in getattr(getattr(getattr(qs, "query", None), "where", None), "children", ()):
            lhs = getattr(child, "lhs", None)
            target = getattr(lhs, "target", None)
            col = getattr(target, "column", None)
            lookup = getattr(child, "lookup_name", None)
            if col == "tenant_id" and lookup == "exact":
                rhs = getattr(child, "rhs", None)
                if rhs is not None:
                    return int(rhs)
    except Exception:  # noqa: BLE001
        pass
    return None


def _placed_requestless_filed_events_qs(
    tenant_id: int | None, distributor_ids: list[int] | None = None
):
    has_filed = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"), archived_at__isnull=True
        ).filter(legacy_filed_q())
    ) | Exists(
        CustomRecap.objects.filter(
            event_id=OuterRef("pk"), archived_at__isnull=True
        ).filter(custom_filed_q())
    )
    qs = (
        Event.objects.filter(request_id__isnull=True)
        .exclude(co_activation_host__request__deleted_at__isnull=False)
        .filter(has_filed)
        .filter(_has_coordinates_q() | Q(map_point__status="ok"))
    )
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    if distributor_ids:
        qs = qs.filter(event_distributor_q(distributor_ids))
    return qs


def _extra_event_pin_candidates(
    qs: QuerySet[Request],
    *,
    tenant_id: int | None,
    stores=None,
    distributor_ids: list[int] | None = None,
) -> list[tuple]:
    """Return ``[(ev, skey, lat, lng, source, res_name, res_addr, recap_meta), ...]``
    for placed request-less filed-recap Events that do not duplicate an already-placed
    ``s<pk>`` Request store (one representative Event per ``e<pk>`` store)."""
    from events.account_stores import build_store_index
    from events.map_points import event_map_point_details
    from events.market import parse_address_geo
    from events.us_state_bounds import point_matches_expected_state, trusted_account_map_point

    events = list(
        _placed_requestless_filed_events_qs(tenant_id, distributor_ids)
        .select_related(
            "retailer",
            "retailer__location",
            "retailer__location__state",
            "location",
            "state",
            "event_type",
            "custom_recap_template",
        )
        .only(
            "id",
            "tenant_id",
            "retailer_id",
            "name",
            "address",
            "coordinates",
            "date",
            "start_time",
            "retailer__name",
            "retailer__location__name",
            "retailer__location__state__code",
            "location__name",
            "state__code",
            "event_type__name",
            "custom_recap_template__name",
        )
        .order_by("-date", "-start_time", "-id")
    )
    if not events:
        return []

    if stores is None:
        stores = build_store_index(tenant_id, distributor_ids=distributor_ids)

    placed_req_stores = {
        stores.store_for_request(int(rpk))
        for rpk in _account_map_pin_queryset(qs).values_list("pk", flat=True)
    }

    ev_ids = [int(ev.pk) for ev in events]
    ev_details = event_map_point_details(events)

    recap_meta: dict[int, tuple[str, str, str]] = {}
    for ev_id, r_name, loc_name, st_code in (
        CustomRecap.objects.filter(
            custom_filed_q(), event_id__in=ev_ids, archived_at__isnull=True
        )
        .values_list("event_id", "retailer__name", "location__name", "state__code")
        .order_by("event_id", "-approved", "-submitted_at", "-id")
    ):
        eid = int(ev_id)
        if eid not in recap_meta:
            recap_meta[eid] = (r_name or "", loc_name or "", st_code or "")
    missing_meta = [eid for eid in ev_ids if eid not in recap_meta]
    if missing_meta:
        for ev_id, r_name, loc_name, st_code in (
            Recap.objects.filter(
                legacy_filed_q(), event_id__in=missing_meta, archived_at__isnull=True
            )
            .values_list("event_id", "retailer__name", "location__name", "state__code")
            .order_by("event_id", "-approved", "-submited_at", "-id")
        ):
            eid = int(ev_id)
            if eid not in recap_meta:
                recap_meta[eid] = (r_name or "", loc_name or "", st_code or "")

    best_by_store: dict[str, tuple] = {}
    for ev in events:
        skey = stores.by_event.get(int(ev.pk))
        if not skey:
            continue
        if skey in placed_req_stores:
            continue
        r_name, r_loc, r_st = recap_meta.get(int(ev.pk), ("", "", ""))
        ev_state = getattr(getattr(ev, "state", None), "code", None)
        ret = getattr(ev, "retailer", None)
        ret_loc_state = getattr(getattr(ret, "location", None), "state", None)
        raw_geo = parse_address_geo(ev.address) if ev.address else None
        eff_state = (
            r_st
            or ev_state
            or (ret_loc_state.code if ret_loc_state else "")
            or (raw_geo.state_code if raw_geo else "")
            or ""
        ).upper()

        own = trusted_account_map_point(ev, state_code=eff_state)
        detail = ev_details.get(int(ev.pk))
        if own is not None:
            lat, lng = own
            source = "event"
            res_name = detail.resolved_name if detail else ""
            res_addr = detail.resolved_address if detail else ""
        elif detail is not None and point_matches_expected_state(
            detail.lat,
            detail.lng,
            expected_state=eff_state,
            raw_address=ev.address,
            resolved_address=detail.resolved_address,
        ):
            lat, lng = detail.lat, detail.lng
            source = detail.source
            res_name = detail.resolved_name
            res_addr = detail.resolved_address
        else:
            continue
        if not is_plottable_lat_lng(lat, lng):
            continue
        if skey not in best_by_store:
            best_by_store[skey] = (
                ev,
                skey,
                lat,
                lng,
                source,
                res_name,
                res_addr,
                (r_name, r_loc, r_st),
            )
    return list(best_by_store.values())


def count_account_map_pins(
    qs: QuerySet[Request],
    *,
    tenant_id: int | None = None,
    distributor_ids: list[int] | None = None,
) -> int:
    """How many pin rows exist before the 2,000-row page cap."""
    base_count = _account_map_pin_queryset(qs).count()
    eff_tenant = _infer_tenant_id(qs, tenant_id)
    if not _placed_requestless_filed_events_qs(eff_tenant, distributor_ids).exists():
        return base_count
    extra = _extra_event_pin_candidates(
        qs, tenant_id=eff_tenant, distributor_ids=distributor_ids
    )
    return base_count + len(extra)


def _event_position_details(request_ids: list[int]) -> dict[int, object]:
    """``{request_id: MapPointDetail}`` from each request's events.

    An event's own coordinates win over a looked-up point; among equals the
    oldest event wins, so a pin does not move between loads. Cross-state
    mismatched coordinates are ignored so poisoned venue-autocomplete points
    cannot pull an Account Map pin into another state. Two queries for the
    whole page.
    """
    from events.map_points import SOURCE_EVENT, MapPointDetail, event_map_point_details
    from events.us_state_bounds import point_matches_expected_state

    if not request_ids:
        return {}
    events = list(
        Event.objects.filter(request_id__in=request_ids)
        .select_related(
            "state",
            "location__state",
            "request__state",
            "request__location__state",
        )
        .only(
            "id",
            "request_id",
            "coordinates",
            "address",
            "state__code",
            "location__state__code",
            "request__state__code",
            "request__location__state__code",
        )
        .order_by("id")
    )
    points = event_map_point_details(events)
    out: dict[int, MapPointDetail] = {}
    for event in events:
        detail = points.get(event.id)
        if detail is None:
            continue
        req = getattr(event, "request", None)
        ev_state = (
            getattr(getattr(event, "state", None), "code", None)
            or getattr(getattr(getattr(event, "location", None), "state", None), "code", None)
            or getattr(getattr(req, "state", None), "code", None)
            or getattr(getattr(getattr(req, "location", None), "state", None), "code", None)
            or ""
        )
        if not point_matches_expected_state(
            detail.lat,
            detail.lng,
            expected_state=ev_state,
            raw_address=event.address,
            resolved_address=detail.resolved_address,
        ):
            continue
        held = out.get(event.request_id)
        if held is None or (held.source != SOURCE_EVENT and detail.source == SOURCE_EVENT):
            out[event.request_id] = detail
    return out


def _event_positions(request_ids: list[int]) -> dict[int, tuple[float, float, str]]:
    """``{request_id: (lat, lng, source)}`` from each request's events."""
    return {
        rid: (detail.lat, detail.lng, detail.source)
        for rid, detail in _event_position_details(request_ids).items()
    }


def _request_state_code(row) -> str:
    st = getattr(row, "state", None)
    if st and getattr(st, "code", None):
        return str(st.code).strip().upper()
    loc = getattr(row, "location", None)
    if loc and getattr(getattr(loc, "state", None), "code", None):
        return str(loc.state.code).strip().upper()
    ret = getattr(row, "retailer", None)
    ret_loc = getattr(ret, "location", None) if ret else None
    if ret_loc and getattr(getattr(ret_loc, "state", None), "code", None):
        return str(ret_loc.state.code).strip().upper()
    return ""


def list_account_map_pins(
    qs: QuerySet[Request],
    *,
    limit: int = ACCOUNT_MAP_CAP,
    offset: int = 0,
    tenant_id: int | None = None,
    distributor_ids: list[int] | None = None,
) -> list[AccountMapPinData]:
    """Lat/lng + label fields for Account Map. No products / shifts / recaps.

    ``limit`` stays at the 2,000 cap. ``offset`` is the next page so the
    client can load the rest instead of pretending the first page is the map.

    Visit counts and "planned" are per physical STORE (``store_key``), not per
    Retailer row: see :mod:`events.account_stores`.

    ``distributor_ids`` holds the event pins and the tallies to those
    distributors; ``qs`` is already narrowed by the caller.
    """
    from datetime import datetime as _dt
    from datetime import timezone as _dt_tz

    from events.account_stores import build_store_index
    from events.map_points import (
        SOURCE_GEOCODED,
        is_lookup_worthy,
        request_map_point_details,
    )
    from events.market import parse_address_geo, tidy_city
    from events.retailer_aliases import (
        accepted_alias_map,
        accepted_alias_maps,
        resolve_store_name,
    )
    from events.store_labels import clean_store_label, is_date_only
    from events.us_state_bounds import (
        point_matches_expected_state,
        trusted_account_map_point,
    )
    from recaps.recap_types import map_pin_channel_for_type_name

    start = max(0, offset)
    eff_tenant = _infer_tenant_id(qs, tenant_id)
    has_requestless = _placed_requestless_filed_events_qs(
        eff_tenant, distributor_ids
    ).exists()

    stores = None
    extra_events: list[tuple] = []
    if has_requestless:
        stores = build_store_index(eff_tenant, distributor_ids=distributor_ids)
        extra_events = _extra_event_pin_candidates(
            qs, tenant_id=eff_tenant, stores=stores, distributor_ids=distributor_ids
        )

    if not extra_events:
        rows = list(
            _account_map_pin_queryset(qs)
            .select_related(
                "status",
                "request_type",
                "retailer",
                "retailer__location",
                "retailer__location__state",
                "location",
                "location__state",
                "state",
            )
            .order_by("-date", "-pk")[start : start + limit]
        )
        page_items: list[tuple[str, object]] = [("req", r) for r in rows]
        if not page_items:
            return []
    else:
        epoch = _dt(1970, 1, 1, tzinfo=_dt_tz.utc)

        def _dt_key(val) -> _dt:
            if val is None:
                return epoch
            if not isinstance(val, _dt):
                return _dt(val.year, val.month, val.day, tzinfo=_dt_tz.utc)
            if timezone.is_naive(val):
                return timezone.make_aware(val, _dt_tz.utc)
            return val

        req_keys = list(
            _account_map_pin_queryset(qs)
            .order_by("-date", "-pk")
            .values_list("pk", "date")
        )
        merged: list[tuple[tuple, str, object]] = [
            ((_dt_key(r_date), 1, int(r_pk)), "req", int(r_pk))
            for r_pk, r_date in req_keys
        ]
        for item in extra_events:
            ev = item[0]
            merged.append(
                ((_dt_key(ev.date or ev.start_time), 0, int(ev.pk)), "ev", item)
            )
        merged.sort(key=lambda t: t[0], reverse=True)
        sliced = merged[start : start + limit]
        if not sliced:
            return []
        req_ids_needed = [val for _sk, kind, val in sliced if kind == "req"]
        req_by_id = (
            {
                r.pk: r
                for r in _account_map_pin_queryset(qs)
                .filter(pk__in=req_ids_needed)
                .select_related(
                    "status",
                    "request_type",
                    "retailer",
                    "retailer__location",
                    "retailer__location__state",
                    "location",
                    "location__state",
                    "state",
                )
            }
            if req_ids_needed
            else {}
        )
        page_items = []
        for _sk, kind, val in sliced:
            if kind == "req":
                req_obj = req_by_id.get(val)
                if req_obj is not None:
                    page_items.append(("req", req_obj))
            else:
                page_items.append(("ev", val))
        rows = [obj for kind, obj in page_items if kind == "req"]

    if stores is None:
        stores = build_store_index(eff_tenant, distributor_ids=distributor_ids)

    alias_maps = (
        {eff_tenant: accepted_alias_map(eff_tenant)}
        if eff_tenant is not None
        else accepted_alias_maps()
    )
    unplaced_rows = [
        row
        for row in rows
        if trusted_account_map_point(row, state_code=_request_state_code(row)) is None
    ]
    from_events = _event_position_details([row.pk for row in unplaced_rows])
    from_request_address = request_map_point_details(
        [row for row in unplaced_rows if row.pk not in from_events]
    )
    pins: list[AccountMapPinData] = []
    for kind, obj in page_items:
        if kind == "req":
            row = obj
            req_state = _request_state_code(row)
            own = trusted_account_map_point(row, state_code=req_state)
            resolved_name = ""
            resolved_address = ""
            if own is not None:
                lat, lng, source = own[0], own[1], LOCATION_REQUEST
            elif row.pk in from_events:
                ev_detail = from_events[row.pk]
                lat, lng, source = ev_detail.lat, ev_detail.lng, ev_detail.source
                resolved_name = ev_detail.resolved_name
                resolved_address = ev_detail.resolved_address
            elif row.pk in from_request_address:
                rmp = from_request_address[row.pk]
                if point_matches_expected_state(
                    rmp.lat,
                    rmp.lng,
                    expected_state=req_state,
                    raw_address=row.address,
                    resolved_address=rmp.resolved_address,
                ):
                    lat, lng = rmp.lat, rmp.lng
                    source = SOURCE_GEOCODED
                    resolved_name = rmp.resolved_name
                    resolved_address = rmp.resolved_address
                else:
                    continue
            else:
                continue
            if not is_plottable_lat_lng(lat, lng):
                continue
            status = row.status
            slug = ((status.slug or status.name) if status else "") or ""
            retailer = row.retailer
            loc = (retailer.location if retailer else None) or row.location
            state = (loc.state if loc else None) or row.state
            aliases = alias_maps.get(row.tenant_id)
            retailer_label = clean_store_label(
                (resolve_store_name(retailer.name, aliases) if retailer else "") or ""
            )
            if is_date_only(retailer_label):
                retailer_label = ""
            request_label = clean_store_label(row.name)
            if is_date_only(request_label):
                request_label = ""
            res_label = clean_store_label(
                resolve_store_name(resolved_name, aliases) if resolved_name else ""
            )
            if is_date_only(res_label):
                res_label = ""
            effective_address = (
                (row.address or "").strip()
                if is_lookup_worthy(row.address)
                else (resolved_address or row.address or "").strip()
            )
            street = effective_address.split(",")[0].strip()
            if retailer_label:
                name = retailer_label
            elif request_label and request_label.casefold() not in _GENERIC_PIN_LABELS:
                name = request_label
            elif res_label:
                name = res_label
            elif request_label:
                name = request_label
            else:
                name = street or "—"
            geo = parse_address_geo(effective_address) if effective_address else None
            location_name = tidy_city(
                (loc.name if loc else None) or (geo.city if geo else "")
            )
            state_code = (
                (state.code if state else None) or (geo.state_code if geo else "") or ""
            )
            store_key = stores.store_for_request(row.pk)
            visit_count = stores.visit_count(store_key)
            pin_channel = map_pin_channel_for_type_name(
                getattr(getattr(row, "request_type", None), "name", None),
                row.name,
            )
            pins.append(
                AccountMapPinData(
                    id=to_base64("Request", row.pk),
                    name=name,
                    address=effective_address,
                    lat=lat,
                    lng=lng,
                    status_slug=slug.lower(),
                    date=_serialize_dt(row.date, offset_minutes=0),
                    retailer_name=retailer_label,
                    location_name=location_name,
                    state_code=state_code.upper(),
                    coverage_class=coverage_class_for(visit_count),
                    visit_count=visit_count,
                    planned=stores.is_planned(store_key),
                    store_key=store_key,
                    location_source=source,
                    last_visit_date=_serialize_dt(
                        stores.last_visit(store_key), offset_minutes=0
                    ),
                    channel=pin_channel,
                )
            )
        else:
            ev, skey, lat, lng, source, resolved_name, resolved_address, (r_name, r_loc, r_st) = obj
            retailer = ev.retailer
            loc = (retailer.location if retailer else None) or ev.location
            state = (loc.state if loc else None) or ev.state
            aliases = alias_maps.get(ev.tenant_id)
            raw_ret_name = r_name or (retailer.name if retailer else "") or ""
            retailer_label = clean_store_label(
                resolve_store_name(raw_ret_name, aliases) if raw_ret_name else ""
            )
            if is_date_only(retailer_label):
                retailer_label = ""
            res_label = clean_store_label(
                resolve_store_name(resolved_name, aliases) if resolved_name else ""
            )
            if is_date_only(res_label):
                res_label = ""
            ev_label = clean_store_label(ev.name)
            if is_date_only(ev_label):
                ev_label = ""
            effective_address = (
                (ev.address or "").strip()
                if is_lookup_worthy(ev.address)
                else (resolved_address or ev.address or "").strip()
            )
            street = effective_address.split(",")[0].strip()
            if retailer_label:
                name = retailer_label
            elif res_label:
                name = res_label
            elif ev_label and ev_label.casefold() not in _GENERIC_PIN_LABELS:
                name = ev_label
            else:
                name = ev_label or street or "—"
            geo = parse_address_geo(effective_address) if effective_address else None
            location_name = tidy_city(
                (loc.name if loc else None) or r_loc or (geo.city if geo else "")
            )
            state_code = (
                (state.code if state else None)
                or r_st
                or (geo.state_code if geo else "")
                or ""
            )
            visit_count = stores.visit_count(skey)
            ev_channel = map_pin_channel_for_type_name(
                getattr(getattr(ev, "event_type", None), "name", None),
                getattr(getattr(ev, "custom_recap_template", None), "name", None),
                ev.name,
            )
            pins.append(
                AccountMapPinData(
                    id=to_base64("Event", ev.pk),
                    name=name,
                    address=effective_address,
                    lat=lat,
                    lng=lng,
                    status_slug="completed",
                    date=_serialize_dt(ev.date or ev.start_time, offset_minutes=0),
                    retailer_name=retailer_label or res_label,
                    location_name=location_name,
                    state_code=state_code.upper(),
                    coverage_class=coverage_class_for(visit_count),
                    visit_count=visit_count,
                    planned=stores.is_planned(skey),
                    store_key=skey,
                    location_source=source,
                    last_visit_date=_serialize_dt(
                        stores.last_visit(skey), offset_minutes=0
                    ),
                    channel=ev_channel,
                )
            )
    return pins


@dataclass(frozen=True)
class TrackerStatusBucketData:
    slug: str
    count: int


@dataclass(frozen=True)
class TrackerStatusCountsData:
    """Master Tracker status chips + market dropdown without downloading rows."""

    total: int
    buckets: list[TrackerStatusBucketData]
    market_codes: list[str]


def compute_tracker_status_counts(
    qs: QuerySet[Request],
    *,
    market_qs: QuerySet[Request] | None = None,
) -> TrackerStatusCountsData:
    """Aggregate status slug counts (+ optional market codes) for the tracker.

    `qs` should already have tenant + refine filters applied, but NOT a
    status chip filter — chips need every bucket. `market_qs` defaults to
    `qs` and should omit `state_code` so the Market dropdown stays full.
    """
    # Clear any inherited ORDER BY before GROUP BY / DISTINCT: Django adds
    # order_by columns to SQL GROUP BY, which would otherwise split each
    # status into one count=1 bucket per request row.
    base_qs = qs.order_by()
    total = base_qs.count()
    rows = (
        base_qs.values("status__slug", "status__name")
        .annotate(c=Count("pk", distinct=True))
        .order_by()
    )
    merged: dict[str, int] = {}
    for row in rows:
        count = int(row["c"] or 0)
        if count <= 0:
            continue
        slug = (
            (row["status__slug"] or row["status__name"] or "unknown").strip().lower()
            or "unknown"
        )
        merged[slug] = merged.get(slug, 0) + count

    buckets = [
        TrackerStatusBucketData(slug=slug, count=count)
        for slug, count in merged.items()
    ]
    buckets.sort(key=lambda b: (-b.count, b.slug))

    source = (market_qs if market_qs is not None else qs).order_by()
    raw_codes = (
        source.annotate(
            market_code=Coalesce(
                "state__code",
                "location__state__code",
            )
        )
        .exclude(market_code__isnull=True)
        .exclude(market_code="")
        .values_list("market_code", flat=True)
        .distinct()
    )
    market_codes = sorted({(c or "").strip().upper() for c in raw_codes if c})
    return TrackerStatusCountsData(
        total=total,
        buckets=buckets,
        market_codes=market_codes,
    )
