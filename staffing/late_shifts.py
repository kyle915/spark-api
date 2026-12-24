"""The email staff get when a booked ambassador is late or has not confirmed.

The scheduled check (``staffing.cascade.evaluate_noshow_cascades``) tells the
company's own staff and nobody else: no backup ambassador, no client system, and
nothing is saved where a client or the live board shows it. Asking backups stays
a person's decision, made with the live board's "Backup alert" button.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from html import escape

from django.conf import settings

from ambassadors.models import Ambassador, AmbassadorEvent, Attendance
from ambassadors.queries import _shift_time_labels
from ambassadors.shift_sms import _venue, normalize_us_phone
from events.live_board import NO_SHOW_GRACE_MIN
from events.outbound_policy import apply_outbound_policy
from pilot.webhook_cards import _admin_portal_base
from utils.abuse.models import AuditLogEntry
from utils.deep_links import with_tenant
from utils.graphql.permissions import is_ignite_domain_email
from utils.mailer import Envelope, Mailer
from utils.send_once import (
    NOBODY,
    RETRY_WAITS,
    SENT,
    already_sent,
    claim,
    is_last_try,
    send_claimed,
)

logger = logging.getLogger(__name__)

# How the email is written down (``utils.send_once``).
KIND = "late_shift_email"

# A check-in this long before the start still belongs to the shift.
EARLY_CHECK_IN = timedelta(hours=1)


def staff_addresses(tenant) -> list[str]:
    """The staff list, without any address that is not the company's own."""
    configured = getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", None) or []
    own = dict.fromkeys(a.strip().lower() for a in configured if is_ignite_domain_email(a))
    return apply_outbound_policy(list(own), tenant=tenant, merge_internal=False)


def message_key(booking: AmbassadorEvent) -> str:
    """One email for each person and shift, whatever is wrong with it.

    Only somebody who confirmed in time and still does not come is news again,
    since staff were told before that they had not confirmed.
    """
    start, confirmed = booking.event.start_time, booking.confirmed_at
    key = f"{booking.event.pk}:{booking.ambassador.pk}:{start:%Y-%m-%d}"
    return f"{key}:confirmed" if confirmed and confirmed < start else key


def recent_check_ins(brand_ids: set[int], since: datetime, now: datetime):
    """Who checked in for these brands, wherever it was."""
    return (
        Attendance.objects.filter(
            event__tenant_id__in=brand_ids,
            ambassador_id__isnull=False,
            clock_time__gte=since,
            clock_time__lte=now,
        )
        .exclude(source__name="clock_out")
        .values_list(
            "ambassador_id",
            "ambassador__phone",
            "event_id",
            "event__tenant_id",
            "clock_time",
        )
    )


def booked_shifts(ambassador_ids: set[int], event_ids: set[int]):
    """Which of these events these people were booked on beforehand."""
    return (
        AmbassadorEvent.objects.filter(
            ambassador_id__in=ambassador_ids, event_id__in=event_ids
        )
        .exclude(source=AmbassadorEvent.SOURCE_WALKUP)
        .values_list("ambassador_id", "event_id")
    )


def checked_in_elsewhere(late: list[AmbassadorEvent], now: datetime) -> set[int]:
    """The bookings whose person did check in, but on an event of its own.

    A brand's standing check-in link opens a second event when the store is
    typed in a way that does not match the schedule. A check-in on another shift
    the person was booked for does not count.
    """
    if not late:
        return set()
    check_ins = list(
        recent_check_ins(
            {b.event.tenant_id for b in late},
            min(b.event.start_time for b in late) - EARLY_CHECK_IN,
            now,
        )
    )
    other_shifts = set(
        booked_shifts(
            {b.ambassador.pk for b in late},
            {event_id for _, _, event_id, _, _ in check_ins},
        )
    )
    here: set[int] = set()
    for booking in late:
        phone = normalize_us_phone(booking.ambassador.phone)
        for person_id, their_phone, event_id, brand_id, at in check_ins:
            if (
                brand_id == booking.event.tenant_id
                and at >= booking.event.start_time - EARLY_CHECK_IN
                and (booking.ambassador.pk, event_id) not in other_shifts
                and (
                    person_id == booking.ambassador.pk
                    or (phone and phone == normalize_us_phone(their_phone))
                )
            ):
                here.add(booking.pk)
                break
    return here


def _how_long(span: timedelta) -> str:
    hours, minutes = divmod(max(0, int(span.total_seconds() // 60)), 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes or not hours:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return " ".join(parts)


class LateShiftMailer(Mailer):
    """One email about one shift, for staff only."""

    def __init__(self, late: list[AmbassadorEvent], *, now: datetime):
        self.late = late
        self.event = late[0].event
        self.now = now

    def envelope(self) -> Envelope:
        event, tenant = self.event, self.event.tenant
        started = event.start_time <= self.now
        day, start, end = _shift_time_labels(event)
        clock = "store time" if event.timezone_id else "UTC"
        when = f"{day}, {start}" + (f" to {end}" if end else "") + f" ({clock})"
        store = _venue(event)
        address = (event.address or "").strip()
        base = _admin_portal_base()
        board = with_tenant(f"{base}/live-board", tenant)
        shift = with_tenant(f"{base}/event/view/{event.uuid}", tenant)

        problems = []
        for booking in self.late:
            user = booking.ambassador.user
            name = (user.get_full_name() if user else "").strip()
            problems.append(
                f"{name or 'The booked ambassador'} has not "
                + ("checked in." if started else "confirmed the shift.")
            )
        problems.append(
            f"The shift started {_how_long(self.now - event.start_time)} ago."
            if started
            else f"The shift starts in {_how_long(event.start_time - self.now)}."
        )
        steps = [
            "Call or text the ambassador. The live board has the phone number.",
            "If they cannot come, find somebody else for the shift."
            f" {NO_SHOW_GRACE_MIN} minutes after the start, the live board also shows"
            ' a "Backup alert" button, which asks backup ambassadors by text and email.',
        ]
        facts = [("Brand", tenant.name), ("Store", store), ("Address", address), ("When", when)]
        html = (
            "".join(f"<p style='margin:0 0 4px'><b>{escape(p)}</b></p>" for p in problems)
            + "<p style='margin:12px 0'>"
            + "<br>".join(f"{label}: {escape(text)}" for label, text in facts if text)
            + "</p><p style='margin:0 0 4px'><b>What to do</b></p><ol style='margin:0 0 12px'>"
            + "".join(f"<li>{escape(step)}</li>" for step in steps)
            + "</ol>"
            + f"<p><a href='{escape(board)}'>Open the live board</a><br>"
            + f"<a href='{escape(shift)}'>Open this shift</a></p>"
            + "<p style='color:#666'>Only staff get this email. Backup ambassadors"
            " and the client have not been told.</p>"
        )
        return Envelope(
            subject=(
                f"[Spark] {'Late' if started else 'Not confirmed'}:"
                f" {tenant.name}, {store}, {start}"
            ),
            html=html,
            to_emails=staff_addresses(tenant),
        )


def told_before(booking: AmbassadorEvent) -> bool:
    return already_sent(KIND, message_key(booking), tenant_id=booking.event.tenant_id)


def tell_staff(late: list[AmbassadorEvent], now: datetime) -> tuple[int, bool]:
    """Email staff about the people on one shift they have not heard about yet.

    Returns how many of ``late`` were news, and whether that email went out. One
    that did not is tried again for two hours (``RETRY_WAITS``), for as long as
    the person is late.
    """
    # Somebody booked twice on the shift is named once: the second claim of the
    # same key finds the first.
    news = [
        (entry, booking)
        for booking in late
        if (
            entry := claim(
                KIND,
                message_key(booking),
                tenant_id=booking.event.tenant_id,
                waits=RETRY_WAITS,
            )
        )
    ]
    if not news:
        return 0, False
    # An email that got no answer goes again with the words it had, "started 20
    # minutes ago" included: with other words it would be a second email.
    start = news[0][1].event.start_time
    before = {entry.params.get("written_at") for entry, _ in news}
    written_at = now
    if len(before) == 1 and (first := before.pop()):
        then = datetime.fromisoformat(first)
        if (start <= then) == (start <= now):
            written_at = then
    for entry, _ in news:
        entry.params["written_at"] = written_at.isoformat()
    mail = LateShiftMailer([booking for _, booking in news], now=written_at)
    try:
        outcome = send_claimed(
            [entry for entry, _ in news], mail.send_now, follow_words=True
        )
    except Exception as exc:  # noqa: BLE001 — the other shifts still get theirs
        logger.warning(
            "late-shift email not sent event=%s: %s", mail.event.pk, type(exc).__name__
        )
        if any(is_last_try(entry, RETRY_WAITS) for entry, _ in news):
            # Staff get this one by email (utils.error_monitor), hours later or not.
            logger.error(
                "Staff were not told that somebody is late or has not confirmed."
                " The email did not go out in %s tries. See the live board, event %s.",
                len(RETRY_WAITS) + 1,
                mail.event.pk,
            )
        return len(news), False
    if outcome == NOBODY:
        logger.warning(
            "late-shift email has nobody to go to: CHECKIN_HOURS_NOTIFY_EMAILS"
            " holds no company address"
        )
    return len(news), outcome == SENT


def told_since(since: datetime):
    """The emails about late people, the ones that did not go out included."""
    return AuditLogEntry.objects.filter(kind=KIND, created_at__gte=since).values_list(
        "operation", flat=True
    )


def check_ins_on(event_ids: set[int]):
    return Attendance.objects.filter(
        event_id__in=event_ids, ambassador_id__isnull=False
    ).values_list("ambassador_id", "ambassador__phone", "event_id")


def late_people(since: datetime) -> set[tuple[int, int]]:
    """``(ambassador id, event id)`` of everybody the check found late or not
    confirmed, and who did not check in after all. Web check-in keeps a separate
    profile per phone number, so the number counts too."""
    keys = (key.split(":") for key in told_since(since))
    late = {(int(who), int(event)) for event, who, *_ in keys}
    if not late:
        return late
    phones = dict(
        Ambassador.objects.filter(pk__in={who for who, _ in late}).values_list("pk", "phone")
    )
    came: set[tuple[int | str | None, int]] = set()
    for who, phone, event in check_ins_on({event for _, event in late}):
        came |= {(who, event), (normalize_us_phone(phone) or who, event)}
    return {
        (who, event)
        for who, event in late
        if (who, event) not in came
        and (normalize_us_phone(phones.get(who)), event) not in came
    }
