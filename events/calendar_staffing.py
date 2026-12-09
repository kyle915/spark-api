"""Calendar Staffing Week ("By BA") + Coverage Rail GraphQL API (zero migrations).

Admin-only read surface mounted on BOTH ``schema_clients`` and ``schema_spark``
via ``events/schema.py``.

Returns the entire staffing week in a constant number of batched ORM queries
(zero N+1 regardless of shift or ambassador count):

* ``openShifts`` — active non-cancelled shifts in ``[startDate, endDate]`` with
  fewer approved BAs than ``neededCount`` (``request.ba_count`` or default 1).
* ``baRows`` — one row per scheduled BA with their week shifts, hours, rate,
  estimated pay, and batched compliance readiness.
* ``dailyTotals`` — one labor rollup per calendar date in ``[startDate..endDate]``.
* ``activeShiftsNow`` — shifts currently clocked in / live right now (using one
  batched ``ambassadors.attendance_hours.clock_facts`` lookup).
* ``openCoverRequests`` — unclaimed ``OpenShift`` drops plus unassigned or
  unconfirmed imminent shifts within 72 hours.
"""

from __future__ import annotations

from datetime import date as _date, datetime, timedelta

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Q
from django.utils import timezone
from graphql import GraphQLError
from strawberry.relay import to_base64

from ambassadors.attendance_hours import clock_facts, rate_map, scheduled_hours, worked_hours
from documents.readiness import compute_ba_shift_readiness
from events.cancelled import active_event_q
from events.live_board import (
    NO_SHOW_GRACE_MIN,
    OPEN_SHIFT_LOOKBACK_HOURS,
    _open_shift_event_ids,
)
from events.staffing_board import _iso, _venue_local
from events.venue_day import venue_local_date
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsSparkAdminAccess, require_ignite_admin

DEFAULT_HOURLY_RATE = 25.0
MAX_WEEK_DAYS = 62
MAX_WEEK_EVENTS = 800
MAX_COVER_REQUESTS = 50


@strawberry.type
class CalendarStaffingShift:
    event_id: strawberry.ID
    event_uuid: str
    event_name: str
    brand_name: str
    store: str | None = None
    date: str = ""
    start_time: str | None = None
    end_time: str | None = None
    start_local: str | None = None
    end_local: str | None = None
    hours: float = 0.0
    estimated_pay: float = 0.0
    status: str = "scheduled"
    needed_count: int = 1
    assigned_count: int = 0
    is_live_now: bool = False


@strawberry.type
class CalendarBaWeekRow:
    ambassador_id: strawberry.ID
    ambassador_uuid: str
    name: str
    phone: str | None = None
    hourly_rate: float = DEFAULT_HOURLY_RATE
    total_hours: float = 0.0
    estimated_pay: float = 0.0
    is_compliance_ready: bool = True
    readiness_missing: list[str] = strawberry.field(default_factory=list)
    shifts: list[CalendarStaffingShift] = strawberry.field(default_factory=list)


@strawberry.type
class CalendarDayLaborTotal:
    date: str
    shift_count: int = 0
    open_count: int = 0
    total_hours: float = 0.0
    estimated_pay: float = 0.0


@strawberry.type
class CalendarCoverRequest:
    event_id: strawberry.ID
    event_uuid: str
    event_name: str
    brand_name: str
    date: str
    start_time: str | None = None
    reason: str = ""
    hourly_rate: float = DEFAULT_HOURLY_RATE
    is_urgent: bool = False


@strawberry.type
class CalendarStaffingWeekPayload:
    start_date: str
    end_date: str
    open_shifts: list[CalendarStaffingShift] = strawberry.field(default_factory=list)
    ba_rows: list[CalendarBaWeekRow] = strawberry.field(default_factory=list)
    daily_totals: list[CalendarDayLaborTotal] = strawberry.field(default_factory=list)
    active_shifts_now: list[CalendarStaffingShift] = strawberry.field(
        default_factory=list
    )
    open_cover_requests: list[CalendarCoverRequest] = strawberry.field(
        default_factory=list
    )


def _store_label(ev) -> str | None:
    if getattr(ev, "retailer_id", None) and getattr(ev, "retailer", None):
        return (getattr(ev.retailer, "name", None) or "").strip() or None
    if getattr(ev, "request_id", None) and getattr(ev, "request", None):
        return (getattr(ev.request, "retailer_name", None) or "").strip() or None
    return None


def _needed_count(ev) -> int:
    req = getattr(ev, "request", None) if getattr(ev, "request_id", None) else None
    raw = getattr(req, "ba_count", None) if req is not None else None
    try:
        val = int(raw) if raw is not None else 1
    except (TypeError, ValueError):
        val = 1
    return max(1, val)


def _event_end(ev):
    return getattr(ev, "new_end_time", None) or getattr(ev, "end_time", None)


def _event_effective_start(ev):
    return getattr(ev, "start_time", None) or getattr(ev, "date", None)


def _event_scheduled_hours(ev, job_hours_by_event: dict[int, float]) -> float:
    start = getattr(ev, "start_time", None)
    end = _event_end(ev)
    if start is not None and end is not None:
        if isinstance(start, datetime) and isinstance(end, datetime) and end > start:
            return round((end - start).total_seconds() / 3600.0, 2)
        hrs = scheduled_hours(start, end)
        if hrs is not None and hrs > 0:
            return float(hrs)
    job_hrs = job_hours_by_event.get(int(ev.id))
    if job_hrs is not None and job_hrs > 0:
        return round(float(job_hrs), 2)
    return 0.0


def _is_fact_live_now(fact: dict | None, now) -> bool:
    if not fact or fact.get("latest_kind") != "clock_in":
        return False
    first_in = fact.get("first_in")
    if first_in is None:
        return True
    try:
        return (now - first_in) <= timedelta(hours=OPEN_SHIFT_LOOKBACK_HOURS)
    except TypeError:
        return True


def _user_display_name(user) -> str:
    if user is None:
        return ""
    full = (
        f"{getattr(user, 'first_name', '') or ''} "
        f"{getattr(user, 'last_name', '') or ''}"
    ).strip()
    return full or (getattr(user, "email", "") or "").strip()


def _ba_shift_status(ev, ae, fact: dict | None, now) -> str:
    if _is_fact_live_now(fact, now):
        return "clocked_in"
    if fact and fact.get("latest_kind") == "clock_out":
        return "clocked_out"
    start = getattr(ev, "start_time", None)
    end = _event_end(ev)
    if start and start <= now:
        if end and end <= now:
            return "missed"
        if (now - start) > timedelta(minutes=NO_SHOW_GRACE_MIN):
            return "no_show"
        return "awaiting"
    if getattr(ae, "confirmed_at", None) is not None:
        return "confirmed"
    if getattr(ae, "confirmation_requested_at", None) is not None:
        return "unconfirmed"
    return "scheduled"


def _event_shift_status(
    ev,
    *,
    assigned_count: int,
    needed_count: int,
    is_live_now: bool,
    now,
) -> str:
    if is_live_now:
        return "live"
    if assigned_count == 0:
        return "open"
    if assigned_count < needed_count:
        return "understaffed"
    end = _event_end(ev)
    if end and end <= now:
        return "completed"
    return "scheduled"


def _build_shift_dto(
    ev,
    *,
    day_iso: str,
    hours: float,
    estimated_pay: float,
    status: str,
    needed_count: int,
    assigned_count: int,
    is_live_now: bool,
) -> CalendarStaffingShift:
    start = getattr(ev, "start_time", None)
    end = _event_end(ev)
    brand_name = (
        getattr(getattr(ev, "tenant", None), "name", None) or ""
        if getattr(ev, "tenant_id", None)
        else ""
    )
    return CalendarStaffingShift(
        event_id=strawberry.ID(to_base64("EventType", int(ev.id))),
        event_uuid=str(ev.uuid),
        event_name=(getattr(ev, "name", None) or "").strip(),
        brand_name=brand_name,
        store=_store_label(ev),
        date=day_iso,
        start_time=_iso(start),
        end_time=_iso(end),
        start_local=_venue_local(ev, start),
        end_local=_venue_local(ev, end),
        hours=round(float(hours), 2),
        estimated_pay=round(float(estimated_pay), 2),
        status=status,
        needed_count=int(needed_count),
        assigned_count=int(assigned_count),
        is_live_now=bool(is_live_now),
    )


def build_calendar_staffing_week_sync(
    *,
    start: _date,
    end: _date,
    tenant_pk: int | None = None,
    now=None,
) -> CalendarStaffingWeekPayload:
    """Compute the Calendar Staffing Week payload in constant batched SQL queries."""
    from ambassadors.models import AmbassadorEvent, OpenShift
    from events.models import Event
    from jobs.models import Job

    ref_now = now or timezone.now()
    all_days: list[_date] = [
        start + timedelta(days=offset) for offset in range((end - start).days + 1)
    ]

    buf_lo = start - timedelta(days=1)
    buf_hi = end + timedelta(days=1)

    base_event_qs = (
        Event.objects.filter(active_event_q(""))
        .filter(co_activation_host__isnull=True)
        .select_related("tenant", "timezone", "request", "retailer", "status")
    )
    if tenant_pk is not None:
        base_event_qs = base_event_qs.filter(tenant_id=tenant_pk)

    # 1) Active non-cancelled events in [startDate, endDate] (venue-local day).
    week_candidates = list(
        base_event_qs.filter(
            Q(start_time__date__range=(buf_lo, buf_hi))
            | Q(start_time__isnull=True, date__date__range=(buf_lo, buf_hi))
        ).order_by("start_time", "date", "id")[:MAX_WEEK_EVENTS]
    )

    events_by_id: dict[int, object] = {}
    day_by_event_id: dict[int, _date] = {}
    week_events: list = []
    for ev in week_candidates:
        ev_day = venue_local_date(ev)
        if ev_day is not None:
            day_by_event_id[int(ev.id)] = ev_day
        if ev_day is not None and start <= ev_day <= end:
            week_events.append(ev)
            events_by_id[int(ev.id)] = ev

    # 2) Currently live clocked-in events (so activeShiftsNow stays accurate even
    #    when viewing a different week or late-night shift).
    live_candidate_ids = _open_shift_event_ids(ref_now)
    missing_live_ids = sorted(
        int(eid) for eid in live_candidate_ids if int(eid) not in events_by_id
    )
    if missing_live_ids:
        for ev in base_event_qs.filter(id__in=missing_live_ids):
            epk = int(ev.id)
            events_by_id[epk] = ev
            ev_day = venue_local_date(ev)
            if ev_day is not None:
                day_by_event_id[epk] = ev_day

    # 3) Unclaimed OpenShift rows (dropped shifts awaiting cover).
    open_shift_qs = (
        OpenShift.objects.filter(
            active_event_q("event__"),
            claimed_at__isnull=True,
            event__isnull=False,
            event__co_activation_host__isnull=True,
        )
        .filter(
            Q(event__start_time__gte=ref_now - timedelta(hours=2))
            | Q(
                event__start_time__isnull=True,
                event__date__gte=ref_now - timedelta(hours=24),
            )
        )
        .select_related(
            "event",
            "event__tenant",
            "event__timezone",
            "event__request",
            "event__retailer",
            "released_by",
        )
        .order_by("event__start_time", "event__date", "id")
    )
    if tenant_pk is not None:
        open_shift_qs = open_shift_qs.filter(event__tenant_id=tenant_pk)
    unclaimed_open_shifts = list(open_shift_qs[:MAX_COVER_REQUESTS])
    for os_row in unclaimed_open_shifts:
        ev = getattr(os_row, "event", None)
        if ev is not None and getattr(ev, "id", None):
            epk = int(ev.id)
            events_by_id.setdefault(epk, ev)
            if epk not in day_by_event_id:
                ev_day = venue_local_date(ev)
                if ev_day is not None:
                    day_by_event_id[epk] = ev_day

    # 4) Imminent 72h events for cover rail (reuses week_candidates when covered).
    imminent_lo = ref_now - timedelta(hours=1)
    imminent_hi = ref_now + timedelta(hours=72)
    imminent_events_by_id: dict[int, object] = {}

    if buf_lo <= imminent_lo.date() and imminent_hi.date() <= buf_hi:
        imminent_pool = week_candidates
    else:
        imminent_pool = list(
            base_event_qs.filter(
                Q(start_time__gte=imminent_lo, start_time__lte=imminent_hi)
                | Q(
                    start_time__isnull=True,
                    date__gte=imminent_lo,
                    date__lte=imminent_hi,
                )
            ).order_by("start_time", "date", "id")[:200]
        )

    for ev in imminent_pool:
        eff_start = _event_effective_start(ev)
        if eff_start is None:
            continue
        if imminent_lo <= eff_start <= imminent_hi:
            epk = int(ev.id)
            imminent_events_by_id[epk] = ev
            events_by_id.setdefault(epk, ev)
            if epk not in day_by_event_id:
                ev_day = venue_local_date(ev)
                if ev_day is not None:
                    day_by_event_id[epk] = ev_day

    all_event_ids = sorted(events_by_id.keys())

    if not all_event_ids:
        return CalendarStaffingWeekPayload(
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            open_shifts=[],
            ba_rows=[],
            daily_totals=[
                CalendarDayLaborTotal(
                    date=d.isoformat(),
                    shift_count=0,
                    open_count=0,
                    total_hours=0.0,
                    estimated_pay=0.0,
                )
                for d in all_days
            ],
            active_shifts_now=[],
            open_cover_requests=[],
        )

    # 5) One batched query for all approved bookings across loaded events.
    approved_by_event: dict[int, list] = {}
    seen_event_amb: set[tuple[int, int]] = set()
    for ae in (
        AmbassadorEvent.objects.filter(
            event_id__in=all_event_ids,
            is_approved=True,
            ambassador__isnull=False,
        )
        .select_related("ambassador", "ambassador__user")
        .order_by("id")
    ):
        epk = int(ae.event_id)
        apk = int(ae.ambassador_id)
        if (epk, apk) in seen_event_amb:
            continue
        seen_event_amb.add((epk, apk))
        approved_by_event.setdefault(epk, []).append(ae)

    # 6) One batched Attendance clock_facts lookup across all loaded events.
    facts = clock_facts(all_event_ids)

    # 7) One batched AmbassadorJob rate_map lookup + one Job hourly_rate lookup.
    ba_rates = rate_map(all_event_ids)
    job_rate_by_event: dict[int, float] = {}
    job_hours_by_event: dict[int, float] = {}
    for ev_id, hr, r_amt, tot_hrs in (
        Job.objects.filter(
            event_id__in=all_event_ids,
            deleted_at__isnull=True,
        )
        .order_by("created_at", "id")
        .values_list("event_id", "hourly_rate", "rate__amount", "total_hours")
    ):
        if ev_id is None:
            continue
        epk = int(ev_id)
        if hr is not None and float(hr) > 0:
            job_rate_by_event[epk] = float(hr)
        elif r_amt is not None and float(r_amt) > 0:
            job_rate_by_event[epk] = float(r_amt)
        if tot_hrs is not None and float(tot_hrs) > 0:
            job_hours_by_event[epk] = float(tot_hrs)

    # Identify live events from the single batched clock_facts pass.
    live_event_ids: set[int] = {
        int(epk)
        for (epk, _apk), f in facts.items()
        if _is_fact_live_now(f, ref_now)
    }

    # 8) One batched compliance readiness call for all BAs scheduled in this week.
    week_amb_ids: set[int] = set()
    for ev in week_events:
        for ae in approved_by_event.get(int(ev.id), []):
            if ae.ambassador_id:
                week_amb_ids.add(int(ae.ambassador_id))
    readiness_map = (
        compute_ba_shift_readiness(sorted(week_amb_ids), tenant_id=tenant_pk)
        if week_amb_ids
        else {}
    )

    # Accumulators for daily labor totals, open shifts, and per-BA rows.
    daily_acc: dict[str, dict[str, float | int]] = {
        d.isoformat(): {
            "shift_count": 0,
            "open_count": 0,
            "total_hours": 0.0,
            "estimated_pay": 0.0,
        }
        for d in all_days
    }
    open_shifts: list[CalendarStaffingShift] = []
    ba_buckets: dict[int, dict] = {}

    for ev in week_events:
        epk = int(ev.id)
        ev_day = day_by_event_id.get(epk)
        if ev_day is None:
            continue
        day_iso = ev_day.isoformat()
        day_bucket = daily_acc.get(day_iso)
        if day_bucket is None:
            continue

        roster = approved_by_event.get(epk, [])
        needed = _needed_count(ev)
        assigned = len(roster)
        ev_live = epk in live_event_ids
        sched_hrs = _event_scheduled_hours(ev, job_hours_by_event)
        ev_rate = job_rate_by_event.get(epk, DEFAULT_HOURLY_RATE)

        day_bucket["shift_count"] += 1

        if assigned < needed:
            unfilled = needed - assigned
            day_bucket["open_count"] += 1
            day_bucket["total_hours"] += sched_hrs * unfilled
            day_bucket["estimated_pay"] += sched_hrs * ev_rate * unfilled
            open_shifts.append(
                _build_shift_dto(
                    ev,
                    day_iso=day_iso,
                    hours=sched_hrs,
                    estimated_pay=round(sched_hrs * ev_rate, 2),
                    status=_event_shift_status(
                        ev,
                        assigned_count=assigned,
                        needed_count=needed,
                        is_live_now=ev_live,
                        now=ref_now,
                    ),
                    needed_count=needed,
                    assigned_count=assigned,
                    is_live_now=ev_live,
                )
            )

        for ae in roster:
            amb = getattr(ae, "ambassador", None)
            if amb is None:
                continue
            apk = int(amb.id)
            fact = facts.get((epk, apk))
            ba_live = _is_fact_live_now(fact, ref_now)
            hrs_val, _is_est = worked_hours(fact, sched_hrs if sched_hrs > 0 else None)
            shift_hours = float(hrs_val or 0.0)
            ba_rate = ba_rates.get((epk, apk), ev_rate)
            shift_pay = round(shift_hours * ba_rate, 2)

            day_bucket["total_hours"] += shift_hours
            day_bucket["estimated_pay"] += shift_pay

            shift_dto = _build_shift_dto(
                ev,
                day_iso=day_iso,
                hours=shift_hours,
                estimated_pay=shift_pay,
                status=_ba_shift_status(ev, ae, fact, ref_now),
                needed_count=needed,
                assigned_count=assigned,
                is_live_now=ba_live,
            )

            bucket = ba_buckets.get(apk)
            if bucket is None:
                user = getattr(amb, "user", None)
                phone = (getattr(amb, "phone", None) or "").strip() or None
                bucket = {
                    "amb": amb,
                    "name": _user_display_name(user) or "(unnamed)",
                    "phone": phone,
                    "shifts": [],
                    "total_hours": 0.0,
                    "estimated_pay": 0.0,
                    "last_rate": ba_rate,
                }
                ba_buckets[apk] = bucket

            bucket["shifts"].append(shift_dto)
            bucket["total_hours"] += shift_hours
            bucket["estimated_pay"] += shift_pay
            bucket["last_rate"] = ba_rate

    ba_rows: list[CalendarBaWeekRow] = []
    for apk, bucket in ba_buckets.items():
        amb = bucket["amb"]
        rd = readiness_map.get(apk)
        tot_hrs = round(float(bucket["total_hours"]), 2)
        tot_pay = round(float(bucket["estimated_pay"]), 2)
        eff_rate = (
            round(tot_pay / tot_hrs, 2)
            if tot_hrs > 0
            else round(float(bucket["last_rate"] or DEFAULT_HOURLY_RATE), 2)
        )
        sorted_shifts = sorted(
            bucket["shifts"],
            key=lambda s: (s.date, s.start_time or "", s.event_name.casefold()),
        )
        ba_rows.append(
            CalendarBaWeekRow(
                ambassador_id=strawberry.ID(to_base64("AmbassadorType", apk)),
                ambassador_uuid=str(amb.uuid),
                name=bucket["name"],
                phone=bucket["phone"],
                hourly_rate=eff_rate,
                total_hours=tot_hrs,
                estimated_pay=tot_pay,
                is_compliance_ready=bool(rd.is_ready) if rd is not None else True,
                readiness_missing=list(rd.missing_items) if rd is not None else [],
                shifts=sorted_shifts,
            )
        )
    ba_rows.sort(key=lambda r: (-r.total_hours, r.name.casefold(), r.ambassador_uuid))

    daily_totals = [
        CalendarDayLaborTotal(
            date=d.isoformat(),
            shift_count=int(daily_acc[d.isoformat()]["shift_count"]),
            open_count=int(daily_acc[d.isoformat()]["open_count"]),
            total_hours=round(float(daily_acc[d.isoformat()]["total_hours"]), 2),
            estimated_pay=round(float(daily_acc[d.isoformat()]["estimated_pay"]), 2),
        )
        for d in all_days
    ]

    # Active shifts live / clocked in right now (from batched clock_facts).
    active_shifts_now: list[CalendarStaffingShift] = []
    for epk in sorted(live_event_ids):
        ev = events_by_id.get(epk)
        if ev is None:
            continue
        ev_day = day_by_event_id.get(epk) or venue_local_date(ev)
        day_iso = ev_day.isoformat() if ev_day else ref_now.date().isoformat()
        roster = approved_by_event.get(epk, [])
        needed = _needed_count(ev)
        assigned = len(roster)
        sched_hrs = _event_scheduled_hours(ev, job_hours_by_event)
        ev_rate = job_rate_by_event.get(epk, DEFAULT_HOURLY_RATE)
        if roster:
            first_apk = int(roster[0].ambassador_id)
            ev_rate = ba_rates.get((epk, first_apk), ev_rate)
        active_shifts_now.append(
            _build_shift_dto(
                ev,
                day_iso=day_iso,
                hours=sched_hrs,
                estimated_pay=round(sched_hrs * ev_rate, 2),
                status="live",
                needed_count=needed,
                assigned_count=assigned,
                is_live_now=True,
            )
        )
    active_shifts_now.sort(
        key=lambda s: (s.date, s.start_time or "", s.event_name.casefold())
    )

    # Open cover requests: unclaimed OpenShift drops + unassigned/unconfirmed <72h.
    cover_requests: list[CalendarCoverRequest] = []
    covered_event_ids: set[int] = set()

    for os_row in unclaimed_open_shifts:
        ev = getattr(os_row, "event", None)
        if ev is None or not getattr(ev, "id", None):
            continue
        epk = int(ev.id)
        if epk in covered_event_ids:
            continue
        covered_event_ids.add(epk)
        eff_start = _event_effective_start(ev)
        ev_day = day_by_event_id.get(epk) or venue_local_date(ev)
        day_iso = ev_day.isoformat() if ev_day else ""
        released_name = _user_display_name(getattr(os_row, "released_by", None))
        reason = (
            f"Dropped by {released_name} — needs cover"
            if released_name
            else "Dropped shift — needs cover"
        )
        is_urgent = bool(
            eff_start is None or eff_start <= ref_now + timedelta(hours=24)
        )
        cover_requests.append(
            CalendarCoverRequest(
                event_id=strawberry.ID(to_base64("EventType", epk)),
                event_uuid=str(ev.uuid),
                event_name=(getattr(ev, "name", None) or "").strip(),
                brand_name=(
                    getattr(getattr(ev, "tenant", None), "name", None) or ""
                    if getattr(ev, "tenant_id", None)
                    else ""
                ),
                date=day_iso,
                start_time=_iso(getattr(ev, "start_time", None)),
                reason=reason,
                hourly_rate=round(
                    float(job_rate_by_event.get(epk, DEFAULT_HOURLY_RATE)), 2
                ),
                is_urgent=is_urgent,
            )
        )

    for epk, ev in imminent_events_by_id.items():
        if epk in covered_event_ids:
            continue
        roster = approved_by_event.get(epk, [])
        needed = _needed_count(ev)
        assigned = len(roster)
        eff_start = _event_effective_start(ev)
        ev_day = day_by_event_id.get(epk) or venue_local_date(ev)
        day_iso = ev_day.isoformat() if ev_day else ""
        ev_rate = round(float(job_rate_by_event.get(epk, DEFAULT_HOURLY_RATE)), 2)
        hrs_until = (
            (eff_start - ref_now).total_seconds() / 3600.0
            if eff_start is not None
            else 0.0
        )
        is_urgent = hrs_until <= 24.0

        reason = ""
        if assigned < needed:
            if hrs_until > 0:
                reason = (
                    f"Unassigned shift — starts in {max(1, int(round(hrs_until)))}h"
                )
            else:
                reason = "Unassigned shift starting now"
        else:
            unconfirmed_names: list[str] = []
            for ae in roster:
                apk = int(ae.ambassador_id)
                if getattr(ae, "confirmed_at", None) is not None:
                    continue
                if (epk, apk) in facts:
                    continue
                if (
                    getattr(ae, "confirmation_requested_at", None) is not None
                    or hrs_until <= 48.0
                ):
                    nm = _user_display_name(getattr(ae.ambassador, "user", None))
                    unconfirmed_names.append(nm or "BA")
            if unconfirmed_names:
                reason = (
                    f"Unconfirmed BA: {unconfirmed_names[0]}"
                    if len(unconfirmed_names) == 1
                    else f"{len(unconfirmed_names)} unconfirmed BAs"
                )

        if not reason:
            continue
        covered_event_ids.add(epk)
        cover_requests.append(
            CalendarCoverRequest(
                event_id=strawberry.ID(to_base64("EventType", epk)),
                event_uuid=str(ev.uuid),
                event_name=(getattr(ev, "name", None) or "").strip(),
                brand_name=(
                    getattr(getattr(ev, "tenant", None), "name", None) or ""
                    if getattr(ev, "tenant_id", None)
                    else ""
                ),
                date=day_iso,
                start_time=_iso(getattr(ev, "start_time", None)),
                reason=reason,
                hourly_rate=ev_rate,
                is_urgent=is_urgent,
            )
        )

    cover_requests.sort(
        key=lambda c: (
            not c.is_urgent,
            c.date,
            c.start_time or "",
            c.event_name.casefold(),
        )
    )

    return CalendarStaffingWeekPayload(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        open_shifts=open_shifts,
        ba_rows=ba_rows,
        daily_totals=daily_totals,
        active_shifts_now=active_shifts_now,
        open_cover_requests=cover_requests[:MAX_COVER_REQUESTS],
    )


@strawberry.type
class CalendarStaffingQueries:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def calendar_staffing_week(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        tenant_id: strawberry.ID | None = None,
    ) -> CalendarStaffingWeekPayload:
        """Ignite-admin only: weekly By-BA staffing grid + live Coverage Rail."""
        await require_ignite_admin(info)

        try:
            start = _date.fromisoformat(str(start_date).strip()[:10])
            end = _date.fromisoformat(str(end_date).strip()[:10])
        except (TypeError, ValueError) as exc:
            raise GraphQLError(
                "startDate and endDate must be valid YYYY-MM-DD dates."
            ) from exc

        if end < start:
            raise GraphQLError("endDate must be on or after startDate.")
        if (end - start).days >= MAX_WEEK_DAYS:
            raise GraphQLError(f"Date range cannot exceed {MAX_WEEK_DAYS} days.")

        tenant_pk: int | None = None
        if tenant_id is not None and str(tenant_id).strip():
            try:
                tenant_pk = resolve_id_to_int(str(tenant_id).strip())
            except (TypeError, ValueError, GraphQLError) as exc:
                raise GraphQLError("Invalid tenant ID.") from exc

        return await sync_to_async(
            build_calendar_staffing_week_sync, thread_sensitive=True
        )(start=start, end=end, tenant_pk=tenant_pk)
