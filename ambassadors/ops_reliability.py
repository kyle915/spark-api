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

import strawberry
from django.db.models import Min, Q
from django.utils import timezone

from ambassadors.reliability import ON_TIME_GRACE_MINUTES, RECAP_ON_TIME_HOURS
from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    _is_admin_access,
    resolve_request_user_access,
)


def field_reliability(tenant_id: int | None, days: int = 30, *, now=None) -> dict[str, Any]:
    """Counts over scheduled shifts that started in the last ``days`` days.

    * On-time check-in: booked shifts with a check-in, where the first
      check-in is no later than the start plus the grace period. Walk-ups are
      left out because their start time is the check-in itself. Booked shifts
      with no check-in are counted separately, never as on time.
    * Recap within a day: demos somebody checked in to that ended more than
      24 hours ago. A demo whose recap never arrived counts as missed.
    """
    from ambassadors.models import AmbassadorEvent, Attendance
    from recaps.models import CustomRecap, Recap

    now = now or timezone.now()
    cutoff = now - timedelta(days=max(1, min(int(days or 30), 180)))
    bookings = (
        AmbassadorEvent.objects.filter(
            is_approved=True,
            event__start_time__gte=cutoff,
            event__start_time__lt=now,
            event__exclude_from_dashboard=False,
        )
        .exclude(event__request__deleted_at__isnull=False)
        .order_by()
    )
    if tenant_id is not None:
        bookings = bookings.filter(event__tenant_id=int(tenant_id))

    shifts = {
        (event_id, ba_id): (source, start, end)
        for event_id, ba_id, source, start, end in bookings.values_list(
            "event_id", "ambassador_id", "source", "event__start_time", "event__end_time"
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
    worked_until: dict[int, Any] = {}
    for key, (source, start, end) in shifts.items():
        at = first_in.get(key)
        if source != AmbassadorEvent.SOURCE_WALKUP:
            scheduled += 1
            if at is not None:
                checked_in += 1
                on_time += at <= start + grace
        if at is not None:
            worked_until[key[0]] = end or start

    window = timedelta(hours=RECAP_ON_TIME_HOURS)
    due = {eid: end for eid, end in worked_until.items() if end + window <= now}
    filed: dict[int, Any] = {}
    for model in (CustomRecap, Recap):
        for event_id, at in (
            model.objects.filter(event_id__in=event_ids, archived_at__isnull=True)
            .order_by()
            .values_list("event_id")
            .annotate(first=Min("created_at"))
        ):
            if at is not None and (event_id not in filed or at < filed[event_id]):
                filed[event_id] = at
    recaps_on_time = sum(
        1 for eid, end in due.items() if eid in filed and filed[eid] <= end + window
    )
    return {
        "days": (now - cutoff).days,
        "scheduled_shifts": scheduled,
        "checked_in_shifts": checked_in,
        "on_time_check_ins": on_time,
        "demos_due_recap": len(due),
        "recaps_within_day": recaps_on_time,
        "recaps_missing": sum(1 for eid in due if eid not in filed),
    }


def demo_completion(tenant_id: int | None, days: int = 30, *, now=None) -> dict[str, Any]:
    """Demos that ended in the last ``days`` days, counted at each step.

    * Booked: on the calendar as confirmed, whether or not anyone was staffed.
    * Worked: somebody checked in. A filed recap also counts, because some
      brands do not use check-in, so each step is never larger than the last.
    * Filed and approved use the same rules as the missing-recaps list.

    ``client_wait_hours`` is the median time from a demo's end to its first
    approval, which is when the client can see it. Demos with no end time are
    left out and ``client_wait_demos`` says how many were measured.
    """
    from ambassadors.models import Attendance
    from events.models import Event
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    now = now or timezone.now()
    cutoff = now - timedelta(days=max(1, min(int(days or 30), 180)))
    events = (
        Event.objects.filter(exclude_from_dashboard=False)
        .filter(
            Q(end_time__gte=cutoff, end_time__lt=now)
            | Q(end_time__isnull=True, start_time__gte=cutoff, start_time__lt=now)
        )
        .filter(
            Q(request__isnull=True)
            | (Q(request__deleted_at__isnull=True) & _confirmed_request_q())
        )
        .order_by()
    )
    if tenant_id is not None:
        events = events.filter(tenant_id=int(tenant_id))
    ends = dict(events.values_list("id", "end_time"))

    worked = set(
        Attendance.objects.filter(
            event_id__in=events.values("id"),
            source__name="clock_in",
            clock_time__isnull=False,
        ).values_list("event_id", flat=True)
    )
    filed: set[int] = set()
    approved: set[int] = set()
    seen_at: dict[int, Any] = {}
    for model, filed_q in ((CustomRecap, custom_filed_q()), (Recap, legacy_filed_q())):
        for event_id, is_approved, at in (
            model.objects.filter(event_id__in=events.values("id"), archived_at__isnull=True)
            .filter(filed_q)
            .order_by()
            .values_list("event_id", "approved", "approved_at")
        ):
            filed.add(event_id)
            if not is_approved:
                continue
            approved.add(event_id)
            if at is not None and (event_id not in seen_at or at < seen_at[event_id]):
                seen_at[event_id] = at

    waits = [
        max(0.0, (at - ends[eid]).total_seconds() / 3600)
        for eid, at in seen_at.items()
        if ends.get(eid) is not None
    ]
    return {
        "days": (now - cutoff).days,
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
