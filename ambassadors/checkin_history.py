"""Shift history for the public web check-in — "what happened to my hours?".

After clock-out the check-in page used to show only the in/out times, so every
"did my hours go through?" / "when do I get paid?" question became a text to an
admin. ``shift_history_for`` gives a BA their own recent shifts for the link's
tenant with real worked hours and a plain status:

* ``pending_review``  — clocked, waiting for Ignite to confirm the walk-up
* ``confirmed``       — an admin confirmed the shift (it counts toward payroll)
* ``hours_approved``  — the pay period containing it was approved
* ``paid``            — the disbursement was recorded (``paidAt`` set)

Deliberately NO dollar amounts: the check-in identity is a phone number, not a
login, so anything returned here is visible to whoever can type that number.
Hours and status are low-risk; rates and pay are not.

Pure-sync, read-only — safe to call from the public sync views.
"""
from __future__ import annotations

from datetime import timedelta

from django.utils import timezone as dj_tz

STATUS_PENDING = "pending_review"
STATUS_CONFIRMED = "confirmed"
STATUS_HOURS_APPROVED = "hours_approved"
STATUS_PAID = "paid"


def shift_history_for(*, ambassador, tenant, days: int = 60, limit: int = 30) -> dict:
    """Recent shifts for ``ambassador`` within ``tenant`` (newest first)."""
    from ambassadors.attendance_hours import clock_facts, worked_hours
    from ambassadors.checkin_web import (
        event_calendar_date,
        is_unbranded_photos_only_checkin,
        scrub_unbranded_checkin_text,
    )
    from ambassadors.models import AmbassadorEvent
    from events.models import PayrollApproval
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    empty = {"shifts": [], "totalHours": 0.0, "windowDays": days}
    if ambassador is None or tenant is None:
        return empty

    cutoff = dj_tz.now() - timedelta(days=days)
    bookings = list(
        AmbassadorEvent.objects.filter(
            ambassador=ambassador,
            event__tenant=tenant,
            event__date__gte=cutoff,
        )
        .select_related("event")
        .order_by("-event__date", "-id")[: limit * 2]
    )
    if not bookings:
        return empty

    event_ids = [b.event_id for b in bookings]
    # Shifts staff dismissed as owing no recap: the BA is not told one is
    # needed. One query for the page.
    from recaps.dismissals import DismissedLookup

    dismissed = DismissedLookup(event_ids)
    facts = clock_facts(event_ids)
    filed_event_ids: set[int] = set(
        CustomRecap.objects.filter(
            ambassador_id=ambassador.id,
            event_id__in=event_ids,
        )
        .filter(custom_filed_q())
        .values_list("event_id", flat=True)
    ) | set(
        Recap.objects.filter(
            ambassador_id=ambassador.id,
            event_id__in=event_ids,
        )
        .filter(legacy_filed_q())
        .values_list("event_id", flat=True)
    )
    approvals = list(
        PayrollApproval.objects.filter(tenant=tenant, ambassador=ambassador)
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
                "recapDismissed": dismissed.covers(ev.id, ambassador.id),
                "noClock": not has_clock,
            }
        )
        if len(out) >= limit:
            break

    return {"shifts": out, "totalHours": round(total, 2), "windowDays": days}
