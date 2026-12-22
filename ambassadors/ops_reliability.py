"""Team reliability for the admin home: did people check in on time, and did
recaps come in within a day.

Both figures carry their numerator and denominator so the page can show
"41 of 48", and both are None-safe: nothing measured means no rate.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import strawberry
from django.db.models import Min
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
        request = info.context.request
        access = await resolve_request_user_access(request.user, request=request)
        if not _is_admin_access(*access):
            return None
        target = None
        if tenant_id:
            try:
                target = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                return None
        return FieldReliability(**await run_offthread(field_reliability, target, days))
