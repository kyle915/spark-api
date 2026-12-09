"""Cross-tenant BA double-booking & drive-time conflict guard.

Checks ALL active ``AmbassadorEvent`` bookings across ALL tenants so a BA
booked on Brand A cannot be double-booked onto Brand B (or squeezed into an
impossible back-to-back drive turnaround).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_tz
from typing import Iterable

from django.db.models import Q

from ambassadors.geofence import event_venue_coords, extract_coords, haversine_miles
from ambassadors.models import AmbassadorEvent
from events.cancelled import active_event_q
from events.models import Event
from events.venue_day import venue_zone

MIN_TRAVEL_BUFFER_MINUTES = 30
ASSUMED_SHIFT_HOURS = 4
_CONFLICT_WINDOW_HOURS = 18


@dataclass(frozen=True)
class ShiftConflict:
    """Best/worst scheduling conflict found for one BA against a target shift."""

    has_time_conflict: bool
    has_travel_warning: bool
    travel_buffer_minutes: int | None
    travel_distance_miles: float | None
    conflicting_event_id: int | None
    conflicting_event_name: str | None
    conflicting_brand_name: str | None
    conflict_summary: str | None


def _aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_tz.utc)
    return dt.astimezone(dt_tz.utc)


def _shift_window(
    start: datetime, end: datetime | None
) -> tuple[datetime, datetime]:
    s = _aware_utc(start)
    if end is not None:
        e = _aware_utc(end)
        if e > s:
            return s, e
    return s, s + timedelta(hours=ASSUMED_SHIFT_HOURS)


def _format_clock_short(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def _format_event_time_range(
    start: datetime, end: datetime, event: Event
) -> str:
    zone = venue_zone(event)
    s_loc = _aware_utc(start).astimezone(zone)
    e_loc = _aware_utc(end).astimezone(zone)
    return f"{_format_clock_short(s_loc)}–{_format_clock_short(e_loc)}"


def _norm_address(raw: str | None) -> str:
    return " ".join((raw or "").strip().lower().split())


def _active_conflict_queryset(
    ambassador_ids: list[int],
    window_start: datetime,
    window_end: datetime,
    *,
    exclude_event_id: int | None = None,
):
    """Cross-tenant active ``AmbassadorEvent`` query within ``[window_start, window_end]``."""
    qs = (
        AmbassadorEvent.objects.select_related(
            "event",
            "event__tenant",
            "event__request",
            "event__status",
            "event__timezone",
        )
        .filter(
            active_event_q(),
            is_approved=True,
            ambassador_id__in=ambassador_ids,
            event__isnull=False,
        )
        .exclude(
            Q(event__status__name__iexact="cancelled")
            | Q(event__status__name__iexact="canceled")
        )
        .filter(
            Q(event__start_time__gte=window_start, event__start_time__lte=window_end)
            | Q(
                event__start_time__isnull=True,
                event__date__gte=window_start,
                event__date__lte=window_end,
            )
        )
    )
    if exclude_event_id is not None:
        qs = qs.exclude(event_id=exclude_event_id)
    return qs


def _is_worse_conflict(candidate: ShiftConflict, current: ShiftConflict) -> bool:
    """Rank conflicts so hard overlaps always win over travel warnings, then tightest gap."""
    if candidate.has_time_conflict != current.has_time_conflict:
        return candidate.has_time_conflict
    if candidate.has_travel_warning and current.has_travel_warning:
        c_gap = (
            candidate.travel_buffer_minutes
            if candidate.travel_buffer_minutes is not None
            else 10**9
        )
        cur_gap = (
            current.travel_buffer_minutes
            if current.travel_buffer_minutes is not None
            else 10**9
        )
        if c_gap != cur_gap:
            return c_gap < cur_gap
        c_dist = candidate.travel_distance_miles or 0.0
        cur_dist = current.travel_distance_miles or 0.0
        return c_dist > cur_dist
    return False


def find_ba_shift_conflicts(
    ambassador_ids: Iterable[int],
    target_start: datetime | None,
    target_end: datetime | None,
    *,
    exclude_event_id: int | None = None,
    target_lat: float | None = None,
    target_lng: float | None = None,
    target_address: str | None = None,
) -> dict[int, ShiftConflict]:
    """Check a batch of BAs for cross-tenant overlaps and tight drive turnarounds.

    Returns ``{ambassador_id: ShiftConflict}`` containing only BAs with either a
    time overlap (``has_time_conflict=True``) or a same-day tight drive-time
    warning (``has_travel_warning=True``).
    """
    clean_ids = sorted({int(aid) for aid in ambassador_ids if aid is not None})
    if not clean_ids or target_start is None:
        return {}

    t_start, t_end = _shift_window(target_start, target_end)
    window_start = t_start - timedelta(hours=_CONFLICT_WINDOW_HOURS)
    window_end = t_end + timedelta(hours=_CONFLICT_WINDOW_HOURS)

    target_coords = (
        extract_coords((target_lat, target_lng))
        if target_lat is not None and target_lng is not None
        else None
    )
    resolved_target_addr = _norm_address(target_address)
    target_addr_loaded = target_address is not None

    rows = list(
        _active_conflict_queryset(
            clean_ids,
            window_start,
            window_end,
            exclude_event_id=exclude_event_id,
        )
    )
    if not rows:
        return {}

    if target_coords is None and not target_addr_loaded and exclude_event_id is not None:
        raw_addr = (
            Event.objects.filter(id=exclude_event_id)
            .values_list("address", flat=True)
            .first()
        )
        resolved_target_addr = _norm_address(raw_addr)
        target_addr_loaded = True

    conflicts: dict[int, ShiftConflict] = {}

    for ae in rows:
        other_event = getattr(ae, "event", None)
        if other_event is None:
            continue
        raw_start = getattr(other_event, "start_time", None) or getattr(
            other_event, "date", None
        )
        if raw_start is None:
            continue
        raw_end = getattr(other_event, "new_end_time", None) or getattr(
            other_event, "end_time", None
        )
        o_start, o_end = _shift_window(raw_start, raw_end)

        ev_name = (getattr(other_event, "name", None) or "Other shift").strip()
        brand_name = (
            getattr(getattr(other_event, "tenant", None), "name", None) or ""
        ).strip() or None
        amb_id = int(ae.ambassador_id)

        candidate: ShiftConflict | None = None

        # 1. Hard time overlap across any tenant
        if o_start < t_end and t_start < o_end:
            time_range = _format_event_time_range(o_start, o_end, other_event)
            brand_part = f" ({brand_name})" if brand_name else ""
            candidate = ShiftConflict(
                has_time_conflict=True,
                has_travel_warning=False,
                travel_buffer_minutes=0,
                travel_distance_miles=None,
                conflicting_event_id=int(other_event.id),
                conflicting_event_name=ev_name,
                conflicting_brand_name=brand_name,
                conflict_summary=f"Overlap: {ev_name}{brand_part} {time_range}",
            )
        else:
            # 2. Same-day non-overlapping tight drive-time turnaround check
            zone = venue_zone(other_event)
            if o_start.astimezone(zone).date() == t_start.astimezone(zone).date():
                if o_end <= t_start:
                    gap_minutes = int(round((t_start - o_end).total_seconds() / 60.0))
                else:
                    gap_minutes = int(round((o_start - t_end).total_seconds() / 60.0))

                other_coords = event_venue_coords(other_event)
                if target_coords is not None and other_coords is not None:
                    miles = haversine_miles(target_coords, other_coords)
                    if miles is not None:
                        required_minutes = max(
                            MIN_TRAVEL_BUFFER_MINUTES,
                            int(round(miles * 2.0 + 15.0)),
                        )
                        if gap_minutes < required_minutes:
                            candidate = ShiftConflict(
                                has_time_conflict=False,
                                has_travel_warning=True,
                                travel_buffer_minutes=gap_minutes,
                                travel_distance_miles=round(miles, 1),
                                conflicting_event_id=int(other_event.id),
                                conflicting_event_name=ev_name,
                                conflicting_brand_name=brand_name,
                                conflict_summary=(
                                    f"Tight turnaround: {gap_minutes}m gap · "
                                    f"{ev_name} ({miles:.1f} mi)"
                                ),
                            )
                else:
                    other_addr = _norm_address(getattr(other_event, "address", None))
                    if not other_addr and getattr(other_event, "request_id", None):
                        other_addr = _norm_address(
                            getattr(getattr(other_event, "request", None), "address", None)
                        )
                    if (
                        resolved_target_addr
                        and other_addr
                        and resolved_target_addr != other_addr
                        and gap_minutes < MIN_TRAVEL_BUFFER_MINUTES
                    ):
                        candidate = ShiftConflict(
                            has_time_conflict=False,
                            has_travel_warning=True,
                            travel_buffer_minutes=gap_minutes,
                            travel_distance_miles=None,
                            conflicting_event_id=int(other_event.id),
                            conflicting_event_name=ev_name,
                            conflicting_brand_name=brand_name,
                            conflict_summary=(
                                f"Tight turnaround: {gap_minutes}m gap · {ev_name}"
                            ),
                        )

        if candidate is None:
            continue
        existing = conflicts.get(amb_id)
        if existing is None or _is_worse_conflict(candidate, existing):
            conflicts[amb_id] = candidate

    return conflicts
