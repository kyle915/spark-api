"""Live "on the clock" board — today's shifts and who's actually working.

`liveShiftBoard(date?, tenantId?)` returns the day's shifts (default today) for
the admin's tenant(s), each assigned BA tagged with a live clock status so the
web board can render green (on the clock) / blue (done) / red (no-show) / amber
(not clocked in yet) at a glance. The read-side companion to the no-show radar:
the radar pushes/emails; this is the screen you keep open during the day.

Status is clock-centric (that's what the board is about): a BA with a
clock_in/clock_out Attendance is on/off the clock; one with none is placed by
time — upcoming, awaiting (started, still in grace), no_show (past grace, shift
still running), or missed (shift over, never showed).
"""
from __future__ import annotations

from datetime import date as _date, timedelta

import strawberry
from asgiref.sync import sync_to_async

from events.models import Event
from utils.graphql.permissions import IsClientOrSparkAdmin
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.territory import (
    event_chains_q,
    event_states_q,
    recap_chains_q,
    recap_states_q,
)
from events.staffing_board import _accessible_tenants, _iso, _venue_local

# Minutes after start with no clock-in before a BA counts as a no-show
# (matches send_no_show_alerts' default threshold).
NO_SHOW_GRACE_MIN = 45

# settings.TIME_ZONE is UTC, so timezone.localdate() rolls over to tomorrow at
# 5pm Pacific — a "who's working right now" board that silently swapped to
# tomorrow's shifts every afternoon. "Today" here is the ops calendar day, the
# same basis email_daily_checkin_hours uses for its nightly digest.
OPS_TZ = "America/Los_Angeles"

# How far back to look for a still-open punch. Matches
# checkin_web.OPEN_SHIFT_RESUME_HOURS: past this, treat it as a BA who forgot
# to clock out rather than someone still on the floor.
OPEN_SHIFT_LOOKBACK_HOURS = 18


def _ops_today() -> _date:
    """Today's calendar date in the ops timezone (NOT the UTC date)."""
    from zoneinfo import ZoneInfo

    from django.utils import timezone

    return timezone.now().astimezone(ZoneInfo(OPS_TZ)).date()


def _open_shift_event_ids(now) -> set[int]:
    """Event ids where at least one BA is currently punched in.

    "Currently" = their most recent punch in the lookback window is a
    clock_in. Deliberately not tenant-scoped — the caller ORs these into a
    queryset that already carries the tenant filter.
    """
    from ambassadors.models import Attendance

    since = now - timedelta(hours=OPEN_SHIFT_LOOKBACK_HOURS)
    rows = (
        Attendance.objects.filter(
            clock_time__gte=since,
            source__name__in=["clock_in", "clock_out"],
        )
        .values_list("event_id", "ambassador_id", "source__name")
        .order_by("clock_time", "id")
    )
    latest: dict[tuple, str] = {}
    for ev_id, amb_id, src in rows:
        if ev_id is None:
            continue
        latest[(ev_id, amb_id)] = src  # time-ordered: last write wins
    return {ev_id for (ev_id, _amb), src in latest.items() if src == "clock_in"}


def _latest_locations(event_ids) -> dict[tuple[int, int], dict]:
    """{(event_id, ambassador_id): {lat, lng, at, source, accuracy}} — the
    freshest GPS fix per BA per shift.

    Primary source is LocationPing (written by both the mobile tracker and
    the web check-in flow). Falls back to the coordinates stamped on the BA's
    most recent clock punch, so a browser BA who granted location once at
    clock-in still gets a pin even though no ping loop is running.
    """
    from ambassadors.models import Attendance, LocationPing

    if not event_ids:
        return {}

    ids = list(event_ids)
    out: dict[tuple[int, int], dict] = {}

    # Clock punches first (the weaker source), so live pings overwrite them.
    punches = (
        Attendance.objects.filter(
            event_id__in=ids,
            source__name__in=["clock_in", "clock_out"],
            coordinates__isnull=False,
        )
        .values_list(
            "event_id", "ambassador_id", "coordinates", "clock_time", "source__name"
        )
        .order_by("clock_time", "id")
    )
    for ev_id, amb_id, coords, when, src in punches:
        # ArrayField(size=2) stored as [lat, lng]; [] means "no fix".
        if amb_id is None or not coords or len(coords) < 2:
            continue
        try:
            lat, lng = float(coords[0]), float(coords[1])
        except (TypeError, ValueError):
            continue
        if lat == 0.0 and lng == 0.0:
            continue
        # Time-ordered, so the last write per key wins.
        out[(ev_id, amb_id)] = {
            "lat": lat,
            "lng": lng,
            "at": when,
            "source": src,
            "accuracy": None,
        }

    # DISTINCT ON gives us the newest ping per (event, BA) in one round trip
    # instead of dragging back every 2-minute reading for the whole day.
    pings = (
        LocationPing.objects.filter(event_id__in=ids)
        .order_by("event_id", "ambassador_id", "-recorded_at")
        .distinct("event_id", "ambassador_id")
        .values_list(
            "event_id",
            "ambassador_id",
            "lat",
            "lng",
            "recorded_at",
            "source",
            "accuracy_meters",
        )
    )
    for ev_id, amb_id, lat, lng, when, src, acc in pings:
        if amb_id is None or lat is None or lng is None:
            continue
        prev = out.get((ev_id, amb_id))
        # Only let a ping win if it's genuinely newer than the punch we have.
        if prev and prev["at"] and when and when < prev["at"]:
            continue
        out[(ev_id, amb_id)] = {
            "lat": float(lat),
            "lng": float(lng),
            "at": when,
            "source": src,
            "accuracy": acc,
        }

    return out


def _last_clock_in_taps(event_ids) -> dict:
    """event id → when Clock in was last pressed on the check-in page."""
    from django.db.models import Max

    from recaps.models import CheckinFieldIssue

    if not event_ids:
        return {}
    try:
        rows = (
            CheckinFieldIssue.objects.filter(
                kind="punch_tapped",
                event_id__in=event_ids,
                detail__startswith="clock in",
            )
            .values("event_id")
            .annotate(last=Max("created_at"))
        )
        return {row["event_id"]: row["last"] for row in rows}
    except Exception:  # noqa: BLE001 — evidence is a nicety, never a blocker
        return {}


@strawberry.type
class LiveBoardBA:
    ambassador_uuid: str
    name: str
    # upcoming | awaiting | clocked_in | clocked_out | no_show | missed
    status: str
    clock_in_at: str | None = None
    clock_out_at: str | None = None
    # Worked hours so far (clock pair) or None while still open / never clocked.
    worked_hours: float | None = None
    # Last known GPS fix for this BA on this shift — the freshest LocationPing,
    # falling back to the coordinates stamped on their clock punch. Null when
    # they denied location or the browser never got a fix; the board still
    # shows them, just without a pin.
    lat: float | None = None
    lng: float | None = None
    location_at: str | None = None
    # foreground | background | clock_in | clock_out | punch
    location_source: str | None = None
    accuracy_meters: float | None = None
    # True when this BA reached the shift through a walk-up / standing
    # check-in link and their booking is still unapproved. They are working
    # (that's why they're on this board) but their hours don't count until a
    # recap is approved — see approve_booking_for_recap.
    pending_approval: bool = False
    # When this booking was made — for a walk-up, the moment they entered
    # their details on the check-in page. With no clock_in_at, this is how
    # the dashboard spots "registered, never clocked in".
    registered_at: str | None = None
    # "admin" (booked by staff) or "walkup" (self-registered from a link).
    booking_source: str | None = None
    # BA cell phone for 1-click SMS / Call on the admin Live Board (never sent to clients).
    phone: str | None = None
    brand_certified: bool = False
    cert_status: str = "not_required"


@strawberry.type
class LiveBoardShift:
    event_uuid: str
    event_name: str
    brand_name: str
    date: str | None = None
    # The shift's calendar day AT THE VENUE ("2026-11-16"). `date` is a UTC
    # instant whose first ten characters are the UTC day — an evening shift
    # out west reads as tomorrow there.
    local_date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    # The same instants as wall-clock time at the venue ("2026-11-14T16:00:00",
    # no zone), so a board shows 4 PM for a 4 PM shift whoever is looking.
    # Null when the event has no time zone to convert with.
    start_local: str | None = None
    end_local: str | None = None
    address: str | None = None
    store: str | None = None
    request_uuid: str | None = None
    assigned: list[LiveBoardBA] = strawberry.field(default_factory=list)
    # Rollups for the shift card header.
    on_clock: int = 0
    no_shows: int = 0
    # How many of `assigned` are walk-ups still awaiting recap approval.
    pending_approval: int = 0
    # The last time someone on this shift pressed Clock in on the check-in
    # page, whether or not the punch was saved. Null when nobody has.
    last_clock_in_tap_at: str | None = None
    # Where the EVENT is, so the map can pin a shift nobody has clocked into
    # yet (the per-BA lat/lng above are where each person's phone last was).
    # "event" = the event's own coordinates; "geocoded" = looked up from the
    # address (EventMapPoint). All three null when neither exists.
    lat: float | None = None
    lng: float | None = None
    location_source: str | None = None
    # Event walk-up or standing tenant check-in code so ops can copy `/checkin/<code>` in 1 click.
    checkin_code: str | None = None


@strawberry.type
class SheetShiftRow:
    """One staffed row of a staffing sheet, beside what Spark has booked."""

    uuid: strawberry.ID
    day: str
    start_text: str
    end_text: str
    store_name: str
    address: str
    ba_name: str
    brand_name: str
    source_label: str
    sheet_url: str
    # "matched" | "no_event" | "ambiguous"
    match: str
    event_uuid: str | None
    # Everyone Spark has booked on the matched event.
    booked_names: list[str]
    # True when the sheet's ambassador is booked on the matched event;
    # None when there is no single matched event to compare against.
    agrees: bool | None
    synced_at: str


@strawberry.type
class ClientLiveActivation:
    """Client-safe summary of one activation happening today (zero BA PII)."""

    event_uuid: str
    store: str
    retailer_name: str | None = None
    city: str | None = None
    state: str | None = None
    start_local: str | None = None
    end_local: str | None = None
    clock_in_local: str | None = None
    # "on_floor" | "starting_soon" | "wrapped"
    status: str = "starting_soon"


@strawberry.type
class ClientLivePhoto:
    """Client-safe approved field photo (no paperwork, no BA PII)."""

    id: str
    url: str
    store: str
    state: str
    category: str
    event_date: str


@strawberry.type
class ClientLiveSummary:
    """Tenant-scoped live weekend/today summary for brand client users."""

    date: str
    total_today: int
    on_floor_count: int
    starting_soon_count: int
    wrapped_count: int
    states: list[str]
    activations: list[ClientLiveActivation]
    photos: list[ClientLivePhoto]


@strawberry.type
class LiveBoardQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def client_live_token(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> str:
        """Mint a signed share token for a tenant's public client-live page.
        The web builds the shareable URL as `<origin>/live/<token>`. Admin
        can only mint for a tenant they can access."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        try:
            tid = resolve_id_to_int(tenant_id)
        except Exception:  # noqa: BLE001
            raise ValueError("Invalid tenant id.")
        if not is_admin and tid not in (allowed or set()):
            raise ValueError("Not allowed for this tenant.")
        from events.client_live_tokens import make_client_live_token

        return await sync_to_async(make_client_live_token)(tid)

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def sheet_shifts(
        self,
        info: strawberry.Info,
        date: str | None = None,
        tenant_id: strawberry.ID | None = None,
    ) -> list[SheetShiftRow]:
        """Who the staffing sheets have on each shift for `date` (default
        today), beside Spark's bookings. Ignite staff only — brand users get
        an empty list. Read-only: nothing is booked from a sheet."""
        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        if not is_admin:
            return []
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            from events.models import SheetShift
            from events.sheet_staffing import name_key

            try:
                day = _date.fromisoformat(str(date)) if date else _ops_today()
            except (TypeError, ValueError):
                day = _ops_today()
            qs = (
                SheetShift.objects.filter(day=day)
                .select_related("tenant", "event")
                .prefetch_related("event__ambassadors_events__ambassador__user")
                .order_by("tenant__name", "store_name", "row_number")
            )
            if resolved_tid is not None:
                qs = qs.filter(tenant_id=resolved_tid)
            rows = []
            for shift in qs[:400]:
                booked: list[str] = []
                if shift.event_id:
                    for ae in shift.event.ambassadors_events.all():
                        u = getattr(ae.ambassador, "user", None)
                        full = (
                            f"{getattr(u, 'first_name', '') or ''} "
                            f"{getattr(u, 'last_name', '') or ''}"
                        ).strip()
                        if full:
                            booked.append(full)
                agrees = None
                if shift.event_id:
                    want = name_key(shift.ba_name)
                    agrees = any(name_key(n) == want for n in booked)
                rows.append(
                    SheetShiftRow(
                        uuid=strawberry.ID(str(shift.uuid)),
                        day=shift.day.isoformat(),
                        start_text=shift.start_text,
                        end_text=shift.end_text,
                        store_name=shift.store_name,
                        address=shift.address,
                        ba_name=shift.ba_name,
                        brand_name=shift.tenant.name or "",
                        source_label=shift.source_label,
                        sheet_url=(
                            "https://docs.google.com/spreadsheets/d/"
                            f"{shift.sheet_id}/edit#gid={shift.tab_gid}"
                            f"&range=A{shift.row_number}"
                        ),
                        match=shift.match,
                        event_uuid=str(shift.event.uuid) if shift.event_id else None,
                        booked_names=booked,
                        agrees=agrees,
                        synced_at=shift.synced_at.isoformat(),
                    )
                )
            return rows

        return await sync_to_async(_go)()

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def live_shift_board(
        self,
        info: strawberry.Info,
        date: str | None = None,
        tenant_id: strawberry.ID | None = None,
    ) -> list[LiveBoardShift]:
        """Today's (or `date`'s) shifts with each BA's live clock status.
        Ignite staff only — brand users receive an empty list (use
        ``clientLiveActivations`` for the PII-free client live summary)."""
        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        if not is_admin:
            return []
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            from django.db.models import Q
            from django.utils import timezone
            from ambassadors.attendance_hours import clock_facts, worked_hours
            from events.map_points import event_map_points
            from events.venue_day import event_ids_on_venue_day, venue_local_date

            now = timezone.now()
            try:
                day = _date.fromisoformat(str(date)) if date else _ops_today()
            except (TypeError, ValueError):
                day = _ops_today()

            # A shift stays on the board while someone is still punched into
            # it, whatever calendar day it was filed under. Without this an
            # evening shift falls off at midnight ops-time while the BA is
            # standing in the store, and a BA in a later timezone can drop off
            # before they clock out.
            open_ids = _open_shift_event_ids(now)

            scoped = Event.objects.all()
            if resolved_tid is not None:
                scoped = scoped.filter(tenant_id=resolved_tid)
            # The venue's day, not the UTC day: an evening shift out west is
            # stored on the next UTC date and used to drop off today's board.
            day_ids = event_ids_on_venue_day(scoped, day)
            qs = (
                scoped.filter(Q(id__in=day_ids) | Q(id__in=open_ids))
                .select_related("tenant", "request", "retailer", "timezone")
                .prefetch_related("ambassadors_events__ambassador__user")
                .order_by("start_time", "name")
            )

            events = list(qs[:400])
            event_ids = [ev.id for ev in events]
            facts = clock_facts(event_ids)
            locs = _latest_locations(event_ids)
            taps = _last_clock_in_taps(event_ids)
            points = event_map_points(events)  # one query for the board

            from academy.readiness import certified_ambassador_ids_for_tenant

            amb_ids_by_tenant: dict[int, set[int]] = {}
            for ev in events:
                if not ev.tenant_id:
                    continue
                bucket = amb_ids_by_tenant.setdefault(ev.tenant_id, set())
                for ae in ev.ambassadors_events.all():
                    if ae.ambassador_id:
                        bucket.add(ae.ambassador_id)
            cert_by_tenant: dict[int, tuple[set[int], set[int], bool]] = {
                tid: certified_ambassador_ids_for_tenant(tid, aids)
                for tid, aids in amb_ids_by_tenant.items()
            }

            grace = timedelta(minutes=NO_SHOW_GRACE_MIN)
            shifts: list[LiveBoardShift] = []
            for ev in events:
                cert_ids, recert_ids, has_quiz = cert_by_tenant.get(
                    ev.tenant_id, (set(), set(), False)
                )
                start = getattr(ev, "start_time", None)
                end = getattr(ev, "end_time", None)
                started = bool(start and start <= now)
                ended = bool(end and end <= now)

                assigned: list[LiveBoardBA] = []
                on_clock = 0
                no_shows = 0
                pending = 0
                for ae in ev.ambassadors_events.all():
                    amb = ae.ambassador
                    if amb is None:
                        continue
                    f = facts.get((ev.id, amb.id))
                    # Unapproved bookings are normally noise (applicants,
                    # pending invites) — but a walk-up who punched in through
                    # the standing check-in link is unapproved until their
                    # recap is signed off, and they are physically working
                    # right now. Dropping them made the board answer "nobody
                    # is on the clock" while people were on the clock. Clock
                    # activity is the tiebreaker: no punch, still hidden.
                    if not ae.is_approved and not f:
                        continue
                    u = getattr(amb, "user", None)
                    nm = ""
                    if u:
                        nm = (
                            f"{u.first_name or ''} {u.last_name or ''}".strip()
                            or (u.email or "")
                        )
                    wh, _est = worked_hours(f, None)  # None sched → real-only
                    latest = f.get("latest_kind") if f else None

                    if latest == "clock_in":
                        status = "clocked_in"
                        on_clock += 1
                    elif latest == "clock_out":
                        status = "clocked_out"
                    elif not started:
                        status = "upcoming"
                    elif ended:
                        status = "missed"
                        no_shows += 1
                    elif start and (now - start) > grace:
                        status = "no_show"
                        no_shows += 1
                    else:
                        status = "awaiting"

                    if not ae.is_approved:
                        pending += 1

                    loc = locs.get((ev.id, amb.id)) or {}
                    raw_phone = (getattr(amb, "phone", None) or "").strip()
                    is_cert = amb.id in cert_ids
                    c_status = (
                        "certified"
                        if is_cert
                        else (
                            "needs_recert"
                            if amb.id in recert_ids
                            else ("uncertified" if has_quiz else "not_required")
                        )
                    )
                    assigned.append(
                        LiveBoardBA(
                            ambassador_uuid=str(amb.uuid),
                            name=nm or "(unnamed)",
                            status=status,
                            clock_in_at=_iso(f.get("first_in")) if f else None,
                            clock_out_at=_iso(f.get("last_out")) if f else None,
                            worked_hours=wh,
                            lat=loc.get("lat"),
                            lng=loc.get("lng"),
                            location_at=_iso(loc.get("at")),
                            location_source=loc.get("source"),
                            accuracy_meters=loc.get("accuracy"),
                            pending_approval=not ae.is_approved,
                            registered_at=_iso(getattr(ae, "created_at", None)),
                            booking_source=getattr(ae, "source", None) or None,
                            phone=raw_phone or None,
                            brand_certified=is_cert,
                            cert_status=c_status,
                        )
                    )

                store = None
                if ev.retailer_id and getattr(ev, "retailer", None):
                    store = ev.retailer.name
                elif ev.request_id and getattr(ev, "request", None):
                    store = getattr(ev.request, "retailer_name", None)

                # Skip empty shells — the board is about staffed shifts today.
                if not assigned:
                    continue

                point = points.get(ev.id)
                shift_checkin_code = (
                    (getattr(ev, "walkup_code", None) or "").strip()
                    or (
                        (getattr(ev.tenant, "checkin_code", None) or "").strip()
                        if ev.tenant_id and getattr(ev, "tenant", None)
                        else ""
                    )
                    or None
                )

                shifts.append(
                    LiveBoardShift(
                        event_uuid=str(ev.uuid),
                        event_name=ev.name,
                        brand_name=ev.tenant.name if ev.tenant_id else "",
                        date=_iso(getattr(ev, "date", None)),
                        local_date=(
                            d.isoformat() if (d := venue_local_date(ev)) else None
                        ),
                        start_time=_iso(start),
                        end_time=_iso(end),
                        start_local=_venue_local(ev, start),
                        end_local=_venue_local(ev, end),
                        last_clock_in_tap_at=_iso(taps.get(ev.id)),
                        address=getattr(ev, "address", None),
                        store=store,
                        request_uuid=(
                            str(ev.request.uuid)
                            if ev.request_id and getattr(ev, "request", None)
                            else None
                        ),
                        assigned=assigned,
                        on_clock=on_clock,
                        no_shows=no_shows,
                        pending_approval=pending,
                        lat=point[0] if point else None,
                        lng=point[1] if point else None,
                        location_source=point[2] if point else None,
                        checkin_code=shift_checkin_code,
                    )
                )
            return shifts

        return await sync_to_async(_go)()

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def client_live_activations(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ClientLiveSummary:
        """Client-safe summary of today's live activations & approved photos.

        Strictly tenant-scoped and contains ZERO BA personal contact info
        (no names, emails, phones, street addresses, pay rates, or phone GPS).
        """
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        resolved_tid: int | None = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        try:
            day = _date.fromisoformat(str(date)) if date else _ops_today()
        except (TypeError, ValueError):
            day = _ops_today()
        day_iso = day.isoformat()

        def _empty() -> ClientLiveSummary:
            return ClientLiveSummary(
                date=day_iso,
                total_today=0,
                on_floor_count=0,
                starting_soon_count=0,
                wrapped_count=0,
                states=[],
                activations=[],
                photos=[],
            )

        if tenant_id is not None and resolved_tid is None:
            return _empty()
        if not is_admin:
            allowed_set = set(allowed or set())
            if not allowed_set:
                return _empty()
            if resolved_tid is not None and resolved_tid not in allowed_set:
                return _empty()
            target_tids = [resolved_tid] if resolved_tid is not None else sorted(allowed_set)
        else:
            target_tids = [resolved_tid] if resolved_tid is not None else None

        def _go() -> ClientLiveSummary:
            from django.db.models import Q
            from django.utils import timezone
            from ambassadors.attendance_hours import clock_facts
            from events.venue_day import event_ids_on_venue_day
            from recaps.models import CustomRecapFile
            from recaps.photo_gallery import _IMAGE_SUFFIXES, _image_url
            from recaps.tenant_overview import _approved_only
            from recaps.types import _PAPERWORK_CATEGORY_RE

            now = timezone.now()
            open_ids = _open_shift_event_ids(now)

            scoped = Event.objects.filter(
                Q(request__isnull=True) | Q(request__deleted_at__isnull=True)
            )
            if target_tids is not None:
                scoped = scoped.filter(tenant_id__in=target_tids)
            st_q = event_states_q(states)
            if st_q is not None:
                scoped = scoped.filter(st_q)
            ch_q = event_chains_q(chains)
            if ch_q is not None:
                scoped = scoped.filter(ch_q)

            day_ids = event_ids_on_venue_day(scoped, day)
            qs = (
                scoped.filter(Q(id__in=day_ids) | Q(id__in=open_ids))
                .select_related(
                    "tenant",
                    "request",
                    "request__location",
                    "request__location__state",
                    "request__state",
                    "retailer",
                    "retailer__location",
                    "retailer__location__state",
                    "location",
                    "location__state",
                    "state",
                    "timezone",
                )
                .prefetch_related("ambassadors_events")
                .order_by("start_time", "name")
            )
            events = list(qs[:400])
            event_ids = [ev.id for ev in events]
            facts = clock_facts(event_ids)

            activations: list[ClientLiveActivation] = []
            on_floor_count = 0
            starting_soon_count = 0
            wrapped_count = 0

            for ev in events:
                active_facts = []
                has_active_booking = False
                for ae in ev.ambassadors_events.all():
                    f = facts.get((ev.id, ae.ambassador_id))
                    if not ae.is_approved and not f:
                        continue
                    has_active_booking = True
                    if f:
                        active_facts.append(f)

                if not has_active_booking:
                    continue

                if any(f.get("latest_kind") == "clock_in" for f in active_facts):
                    status = "on_floor"
                    on_floor_count += 1
                elif active_facts and all(
                    f.get("latest_kind") == "clock_out" for f in active_facts
                ):
                    status = "wrapped"
                    wrapped_count += 1
                else:
                    status = "starting_soon"
                    starting_soon_count += 1

                first_ins = [
                    f.get("first_in") for f in active_facts if f.get("first_in") is not None
                ]
                earliest_in = min(first_ins) if first_ins else None

                retailer_name = None
                if ev.retailer_id and getattr(ev, "retailer", None):
                    retailer_name = ev.retailer.name
                elif ev.request_id and getattr(ev, "request", None):
                    retailer_name = getattr(ev.request, "retailer_name", None)
                store = retailer_name or ev.name or ""

                city = (
                    getattr(getattr(ev, "location", None), "name", None)
                    or getattr(
                        getattr(getattr(ev, "retailer", None), "location", None),
                        "name",
                        None,
                    )
                    or getattr(
                        getattr(getattr(ev, "request", None), "location", None),
                        "name",
                        None,
                    )
                    or None
                )
                state_code = (
                    getattr(getattr(ev, "state", None), "code", None)
                    or getattr(
                        getattr(getattr(ev, "location", None), "state", None),
                        "code",
                        None,
                    )
                    or getattr(
                        getattr(
                            getattr(getattr(ev, "retailer", None), "location", None),
                            "state",
                            None,
                        ),
                        "code",
                        None,
                    )
                    or getattr(
                        getattr(getattr(ev, "request", None), "state", None),
                        "code",
                        None,
                    )
                    or getattr(
                        getattr(
                            getattr(getattr(ev, "request", None), "location", None),
                            "state",
                            None,
                        ),
                        "code",
                        None,
                    )
                    or ""
                ).strip().upper() or None

                activations.append(
                    ClientLiveActivation(
                        event_uuid=str(ev.uuid),
                        store=store,
                        retailer_name=retailer_name,
                        city=city,
                        state=state_code,
                        start_local=_venue_local(ev, getattr(ev, "start_time", None)),
                        end_local=_venue_local(ev, getattr(ev, "end_time", None)),
                        clock_in_local=_venue_local(ev, earliest_in),
                        status=status,
                    )
                )

            states_present = sorted({a.state for a in activations if a.state})

            # Approved, non-archived, non-paperwork field photos for the same scope.
            photos: list[ClientLivePhoto] = []
            photo_qs = CustomRecapFile.objects.filter(
                custom_recap__archived_at__isnull=True,
            ).filter(
                Q(custom_recap__event__request__isnull=True)
                | Q(custom_recap__event__request__deleted_at__isnull=True)
            )
            if target_tids is not None:
                photo_qs = photo_qs.filter(custom_recap__tenant_id__in=target_tids)
            photo_qs = _approved_only(photo_qs, "custom_recap__")
            img_q = Q()
            for suffix in _IMAGE_SUFFIXES:
                img_q |= Q(url__iendswith=suffix)
            photo_qs = (
                photo_qs.filter(img_q)
                .exclude(
                    file_recap_category__name__iregex=_PAPERWORK_CATEGORY_RE.pattern
                )
                .exclude(receipt_reading__status="read")
                .exclude(photo_score__kind__in=["receipt", "screenshot"])
            )
            pst_q = recap_states_q(
                states,
                recap_prefix="custom_recap__",
                event_prefix="custom_recap__event__",
            )
            if pst_q is not None:
                photo_qs = photo_qs.filter(pst_q)
            pch_q = recap_chains_q(
                chains,
                is_custom=True,
                recap_prefix="custom_recap__",
                event_prefix="custom_recap__event__",
            )
            if pch_q is not None:
                photo_qs = photo_qs.filter(pch_q)
            photo_qs = (
                photo_qs.select_related(
                    "file_recap_category",
                    "custom_recap",
                    "custom_recap__event",
                    "custom_recap__event__retailer",
                    "custom_recap__event__state",
                    "custom_recap__retailer",
                    "custom_recap__state",
                )
                .order_by("-custom_recap__event__date", "-id")[:12]
            )
            for pf in photo_qs:
                url = _image_url(pf)
                if not url:
                    continue
                recap = pf.custom_recap
                ev = getattr(recap, "event", None)
                when = getattr(ev, "date", None) or getattr(ev, "start_time", None)
                p_store = (
                    getattr(getattr(recap, "retailer", None), "name", None)
                    or getattr(getattr(ev, "retailer", None), "name", None)
                    or getattr(ev, "name", None)
                    or recap.name
                    or ""
                )
                p_state = (
                    getattr(getattr(recap, "state", None), "code", None)
                    or getattr(getattr(ev, "state", None), "code", None)
                    or ""
                ).strip().upper()
                photos.append(
                    ClientLivePhoto(
                        id=str(pf.id),
                        url=url,
                        store=p_store,
                        state=p_state,
                        category=getattr(pf.file_recap_category, "name", None) or "",
                        event_date=when.date().isoformat() if when else "",
                    )
                )

            return ClientLiveSummary(
                date=day_iso,
                total_today=len(activations),
                on_floor_count=on_floor_count,
                starting_soon_count=starting_soon_count,
                wrapped_count=wrapped_count,
                states=states_present,
                activations=activations,
                photos=photos,
            )

        return await sync_to_async(_go, thread_sensitive=True)()
