"""Alert eligible BAs when a shift is dropped (an OpenShift opens up).

The fill half of shift-swap closes the loop only if eligible BAs *learn*
a shift opened — this fans out a push to them. It runs as a wall-clock
cron (hit via `/internal/cron/send-open-shift-alerts`), NOT inline in the
drop request: there's no RQ worker in prod (see #270), and fanning out to
every eligible BA inline would stall the drop mutation. Each person hears
about an OpenShift once: that is written down before the message goes
(`utils.send_once`), so a run that stops halfway is finished by the next one.
`notified_at` is stamped after the sweep; it stays empty while someone's
message was refused or got no answer. A later run then tries that person again,
five times over two hours (`RETRY_WAITS`), and an error is logged when that did
not help. An earlier message that may have arrived is not sent a second time.

A shift on a cancelled or deleted event is offered to nobody. Before each
person the shift is looked up again: once somebody has it, it is called off or
the night begins, the offers stop.

Eligibility mirrors the `myOpenShifts` board: future, unclaimed, brand the
BA has worked with, not the dropper, not already on the event, and a login
that was not removed. A person can have two profiles with one phone number, so
the number decides who the dropper, the booked and the already told are, and
the email goes to the first real address on any of them. When the event has coordinates, a proximity gate
(same radius as the new-gig-nearby push) keeps it relevant; otherwise the
whole worked-with-brand pool is alerted, capped per shift. Respects the
BA's "gigs" push preference (kind="open_shift" → gigs category).

With TEXT_QUIET_HOURS_ENABLED an alert (text and email) waits from 9 PM to 8 AM
where the shift is, unless the shift starts within 3 hours. So one that starts
at 7 AM and opens up overnight is offered from 4 AM.

A run stops after MAX_SECONDS. The next run goes on with the people who were
not told yet.

Usage::
    python manage.py send_open_shift_alerts
    python manage.py send_open_shift_alerts --radius-miles 40 --max-per-shift 150
    python manage.py send_open_shift_alerts --dry-run
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta
import logging
import time
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from ambassadors.models import OpenShift
from events.cancelled import active_event_q

logger = logging.getLogger(__name__)

DEFAULT_RADIUS_MILES = 30.0
DEFAULT_MAX_PER_SHIFT = 200
# A shift that starts this soon is offered at any hour.
URGENT = timedelta(hours=3)
# Five more steps share the ten-minute job with this one (ShiftOpsTickView).
MAX_SECONDS = 240


def open_shifts(now: datetime):
    """Given-up shifts that nobody took or heard about, on events that go on."""
    return OpenShift.objects.select_related(
        "event", "event__state", "event__tenant", "event__timezone"
    ).filter(
        active_event_q(),
        claimed_at__isnull=True,
        notified_at__isnull=True,
        event__start_time__gt=now,
    )


def profiles_for(open_shift, booked: set[int]):
    """Everyone who has worked for the brand, is booked on the event or gave
    the shift up."""
    from ambassadors.models import Ambassador, AmbassadorEvent

    worked = AmbassadorEvent.objects.filter(event__tenant_id=open_shift.event.tenant_id)
    return (
        Ambassador.objects.filter(
            Q(id__in=worked.values("ambassador_id"))
            | Q(id__in=booked)
            | Q(user_id=open_shift.released_by_id, user__isnull=False)
        )
        .select_related("user")
        .order_by("id")
    )


def people_to_offer(open_shift) -> list[tuple[Any, int]]:
    """Who has worked for the brand and can still take the shift, each with the
    lowest profile id that has the same phone number. That id is the same
    whichever profile of a person comes first."""
    from ambassadors.models import AmbassadorEvent
    from ambassadors.shift_sms import normalize_us_phone

    booked = set(
        AmbassadorEvent.objects.filter(event_id=open_shift.event_id).values_list(
            "ambassador_id", flat=True
        )
    )
    profiles = list(profiles_for(open_shift, booked))
    first_with: dict[str, int] = {}
    busy: set[int] = set()
    people: list[tuple[Any, int]] = []
    for person in profiles:
        phone = normalize_us_phone(person.phone) or f"no phone {person.pk}"
        first = first_with.setdefault(phone, person.pk)
        if person.pk in booked or person.user_id == open_shift.released_by_id:
            busy.add(first)
        people.append((person, first))
    return [
        (person, first)
        for person, first in people
        if first not in busy and getattr(person.user, "is_active", True)
    ]


class Command(BaseCommand):
    help = "Push eligible BAs when a shift is dropped (open-shift alerts)."

    def add_arguments(self, parser):
        parser.add_argument("--radius-miles", type=float, default=DEFAULT_RADIUS_MILES)
        parser.add_argument("--max-per-shift", type=int, default=DEFAULT_MAX_PER_SHIFT)
        parser.add_argument("--open-shift-id", type=int, default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        from ambassadors.models import PushDevice
        from ambassadors.push import _send_push_to_user_sync
        from ambassadors.reliability import (
            NEUTRAL_SORT_SCORE,
            reliability_for_users,
        )
        from ambassadors.shift_sms import _event_zone, quiet_now
        from staffing.cascade import _send_email_fail_open, _send_sms_fail_open
        from utils.ambassador_sign_in import SUPPORT_TEXT_NUMBER
        from utils.mailer import valid_recipient_emails
        from utils.send_once import (
            RETRY_WAITS,
            claim,
            is_last_try,
            not_sure,
            release,
            sending,
            will_be_tried_again,
        )

        try:
            from ambassadors.staffing import _haversine_miles
        except Exception:  # pragma: no cover - defensive import
            _haversine_miles = None  # type: ignore

        radius = float(opts["radius_miles"])
        max_per_shift = int(opts["max_per_shift"])
        open_shift_id = opts.get("open_shift_id")
        dry_run = bool(opts["dry_run"])
        now = timezone.now()
        now_iso = now.isoformat()
        stop_at = time.monotonic() + MAX_SECONDS

        def night(ev, moment) -> bool:
            return ev.start_time - moment > URGENT and quiet_now(ev, moment)

        qs = open_shifts(now)
        if open_shift_id is not None:
            qs = qs.filter(pk=int(open_shift_id))
        rows = list(qs)
        if not rows:
            self.stdout.write("open-shift alerts: nothing to alert.")
            return

        device_user_ids = set(
            PushDevice.objects.filter(is_active=True).values_list(
                "user_id", flat=True
            )
        )

        total_sent = 0
        push_sent = 0
        sms_sent = 0
        email_sent = 0
        processed = 0
        held = 0
        out_of_time = False
        for os_row in rows:
            if out_of_time:
                break
            ev = os_row.event
            if night(ev, now):
                held += 1
                continue
            venue = (getattr(ev, "name", None) or "a shift").strip() or "a shift"
            tenant_name = (getattr(getattr(ev, "tenant", None), "name", None) or "Ignite").strip()
            ev_coords = getattr(ev, "coordinates", None)
            # Without a time zone the hour would be a guess, so don't print one.
            zone = _event_zone(ev)
            starts = ev.start_time.astimezone(zone or ZoneInfo("America/Chicago"))
            when = f"{starts:%a, %b %-d}" + (f" at {starts:%-I:%M %p}" if zone else "")
            # Nothing on the web takes a shift: the check-in link only clocks
            # people in. The push opens the app, where a tap does take it.
            by_text = f"Text {SUPPORT_TEXT_NUMBER} if you want it."

            # Reach ALL worked-with-brand BAs — mobile push users get push,
            # while web/walk-up BAs (without an active PushDevice) receive SMS
            # and/or email fallback so open shifts fill faster.
            candidates = people_to_offer(os_row)

            # Rank most-reliable-first so that when the fan-out is capped
            # (max_per_shift) the BAs most likely to actually show up are the
            # ones pinged. One batched set of grouped COUNTs for the whole pool
            # (no N+1); ties break on completed-shift count. New BAs sort at a
            # neutral rank — above known droppers, below proven-reliable.
            reliability = reliability_for_users([a.user_id for a, _ in candidates])
            candidates.sort(
                key=lambda c: (
                    reliability[c[0].user_id].sort_score
                    if c[0].user_id in reliability
                    else NEUTRAL_SORT_SCORE,
                    reliability[c[0].user_id].completed
                    if c[0].user_id in reliability
                    else 0,
                ),
                reverse=True,
            )

            same_person: dict[int, list[Any]] = {}
            for amb, offer_key in candidates:
                same_person.setdefault(offer_key, []).append(amb)

            sent_this = 0
            told_before = 0
            refused_this = 0
            given_up = 0
            try_again = False
            capped = False
            told: set[int] = set()
            for amb, offer_key in candidates:
                if offer_key in told:
                    continue
                if sent_this + told_before + refused_this >= max_per_shift:
                    capped = True
                    break

                amb_coords = getattr(amb, "coordinates", None)
                distance = None
                if _haversine_miles and ev_coords and amb_coords:
                    try:
                        distance = _haversine_miles(ev_coords, amb_coords)
                    except Exception:
                        distance = None
                if distance is not None:
                    if distance > radius:
                        continue
                    body = (
                        f"A shift opened up ~{int(round(distance))} mi away — "
                        f"{venue}, {when}."
                    )
                else:
                    body = f"A shift opened up — {venue}, {when}."

                told.add(offer_key)
                notice = None
                if not dry_run:
                    moment = timezone.now()
                    out_of_time = time.monotonic() > stop_at
                    if (
                        out_of_time
                        or night(ev, moment)
                        or not open_shifts(moment).filter(pk=os_row.pk).exists()
                    ):
                        try_again = True
                        break
                    message = ("open_shift_alert", f"{os_row.pk}:{offer_key}")
                    notice = claim(*message, tenant_id=ev.tenant_id, waits=RETRY_WAITS)
                    if notice is None:  # told, waiting for the next try, or given up
                        told_before += 1
                        try_again |= will_be_tried_again(
                            *message, RETRY_WAITS, tenant_id=ev.tenant_id
                        )
                        continue

                profiles = same_person[offer_key]
                on_app = next((p for p in profiles if p.user_id in device_user_ids), None)
                about = notice.params if notice is not None else {}
                delivered = False
                refused = False
                unsure = False

                if on_app is not None:
                    if dry_run:
                        delivered = True
                        push_sent += 1
                    else:
                        try:
                            sent_count = _send_push_to_user_sync(
                                on_app.user_id,
                                title="Open shift available",
                                body=f"{body} Tap to grab it before it's gone.",
                                data={
                                    "kind": "open_shift",
                                    "screen": "openshifts",
                                    "openShiftUuid": str(os_row.uuid),
                                    "eventUuid": str(getattr(ev, "uuid", "")),
                                },
                            )
                            if sent_count:
                                delivered = True
                                push_sent += 1
                        except Exception:
                            logger.warning(
                                "open-shift alert push failed amb=%s open_shift=%s",
                                amb.id, os_row.id,
                                exc_info=True,
                            )

                # SMS + Email fallback for web/walk-up BAs (or failed push)
                if not delivered:
                    ba_label = (
                        f"{getattr(amb.user, 'first_name', '')} {getattr(amb.user, 'last_name', '')}".strip()
                        or getattr(amb.user, "email", "")
                        or f"BA #{amb.id}"
                    )
                    sms_body = f"Ignite Open Shift ({tenant_name}): {body} {by_text}"
                    asked_at = timezone.now()
                    sms_res = _send_sms_fail_open(
                        phone=getattr(amb, "phone", None),
                        recipient_label=ba_label,
                        body=sms_body,
                        role="open_shift_fallback",
                        now_iso=now_iso,
                        dry_run=dry_run,
                        # A STOP on any of the profiles is for the number.
                        ambassador=next((p for p in profiles if p.sms_opt_out), amb),
                        maybe_sent=(
                            (about["text"], datetime.fromisoformat(about["text_at"]))
                            if "text" in about
                            else None
                        ),
                    )
                    unsure = bool(sms_res.get("may_have_gone_out"))
                    if unsure:
                        about = {"text": sms_body, "text_at": asked_at.isoformat()}
                    if sms_res.get("status") in {"sent", "dry_run"}:
                        delivered = True
                        sms_sent += 1
                    elif sms_res.get("status") in {
                        "failed", "held_opt_out_unknown", "held_maybe_sent"
                    }:
                        refused = True

                    reader, to_email = next(
                        (
                            (p, address)
                            for p in profiles
                            for address in valid_recipient_emails(
                                [getattr(p.user, "email", None) or ""]
                            )
                        ),
                        (amb, ""),
                    )
                    # A text that got no answer is not followed by an email: it
                    # may still arrive. After a server error it most likely won't.
                    still_coming = unsure and not sms_res.get("answered")
                    if not delivered and not still_coming and to_email:
                        with sending(notice) if notice is not None else nullcontext():
                            email_res = _send_email_fail_open(
                                to_email=to_email,
                                subject=f"Open shift available — {venue} ({tenant_name})",
                                body=(
                                    f"Hi {getattr(reader.user, 'first_name', None) or 'there'},\n\n"
                                    f"{body} {by_text}\n\n"
                                    "— Ignite Productions"
                                ),
                                role="open_shift_fallback",
                                now_iso=now_iso,
                                dry_run=dry_run,
                            )
                        if email_res.get("status") in {"sent", "dry_run"}:
                            delivered = True
                            email_sent += 1
                        elif email_res.get("may_have_gone_out"):
                            unsure = True
                        elif email_res.get("status") == "failed":
                            refused = True

                if delivered:
                    sent_this += 1
                    continue
                if notice is None:
                    continue
                if unsure:
                    not_sure(notice, **{k: about[k] for k in ("text", "text_at") if k in about})
                else:
                    release(notice, "Nothing went out.")
                if unsure or refused:
                    refused_this += 1
                    if is_last_try(notice, RETRY_WAITS):
                        given_up += 1
                    else:
                        try_again = True

            if capped:
                logger.info(
                    "open-shift alert capped at %s for open_shift=%s (pool larger)",
                    max_per_shift, os_row.id,
                )
            if given_up:
                # Staff get this one by email (utils.error_monitor).
                logger.error(
                    "Open shift %s: %s people could not be told about it in %s tries,"
                    " or nobody knows whether they were. Look for somebody by hand.",
                    os_row.pk,
                    given_up,
                    len(RETRY_WAITS) + 1,
                )
            if not dry_run and not try_again:
                os_row.notified_at = now
                os_row.save(update_fields=["notified_at"])
            total_sent += sent_this
            processed += 1

        verb = "would alert" if dry_run else "alerted"
        self.stdout.write(
            f"open-shift alerts: {verb} {total_sent} BA(s) across "
            f"{processed} open shift(s) (push={push_sent}, sms={sms_sent}, email={email_sent})"
            + (f"; {held} held until morning." if held else ".")
            + (" Out of time; the next run goes on." if out_of_time else "")
        )
