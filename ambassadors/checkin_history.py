"""Shift history & upcoming shifts for the public web check-in.

After clock-out the check-in page used to show only the in/out times, so every
"did my hours go through?" / "when do I get paid?" question became a text to an
admin. ``shift_history_for`` gives a BA:

1. ``shifts`` — their own recent worked/recap-filed shifts for the link's
   tenant with real worked hours and a plain status:

   * ``pending_review``  — clocked, waiting for Ignite to confirm the walk-up
   * ``confirmed``       — an admin confirmed the shift (it counts toward payroll)
   * ``hours_approved``  — the pay period containing it was approved
   * ``paid``            — the disbursement was recorded (``paidAt`` set)

2. ``upcomingShifts`` — up to 25 approved/confirmed future shifts for that BA
   within the same tenant over the next 60 days, soonest-first, with a 1-tap
   signed ``.ics`` download link (``icsDownloadUrl``) and direct event check-in
   code (``eventCode``) when available.

3. ``calendarFeed`` — when the ambassador has a linked ``user_id``, signed live
   personal BA calendar subscription URLs (``icsUrl``, ``webcalUrl``,
   ``googleCalendarUrl``) powered by ``tenants/calendar/ical.py`` (``SCOPE_BA``).

Deliberately NO dollar amounts: the check-in identity is a phone number, not a
login, so anything returned here is visible to whoever can type that number.
Hours, schedule, and status are low-risk; rates and pay are not.

Pure-sync, read-only — safe to call from the public sync views.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz

from django.db.models import Q
from django.utils import timezone as dj_tz

STATUS_PENDING = "pending_review"
STATUS_CONFIRMED = "confirmed"
STATUS_HOURS_APPROVED = "hours_approved"
STATUS_PAID = "paid"

UPCOMING_STATUS_CONFIRMED = "confirmed"
UPCOMING_STATUS_ASSIGNED = "assigned"
UPCOMING_WINDOW_DAYS = 60
UPCOMING_LIMIT = 25

_EXCLUDED_UPCOMING_SLUGS = ("archived", "completed", "done")


def _status_slug(obj) -> str:
    return (getattr(getattr(obj, "status", None), "slug", None) or "").strip().lower()


def _utc_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_tz.utc)
    return value.astimezone(dt_tz.utc)


def _format_shift_iso(dt, ev) -> str | None:
    """ISO-8601 datetime string in the venue's timezone when resolvable, else UTC."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        aware = _utc_dt(dt)
        tz_row = (
            getattr(ev, "timezone", None)
            if getattr(ev, "timezone_id", None)
            else None
        )
        if tz_row is not None:
            from utils.tz import resolve_zoneinfo

            zi = resolve_zoneinfo(tz_row)
            if zi is not None:
                return aware.astimezone(zi).isoformat()
        return aware.isoformat()
    if hasattr(dt, "isoformat"):
        return dt.isoformat()
    return str(dt)


def _event_upcoming_date(ev) -> date | None:
    from ambassadors.checkin_web import event_calendar_date
    from events.venue_day import venue_local_date

    if getattr(ev, "start_time", None) is not None:
        return venue_local_date(ev)
    return event_calendar_date(ev)


def _upcoming_event_code(ev, now_dt: datetime) -> str | None:
    raw = (getattr(ev, "walkup_code", None) or "").strip()
    if not raw:
        return None
    expires_at = getattr(ev, "walkup_code_expires_at", None)
    if expires_at is not None and isinstance(expires_at, datetime):
        if _utc_dt(expires_at) <= _utc_dt(now_dt):
            return None
    return raw


def _upcoming_venue_name(ev, tenant) -> str:
    from ambassadors.checkin_web import (
        is_unbranded_photos_only_checkin,
        scrub_unbranded_checkin_text,
    )

    req = getattr(ev, "request", None) if getattr(ev, "request_id", None) else None
    retailer_name = (
        getattr(getattr(ev, "retailer", None), "name", None)
        or getattr(getattr(req, "retailer", None), "name", None)
        or getattr(req, "retailer_name", None)
        or ""
    ).strip()
    ev_name = (getattr(ev, "name", None) or "").strip()
    venue_name = ev_name or retailer_name or "Shift"
    if is_unbranded_photos_only_checkin(tenant):
        venue_name = (
            scrub_unbranded_checkin_text(venue_name)
            or scrub_unbranded_checkin_text(getattr(ev, "address", None))
            or "Shift"
        )
    return venue_name


def _build_ba_calendar_feed(ambassador, *, request=None) -> dict | None:
    """Mint signed personal live BA calendar feed URLs when ``ambassador.user_id`` is set."""
    user_id = getattr(ambassador, "user_id", None)
    if not user_id:
        return None
    user_obj = getattr(ambassador, "user", None)
    if user_obj is not None and not getattr(user_obj, "is_active", True):
        return None
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    if uid <= 0:
        return None

    try:
        from tenants.calendar.ical import (
            SCOPE_BA,
            build_calendar_feed_urls,
            get_user_ical_token_version,
            make_calendar_feed_token,
        )

        try:
            version = get_user_ical_token_version(uid)
        except Exception:  # noqa: BLE001 — fallback to v1 only if prefs lookup fails
            version = 1
        token = make_calendar_feed_token(
            uid,
            SCOPE_BA,
            tenant_id=None,
            version=version,
        )
        ics_url, webcal_url, google_calendar_url = build_calendar_feed_urls(
            token, request=request
        )
        return {
            "icsUrl": ics_url,
            "webcalUrl": webcal_url,
            "googleCalendarUrl": google_calendar_url,
        }
    except Exception:  # noqa: BLE001 — never fail shift history if signing fails
        return None


def upcoming_bookings_queryset(
    *,
    ambassador,
    tenant,
    today: date,
    upcoming_days: int = UPCOMING_WINDOW_DAYS,
):
    """Single batched queryset of approved future bookings within ``tenant``."""
    from ambassadors.models import AmbassadorEvent
    from events.cancelled import active_event_q

    lo_day = today - timedelta(days=1)
    hi_day = today + timedelta(days=upcoming_days + 1)
    lo_dt = datetime(lo_day.year, lo_day.month, lo_day.day, tzinfo=dt_tz.utc)
    hi_dt = datetime(hi_day.year, hi_day.month, hi_day.day, tzinfo=dt_tz.utc)

    return (
        AmbassadorEvent.objects.filter(
            active_event_q("event__"),
            ~Q(event__status__slug__in=_EXCLUDED_UPCOMING_SLUGS),
            ~Q(event__request__status__slug__in=_EXCLUDED_UPCOMING_SLUGS),
            ambassador=ambassador,
            event__tenant=tenant,
            is_approved=True,
            event__co_activation_host__isnull=True,
        )
        .filter(
            Q(event__start_time__gte=lo_dt, event__start_time__lt=hi_dt)
            | Q(
                event__start_time__isnull=True,
                event__date__gte=lo_dt,
                event__date__lt=hi_dt,
            )
        )
        .select_related(
            "event",
            "event__retailer",
            "event__location",
            "event__location__state",
            "event__state",
            "event__timezone",
            "event__status",
            "event__request",
            "event__request__status",
            "event__request__retailer",
        )
        .order_by("event__start_time", "event__date", "id")
    )


def shift_history_for(
    *,
    ambassador,
    tenant,
    days: int = 60,
    limit: int = 30,
    upcoming_days: int = UPCOMING_WINDOW_DAYS,
    upcoming_limit: int = UPCOMING_LIMIT,
    request=None,
) -> dict:
    """Recent shifts (newest first), upcoming shifts (soonest first), and
    personal BA calendar feed URLs for ``ambassador`` within ``tenant``."""
    from ambassadors.attendance_hours import clock_facts, worked_hours
    from ambassadors.checkin_web import (
        event_calendar_date,
        is_unbranded_photos_only_checkin,
        scrub_unbranded_checkin_text,
    )
    from ambassadors.models import AmbassadorEvent
    from events.cancelled import event_is_called_off
    from events.market import market_for
    from events.models import PayrollApproval
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap
    from tenants.calendar.ical import build_event_ics_url

    empty = {
        "shifts": [],
        "totalHours": 0.0,
        "windowDays": days,
        "upcomingShifts": [],
        "calendarFeed": None,
    }
    if ambassador is None or tenant is None:
        return empty

    now_dt = dj_tz.now()
    today = dj_tz.localdate()
    max_upcoming_day = today + timedelta(days=upcoming_days)
    cutoff = now_dt - timedelta(days=days)

    bookings = list(
        AmbassadorEvent.objects.filter(
            ambassador=ambassador,
            event__tenant=tenant,
            event__date__gte=cutoff,
        )
        .select_related("event")
        .order_by("-event__date", "-id")[: limit * 2]
    )
    upcoming_bookings = list(
        upcoming_bookings_queryset(
            ambassador=ambassador,
            tenant=tenant,
            today=today,
            upcoming_days=upcoming_days,
        )[: upcoming_limit * 2]
    )

    history_event_ids = [b.event_id for b in bookings if getattr(b, "event_id", None)]
    upcoming_event_ids = [
        b.event_id for b in upcoming_bookings if getattr(b, "event_id", None)
    ]
    all_event_ids = sorted(set(history_event_ids) | set(upcoming_event_ids))

    calendar_feed = _build_ba_calendar_feed(ambassador, request=request)

    if not all_event_ids:
        return {
            "shifts": [],
            "totalHours": 0.0,
            "windowDays": days,
            "upcomingShifts": [],
            "calendarFeed": calendar_feed,
        }

    # Shifts staff dismissed as owing no recap: the BA is not told one is
    # needed. One query for the page.
    from recaps.dismissals import DismissedLookup

    dismissed = DismissedLookup(history_event_ids) if history_event_ids else None
    facts = clock_facts(all_event_ids)
    filed_event_ids: set[int] = set(
        CustomRecap.objects.filter(
            ambassador_id=ambassador.id,
            event_id__in=all_event_ids,
        )
        .filter(custom_filed_q())
        .values_list("event_id", flat=True)
    ) | set(
        Recap.objects.filter(
            ambassador_id=ambassador.id,
            event_id__in=all_event_ids,
        )
        .filter(legacy_filed_q())
        .values_list("event_id", flat=True)
    )
    approvals = (
        list(PayrollApproval.objects.filter(tenant=tenant, ambassador=ambassador))
        if history_event_ids
        else []
    )

    out: list[dict] = []
    total = 0.0
    seen: set[int] = set()
    for b in bookings:
        ev = b.event
        if ev is None or ev.id in seen:
            continue
        seen.add(ev.id)
        f = facts.get((ev.id, ambassador.id))
        has_clock = bool(f and f.get("first_in"))
        recap_filed = ev.id in filed_event_ids
        # Only shifts the BA clocked, or where a recap was already filed
        # without a clock punch — a bare booking with neither is a schedule
        # entry, not history.
        if not has_clock and not recap_filed:
            continue

        if has_clock:
            hours, estimated = worked_hours(f, None)
            on_clock = f.get("latest_kind") == "clock_in"
            clock_in_at = f["first_in"].isoformat() if f.get("first_in") else None
            clock_out_at = (
                f["last_out"].isoformat()
                if f.get("last_out") and not on_clock
                else None
            )
            emit_hours = None if on_clock or estimated else hours
            if hours is not None and not on_clock:
                total += hours
        else:
            on_clock = False
            clock_in_at = None
            clock_out_at = None
            emit_hours = None

        cal = event_calendar_date(ev)

        status = STATUS_CONFIRMED if b.is_approved else STATUS_PENDING
        paid_at = None
        if b.is_approved and cal is not None:
            for ap in approvals:
                if ap.period_start <= cal <= ap.period_end:
                    status = STATUS_HOURS_APPROVED
                    if ap.paid_at:
                        status = STATUS_PAID
                        paid_at = ap.paid_at.isoformat()
                        break

        raw_name = ev.name or ""
        if is_unbranded_photos_only_checkin(tenant):
            raw_name = (
                scrub_unbranded_checkin_text(raw_name)
                or scrub_unbranded_checkin_text(ev.address)
                or "Shift"
            )
        out.append(
            {
                "eventDate": cal.isoformat() if cal else None,
                "name": raw_name,
                "address": ev.address or "",
                "clockInAt": clock_in_at,
                "clockOutAt": clock_out_at,
                "onTheClock": on_clock,
                "hours": emit_hours,
                "status": status,
                "paidAt": paid_at,
                "recapFiled": recap_filed,
                "recapDismissed": (
                    dismissed.covers(ev.id, ambassador.id) if dismissed else False
                ),
                "noClock": not has_clock,
            }
        )
        if len(out) >= limit:
            break

    # Upcoming approved future shifts within the next ``upcoming_days`` days.
    tenant_pk = getattr(tenant, "id", None)
    upcoming_candidates: list[tuple[tuple, dict]] = []
    seen_upcoming: set[int] = set()
    for b in upcoming_bookings:
        if not getattr(b, "is_approved", False):
            continue
        ev = getattr(b, "event", None)
        if ev is None or getattr(ev, "id", None) is None:
            continue
        ev_id = int(ev.id)
        if ev_id in seen_upcoming:
            continue
        seen_upcoming.add(ev_id)

        ev_tid = getattr(ev, "tenant_id", None)
        if ev_tid is not None and tenant_pk is not None and ev_tid != tenant_pk:
            continue
        if getattr(ev, "co_activation_host_id", None) is not None:
            continue
        if event_is_called_off(ev):
            continue
        if _status_slug(ev) in _EXCLUDED_UPCOMING_SLUGS:
            continue
        req = getattr(ev, "request", None) if getattr(ev, "request_id", None) else None
        if req is not None and _status_slug(req) in _EXCLUDED_UPCOMING_SLUGS:
            continue

        # Exclude shifts already completed (clocked out) or recap-filed.
        if ev_id in filed_event_ids:
            continue
        f = facts.get((ev_id, ambassador.id))
        if f and f.get("latest_kind") == "clock_out":
            continue

        ev_day = _event_upcoming_date(ev)
        if ev_day is None or ev_day < today or ev_day > max_upcoming_day:
            continue

        start_dt = getattr(ev, "start_time", None) or getattr(req, "start_time", None)
        end_dt = (
            getattr(ev, "new_end_time", None)
            or getattr(ev, "end_time", None)
            or getattr(req, "end_time", None)
        )
        mkt = market_for(ev)
        ev_uuid = getattr(ev, "uuid", None)
        ics_download_url: str | None = None
        try:
            ics_download_url = build_event_ics_url(ev_id, request=request)
        except Exception:  # noqa: BLE001
            ics_download_url = None

        entry = {
            "eventUuid": str(ev_uuid) if ev_uuid else "",
            "eventCode": _upcoming_event_code(ev, now_dt),
            "date": ev_day.isoformat(),
            "startTime": _format_shift_iso(start_dt, ev),
            "endTime": _format_shift_iso(end_dt, ev),
            "venueName": _upcoming_venue_name(ev, tenant),
            "address": (getattr(ev, "address", None) or "").strip(),
            "city": mkt.city or "",
            "state": mkt.state_code or "",
            "status": (
                UPCOMING_STATUS_CONFIRMED
                if getattr(b, "confirmed_at", None) is not None
                else UPCOMING_STATUS_ASSIGNED
            ),
            "icsDownloadUrl": ics_download_url,
        }
        sort_ts = (
            _utc_dt(start_dt).timestamp()
            if isinstance(start_dt, datetime)
            else float("inf")
        )
        upcoming_candidates.append(((ev_day, sort_ts, ev_id), entry))

    upcoming_candidates.sort(key=lambda pair: pair[0])
    upcoming_out = [entry for _, entry in upcoming_candidates[:upcoming_limit]]

    return {
        "shifts": out,
        "totalHours": round(total, 2),
        "windowDays": days,
        "upcomingShifts": upcoming_out,
        "calendarFeed": calendar_feed,
    }
