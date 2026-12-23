"""Team reliability for the admin home: did people check in on time, and did
recaps come in within a day, how many booked demos made it to an approved
recap, and how long clients waited to see it.

Both figures carry their numerator and denominator so the page can show
"41 of 48", and both are None-safe: nothing measured means no rate.
"""
from __future__ import annotations

from datetime import timedelta
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

import strawberry
from django.db.models import Max, Min, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from ambassadors.reliability import ON_TIME_GRACE_MINUTES, RECAP_ON_TIME_HOURS
from recaps.tenant_overview import _event_date_expr, _inclusive_dates_to_window
from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    _is_admin_access,
    resolve_request_user_access,
)


def _window(days: int, now) -> tuple[int, Any]:
    """``days`` and the first moment of the page's "last N days": today and
    the whole days before it, never the hour it happens to be now."""
    from events.live_board import OPS_TZ

    days = max(1, min(int(days or 30), 180))
    today = now.astimezone(ZoneInfo(OPS_TZ)).date()
    window = _inclusive_dates_to_window(today - timedelta(days=days - 1), None)
    assert window is not None
    return days, window[0]


def _wrapped_events(tenant_id: int | None, cutoff, now):
    """Finished demos dated in the window, with ``ended`` when it is known.

    Same idea of "finished" as the missing-recaps list: a scheduled demo ends
    at its end time, and a walk-up demo, which has none, ends at its last
    check-in or check-out once that is a few hours old. Demos with neither
    (imports) count from the day after their date, with ``ended`` left empty.
    Demos staff marked as owing no recap are left out.
    """
    from ambassadors.models import Attendance
    from events.models import Event
    from recaps.dismissals import exclude_dismissed_events
    from recaps.filed import WALKIN_WRAP_GRACE_HOURS

    last_punch = (
        Attendance.objects.filter(event_id=OuterRef("pk"))
        .order_by()
        .values("event_id")
        .annotate(_last=Max("clock_time"))
        .values("_last")[:1]
    )
    day_ago = now - timedelta(days=1)
    events = (
        Event.objects.filter(exclude_from_dashboard=False)
        .annotate(last_punch=Subquery(last_punch))
        .annotate(ended=Coalesce("end_time", "last_punch"), day=_event_date_expr(""))
        .filter(day__gte=cutoff)
        .filter(
            Q(end_time__lt=now)
            | Q(
                end_time__isnull=True,
                last_punch__lt=now - timedelta(hours=WALKIN_WRAP_GRACE_HOURS),
            )
            | Q(end_time__isnull=True, last_punch__isnull=True, date__lt=day_ago)
        )
        .exclude(Q(start_time__gt=now) | Q(date__gt=now))
        .filter(
            Q(request__isnull=True)
            | (Q(request__deleted_at__isnull=True) & _confirmed_request_q())
        )
        .order_by()
    )
    if tenant_id is not None:
        events = events.filter(tenant_id=int(tenant_id))
    return exclude_dismissed_events(events)


def _filed_recaps(event_ids):
    """``(event id, filed at, approved, approved at)`` for every filed recap.
    An empty stub made at check-out is not a filed recap."""
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    for model, filed_q, sent in (
        (CustomRecap, custom_filed_q(), "submitted_at"),
        (Recap, legacy_filed_q(), "submited_at"),
    ):
        yield from (
            model.objects.filter(event_id__in=event_ids, archived_at__isnull=True)
            .filter(filed_q)
            .order_by()
            .values_list(
                "event_id", Coalesce(sent, "created_at"), "approved", "approved_at"
            )
        )


def _checked_in(event_ids) -> set[int]:
    from ambassadors.models import Attendance

    return set(
        Attendance.objects.filter(
            event_id__in=event_ids, source__name="clock_in", clock_time__isnull=False
        ).values_list("event_id", flat=True)
    )


def field_reliability(tenant_id: int | None, days: int = 30, *, now=None) -> dict[str, Any]:
    """Counts over scheduled shifts dated in the last ``days`` days that have started.

    * On-time check-in: booked shifts with a check-in, where the first
      check-in is no later than the start plus the grace period. Walk-ups are
      left out because their start time is the check-in itself. Booked shifts
      with no check-in are counted separately, never as on time.
    * Recap within a day: every demo somebody checked in to that ended more
      than 24 hours ago, walk-ups included, whether or not the walk-up has been
      confirmed yet. A demo whose recap never arrived counts as missed.
    """
    from ambassadors.models import AmbassadorEvent, Attendance
    from recaps.filed import events_missing_filed_recap

    now = now or timezone.now()
    days, cutoff = _window(days, now)
    bookings = (
        AmbassadorEvent.objects.filter(
            is_approved=True,
            event__start_time__lt=now,
            event__exclude_from_dashboard=False,
        )
        .annotate(day=_event_date_expr("event__"))
        .filter(day__gte=cutoff)
        .exclude(event__request__deleted_at__isnull=False)
        .order_by()
    )
    if tenant_id is not None:
        bookings = bookings.filter(event__tenant_id=int(tenant_id))

    shifts = {
        (event_id, ba_id): (source, start)
        for event_id, ba_id, source, start in bookings.values_list(
            "event_id", "ambassador_id", "source", "event__start_time"
        )
    }
    event_ids = bookings.values("event_id")
    first_in = {
        (event_id, ba_id): at
        for event_id, ba_id, at in Attendance.objects.filter(
            event_id__in=event_ids, source__name="clock_in", clock_time__isnull=False
        )
        .order_by()
        .values_list("event_id", "ambassador_id")
        .annotate(first=Min("clock_time"))
    }

    grace = timedelta(minutes=ON_TIME_GRACE_MINUTES)
    scheduled = checked_in = on_time = 0
    for key, (source, start) in shifts.items():
        if source == AmbassadorEvent.SOURCE_WALKUP:
            continue
        scheduled += 1
        at = first_in.get(key)
        if at is not None:
            checked_in += 1
            on_time += at <= start + grace

    window = timedelta(hours=RECAP_ON_TIME_HOURS)
    events = _wrapped_events(tenant_id, cutoff, now)
    ends = dict(events.values_list("id", "ended"))
    due = {
        eid: ends[eid]
        for eid in _checked_in(list(ends))
        if ends[eid] is not None and ends[eid] + window <= now
    }
    filed: dict[int, Any] = {}
    for event_id, at, _approved, _approved_at in _filed_recaps(list(due)):
        if event_id not in filed or at < filed[event_id]:
            filed[event_id] = at
    # Same rule as demo_completion: when a request holds two copies of one
    # demo and the recap is on the other copy, this one owes nothing.
    unfiled = set(events_missing_filed_recap(events).values_list("id", flat=True))
    due = {eid: end for eid, end in due.items() if eid in filed or eid in unfiled}
    recaps_on_time = sum(
        1 for eid, end in due.items() if eid in filed and filed[eid] <= end + window
    )
    return {
        "days": days,
        "scheduled_shifts": scheduled,
        "checked_in_shifts": checked_in,
        "on_time_check_ins": on_time,
        "demos_due_recap": len(due),
        "recaps_within_day": recaps_on_time,
        "recaps_missing": sum(1 for eid in due if eid not in filed),
    }


def demo_completion(tenant_id: int | None, days: int = 30, *, now=None) -> dict[str, Any]:
    """Finished demos dated in the last ``days`` days, counted at each step.

    * Booked: on the calendar as confirmed, whether or not anyone was staffed,
      plus walk-up demos, which are created when somebody checks in.
    * Worked: somebody checked in. A filed recap also counts, because some
      brands do not use check-in, so each step is never larger than the last.
    * Filed and approved use the same rules as the missing-recaps list.

    ``client_wait_hours`` is the median time from a demo's end to its first
    approval, which is when the client can see it. Demos with no known end are
    left out and ``client_wait_demos`` says how many were measured.
    """
    from recaps.filed import events_missing_filed_recap

    now = now or timezone.now()
    days, cutoff = _window(days, now)
    events = _wrapped_events(tenant_id, cutoff, now)
    ends = dict(events.values_list("id", "ended"))
    worked = _checked_in(list(ends))

    filed: set[int] = set()
    approved: set[int] = set()
    seen_at: dict[int, Any] = {}
    for event_id, _at, is_approved, at in _filed_recaps(list(ends)):
        filed.add(event_id)
        if not is_approved:
            continue
        approved.add(event_id)
        if at is not None and (event_id not in seen_at or at < seen_at[event_id]):
            seen_at[event_id] = at

    # A request can hold two copies of one demo, with the recap on the other.
    unfiled = set(
        events_missing_filed_recap(events).values_list("id", flat=True)
    )
    ends = {eid: end for eid, end in ends.items() if eid in filed or eid in unfiled}

    waits = [
        max(0.0, (at - ends[eid]).total_seconds() / 3600)
        for eid, at in seen_at.items()
        if ends.get(eid) is not None
    ]
    return {
        "days": days,
        "booked": len(ends),
        "worked": len((worked | filed) & ends.keys()),
        "filed": len(filed),
        "approved": len(approved),
        "client_wait_hours": round(median(waits), 1) if waits else None,
        "client_wait_demos": len(waits),
    }


def _confirmed_request_q() -> Q:
    """The dashboard's "confirmed or done" statuses, read through the event."""
    q = Q()
    for word in ("done", "complete", "scheduled", "confirm", "approved"):
        q |= Q(request__status__slug__icontains=word)
        q |= Q(request__status__name__icontains=word)
    return q


@strawberry.type
class DemoCompletion:
    days: int
    booked: int
    worked: int
    filed: int
    approved: int
    client_wait_hours: float | None
    client_wait_demos: int


@strawberry.type
class FieldReliability:
    days: int
    scheduled_shifts: int
    checked_in_shifts: int
    on_time_check_ins: int
    demos_due_recap: int
    recaps_within_day: int
    recaps_missing: int


@strawberry.type
class FieldReliabilityQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def field_reliability(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        days: int = 30,
    ) -> FieldReliability | None:
        """On-time check-ins and recaps filed within 24 hours. Ignite staff
        only; anyone else gets null. No brand means every brand."""
        allowed, target = await _staff_scope(info, tenant_id)
        if not allowed:
            return None
        return FieldReliability(**await run_offthread(field_reliability, target, days))

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def demo_completion(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        days: int = 30,
    ) -> DemoCompletion | None:
        """Booked, worked, filed and approved demos, and how long clients
        waited for the recap. Ignite staff only; anyone else gets null."""
        allowed, target = await _staff_scope(info, tenant_id)
        if not allowed:
            return None
        return DemoCompletion(**await run_offthread(demo_completion, target, days))


async def _staff_scope(info, tenant_id) -> tuple[bool, int | None]:
    request = info.context.request
    access = await resolve_request_user_access(request.user, request=request)
    if not _is_admin_access(*access):
        return False, None
    if not tenant_id:
        return True, None
    try:
        return True, resolve_id_to_int(tenant_id)
    except Exception:  # noqa: BLE001
        return False, None
