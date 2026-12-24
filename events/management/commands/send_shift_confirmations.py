"""
Day-before shift confirmations + morning-of unconfirmed alert.

The no-show problem: today the first signal an admin gets that a BA
isn't coming is a missed clock-in 15 minutes AFTER the activation was
supposed to start — far too late to staff a backup. This command moves
that signal to the day before, in two phases per run:

Phase A — confirmation request (~T-24h):
  For every approved active AmbassadorEvent whose event starts within
  `--lead-hours` (default 26) that hasn't been asked or confirmed yet,
  deliver a 1-tap confirmation request across every available channel:
    * Push notification (when the BA has an active PushDevice),
    * Quo SMS (when the BA has a valid US phone, hasn't opted out, and
      Quo SMS is configured), with a signed 1-tap confirm link, and/or
    * Confirmation email (via the house Resend/mailpit Mailer) with
      1-tap "Confirm Shift" and "Need to Release" links.
  Somebody who already checked in is not asked.
  Deduped via `confirmation_requested_at` — stamped just before the BA is
  asked, so two runs cannot both ask, and taken back when no channel
  (push, SMS, or email) got through, so the next run asks. That includes a
  message without a clear answer from the text or mail service: the next run
  looks for the text in Quo first, and gives the mail service the same email
  again, so neither arrives twice. BAs with no reachable channel stay
  unstamped; Phase B still watches them.
  A shift that moved to a later day is asked about again.

Phase B — unconfirmed alert (morning-of):
  For every approved row whose event starts within `--alert-hours`
  (default 4) still missing confirmed_at — and with no Attendance row
  proving the BA is already on site — email the Ignite team ONE digest
  ("these BAs never confirmed today's shifts") so they can chase or
  grab a backup from staffing suggestions while there's still time.
  Deduped via unconfirmed_alerted_at, stamped and taken back the same
  way. Rows asked less than an hour ago
  get a grace period before alerting (a late booking shouldn't page
  admins seconds after the BA was first asked).

Confirmation also flips automatically when the BA arrives / clocks in
(ambassadors.mutations._auto_confirm_on_attendance) — showing up IS
confirming.

Run hourly via `/internal/cron/shift-confirmations` (GHA cron, see
.github/workflows/shift-confirmations.yml). The 26h/4h windows are
wider than the hourly cadence on purpose so nothing slips between
runs; the stamps keep every send/alert to exactly one.

Usage:
    python manage.py send_shift_confirmations
    python manage.py send_shift_confirmations --lead-hours 26 --alert-hours 4
    python manage.py send_shift_confirmations --dry-run
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import F, Q
from django.utils import timezone

from events.cancelled import active_event_q

logger = logging.getLogger(__name__)

# Don't alert on a row the BA was only just asked about — give them a
# beat to answer the push before paging the Ignite team.
ALERT_GRACE = timedelta(hours=1)

# Asked longer before the start than this: the shift has moved since, and the
# question was about the old day. A run that asks further ahead (lead_hours)
# adds this margin to it.
OLD_QUESTION = timedelta(hours=36)
OLD_QUESTION_MARGIN = timedelta(hours=10)


def shifts_to_ask_about(now, lead_hours: int):
    """Booked shifts that start soon, whose ambassador was not asked yet."""
    from ambassadors.models import AmbassadorEvent

    old = max(OLD_QUESTION, timedelta(hours=lead_hours) + OLD_QUESTION_MARGIN)
    return (
        AmbassadorEvent.objects.select_related(
            "event", "event__tenant", "event__timezone", "event__retailer",
            "ambassador", "ambassador__user",
        )
        .filter(
            active_event_q(),
            Q(confirmation_requested_at__isnull=True)
            | Q(confirmation_requested_at__lt=F("event__start_time") - old),
            is_approved=True,
            event__isnull=False,
            confirmed_at__isnull=True,
            event__start_time__gt=now,
            event__start_time__lte=now + timedelta(hours=lead_hours),
        )
    )


class Command(BaseCommand):
    help = (
        "Day-before 'confirm you're in' push for approved shifts starting "
        "within --lead-hours (once per shift), plus a morning-of alert "
        "email to the Ignite team for still-unconfirmed shifts starting "
        "within --alert-hours. Run hourly from a cron runner."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--lead-hours",
            type=int,
            default=26,
            help="Ask for confirmation on shifts starting within this many "
                 "hours (default 26 — covers T-24h with an hourly cron, and "
                 "sweeps up late bookings on the next run).",
        )
        parser.add_argument(
            "--alert-hours",
            type=int,
            default=4,
            help="Alert the Ignite team about unconfirmed shifts starting "
                 "within this many hours (default 4).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log what would be sent, but send nothing and stamp nothing.",
        )

    def handle(self, *args, **opts):
        from ambassadors.models import AmbassadorEvent, Attendance, PushDevice
        from ambassadors.push import _send_push_to_user_sync
        from ambassadors.shift_sms import (
            _record_opt_out,
            is_opt_out_error,
            normalize_us_phone,
            quo_has_text,
            quo_says_opted_out,
            send_quo_sms,
            sms_configured,
        )
        from events.models import EventConfirmation
        from jobboard.models import JobBoardBooking
        from jobboard.release import shift_release_url_for
        from staffing.cascade import _email_configured
        from staffing.rescue import mint_shift_confirm_token, shift_confirm_url
        from utils.db import write_through_a_drop
        from utils.mailer import is_placeholder_recipient_email, same_message
        from utils.mobile_app import mobile_app_enabled

        lead_hours = max(1, int(opts["lead_hours"]))
        alert_hours = max(1, int(opts["alert_hours"]))
        dry = bool(opts["dry_run"])

        now = timezone.now()

        def not_there_yet(rows: list) -> list:
            """Without the people a check-in already shows on site."""
            on_site = set(
                Attendance.objects.filter(
                    event_id__in={r.event_id for r in rows}
                ).values_list("ambassador_id", "event_id")
            )
            return [r for r in rows if (r.ambassador_id, r.event_id) not in on_site]

        # ---------- Phase A: confirmation requests ----------
        rosters = not_there_yet(list(shifts_to_ask_about(now, lead_hours)))

        device_user_ids = set(
            PushDevice.objects.filter(is_active=True).values_list(
                "user_id", flat=True
            )
        )

        # Batch-load JobBoardBooking / EventConfirmation rows so "Need to
        # Release" links can point directly to the BA's release page (0 N+1).
        ae_ids = [r.id for r in rosters]
        booking_by_ae: dict[int, JobBoardBooking] = {}
        conf_by_ae: dict[int, EventConfirmation] = {}
        if ae_ids:
            for b in (
                JobBoardBooking.objects.select_related("tenant", "confirmation")
                .filter(ambassador_event_id__in=ae_ids, cancelled_at__isnull=True)
            ):
                if b.ambassador_event_id and b.ambassador_event_id not in booking_by_ae:
                    booking_by_ae[b.ambassador_event_id] = b
            for c in (
                EventConfirmation.objects.select_related("tenant")
                .filter(ambassador_event_id__in=ae_ids, cancelled_at__isnull=True)
                .order_by("-id")
            ):
                if c.ambassador_event_id and c.ambassador_event_id not in conf_by_ae:
                    conf_by_ae[c.ambassador_event_id] = c

        app_on = mobile_app_enabled()
        sms_ready = sms_configured()
        email_ready = _email_configured()

        asked = 0
        stamped = 0
        unreachable = 0
        failed = 0
        for r in rosters:
            amb = r.ambassador
            user = getattr(amb, "user", None)
            user_id = getattr(amb, "user_id", None)

            has_push = app_on and bool(user_id and user_id in device_user_ids)
            phone = normalize_us_phone(getattr(amb, "phone", None))
            can_sms = bool(
                phone
                and sms_ready
                and not getattr(amb, "sms_opt_out", False)
            )
            email = (getattr(user, "email", None) or "").strip()
            can_email = bool(
                email
                and email_ready
                and not is_placeholder_recipient_email(email)
            )

            if not has_push and not can_sms and not can_email:
                unreachable += 1
                continue

            token = mint_shift_confirm_token(
                r.id, r.ambassador_id, at=r.event.start_time - timedelta(days=2)
            )
            confirm_url = shift_confirm_url(token)

            release_url = ""
            booking = booking_by_ae.get(r.id)
            conf = (
                getattr(booking, "confirmation", None) if booking is not None else None
            ) or conf_by_ae.get(r.id)
            if booking is not None or conf is not None:
                try:
                    release_url = shift_release_url_for(
                        booking=booking, confirmation=conf
                    )
                except Exception:  # noqa: BLE001 — fallback below
                    release_url = ""
            if not release_url:
                release_url = f"{confirm_url}?action=release"

            body = self._compose_body(r.event)
            if dry:
                channels = [
                    ch
                    for ch, ok in (
                        ("push", has_push),
                        ("sms", can_sms),
                        ("email", can_email),
                    )
                    if ok
                ]
                self.stdout.write(
                    f"[dry-run] ask amb={r.ambassador_id} user={user_id} "
                    f"event={r.event_id} channels={','.join(channels)} "
                    f"start={getattr(r.event, 'start_time', None)} :: {body} "
                    f"confirm={confirm_url}"
                )
                asked += 1
                continue

            # Another run may have asked, or the BA confirmed, since the list
            # was read.
            if not AmbassadorEvent.objects.filter(
                pk=r.id,
                confirmation_requested_at=r.confirmation_requested_at,
                confirmed_at__isnull=True,
            ).update(confirmation_requested_at=now, unconfirmed_alerted_at=None):
                continue

            delivered = False
            had_failure = False

            # 1) Push channel (if BA has an active PushDevice)
            if has_push:
                try:
                    _send_push_to_user_sync(
                        user_id,
                        title="Confirm your shift",
                        body=body,
                        # kind=shift_confirmation is deliberately NOT a mutable
                        # preference category (ambassadors.push._push_category)
                        # — it's transactional, like "you got booked". The
                        # uuids let the mobile tap handler deep-link straight
                        # to the shift detail's confirm button.
                        data={
                            "kind": "shift_confirmation",
                            "screen": "shifts",
                            "eventUuid": str(getattr(r.event, "uuid", "")),
                            "ambassadorEventUuid": str(r.uuid),
                            "confirmUrl": confirm_url,
                        },
                    )
                    delivered = True
                except Exception:
                    # Best-effort, WARNING (not ERROR) so transient per-BA
                    # failures do not page the error monitor.
                    logger.warning(
                        "shift confirmation push failed amb=%s event=%s",
                        r.ambassador_id, r.event_id,
                        exc_info=True,
                    )
                    had_failure = True

            # 2) Quo SMS channel (primary path for field/web BAs with phones)
            if can_sms and phone:
                first_ask = r.event.start_time - timedelta(hours=lead_hours)
                try:
                    sms_body = self._compose_sms(
                        r.event, ambassador=amb, confirm_url=confirm_url
                    )
                    if quo_says_opted_out(phone):
                        _record_opt_out(amb)
                    elif quo_has_text(phone, sms_body, first_ask):
                        delivered = True  # by an earlier run that got no answer
                    else:
                        send_quo_sms(to=phone, body=sms_body)
                        delivered = True
                except Exception as exc:
                    # No text goes out while Quo cannot be read.
                    if is_opt_out_error(exc):
                        _record_opt_out(amb)
                    logger.warning(
                        "shift confirmation SMS failed amb=%s event=%s",
                        r.ambassador_id, r.event_id,
                        exc_info=True,
                    )
                    had_failure = True

            # 3) Email channel with 1-tap Confirm Shift & Need to Release links
            if can_email:
                try:
                    with same_message(f"shift-confirm:{r.id}:{r.event.start_time}"):
                        sent = self._send_confirmation_email(
                            r,
                            to_email=email,
                            confirm_url=confirm_url,
                            release_url=release_url,
                        )
                    if sent:
                        delivered = True
                    else:
                        had_failure = True
                except Exception:
                    logger.warning(
                        "shift confirmation email failed amb=%s event=%s",
                        r.ambassador_id, r.event_id,
                        exc_info=True,
                    )
                    had_failure = True

            if delivered:
                asked += 1
                stamped += 1
                continue
            write_through_a_drop(
                AmbassadorEvent.objects.filter(pk=r.id).update,
                confirmation_requested_at=r.confirmation_requested_at,
            )
            if had_failure:
                failed += 1
            else:
                unreachable += 1

        # ---------- Phase B: morning-of unconfirmed alert ----------
        alert_end = now + timedelta(hours=alert_hours)
        at_risk = list(
            AmbassadorEvent.objects
            .select_related(
                "event", "event__timezone",
                "ambassador", "ambassador__user",
            )
            .filter(
                active_event_q(),
                is_approved=True,
                event__isnull=False,
                confirmed_at__isnull=True,
                unconfirmed_alerted_at__isnull=True,
                event__start_time__gt=now,
                event__start_time__lte=alert_end,
            )
            .order_by("event__start_time", "event_id")
        )

        # Grace: a row asked < 1h ago hasn't had a fair chance to answer.
        # (Includes rows Phase A stamped seconds ago in THIS run.) Rows
        # never asked at all — unreachable BAs — alert immediately: that's
        # exactly the risk the Ignite team needs to see.
        grace_cut = now - ALERT_GRACE
        at_risk = [
            r for r in at_risk
            if r.confirmation_requested_at is None
            or r.confirmation_requested_at <= grace_cut
        ]

        at_risk = not_there_yet(at_risk)

        if not dry:
            at_risk = [
                r for r in at_risk
                if AmbassadorEvent.objects.filter(
                    pk=r.id, unconfirmed_alerted_at__isnull=True
                ).update(unconfirmed_alerted_at=now)
            ]
        alerted = 0
        if at_risk:
            shifts = ",".join(f"{r.id}@{r.event.start_time}" for r in at_risk)
            with same_message(f"unconfirmed-shifts:{shifts}"):
                told = self._send_alert(at_risk, dry=dry)
            if told:
                alerted = len(at_risk)
            elif not dry:
                write_through_a_drop(
                    AmbassadorEvent.objects.filter(id__in=[r.id for r in at_risk]).update,
                    unconfirmed_alerted_at=None,
                )

        self.stdout.write(
            f"shift confirmations: asked {asked} "
            f"({stamped} stamped, {unreachable} unreachable, "
            f"{failed} failed) of "
            f"{len(rosters)} in the {lead_hours}h window; alerted on "
            f"{alerted} unconfirmed row(s) in the {alert_hours}h window."
        )

    # ---------- helpers ----------

    @staticmethod
    def _compose_body(event) -> str:
        """"You're booked at {venue} — Tue, Jun 10, 11:00 AM–3:00 PM."
        in the EVENT's timezone, reusing the DST-aware label helper the
        mobile shift cards already render verbatim."""
        from ambassadors.queries import _shift_time_labels

        venue = (getattr(event, "name", None) or "your shift")[:80]
        date_label, start_label, end_label = _shift_time_labels(event)
        if date_label and start_label and end_label:
            when = f" — {date_label}, {start_label}–{end_label}"
        elif date_label and start_label:
            when = f" — {date_label}, {start_label}"
        elif date_label:
            when = f" — {date_label}"
        else:
            when = " tomorrow"
        return f"You're booked at {venue}{when}. Tap to confirm you're in."

    @staticmethod
    def _compose_sms(event, *, ambassador, confirm_url: str) -> str:
        from ambassadors.queries import _shift_time_labels

        user = getattr(ambassador, "user", None)
        first = ((getattr(user, "first_name", "") or "").strip().split(" ")[0]) or "there"
        brand = (getattr(getattr(event, "tenant", None), "name", "") or "").strip()
        venue = (getattr(event, "name", None) or "your shift")[:70]
        date_label, start_label, end_label = _shift_time_labels(event)
        when_parts = [p for p in (date_label, start_label) if p]
        when = ", ".join(when_parts)
        if when and end_label:
            when = f"{when}–{end_label}"
        brand_prefix = f"{brand} " if brand else ""
        return (
            f"Ignite: Hi {first}, please confirm your {brand_prefix}shift at {venue}"
            + (f" ({when})" if when else "")
            + f". Tap to confirm: {confirm_url} Reply STOP to opt out."
        )

    @staticmethod
    def _send_confirmation_email(
        row,
        *,
        to_email: str,
        confirm_url: str,
        release_url: str,
    ) -> bool:
        import html as _html

        from ambassadors.queries import _shift_time_labels
        from events.event_confirmations import (
            CONFIRMATION_FROM_EMAIL,
            CONFIRMATION_REPLY_TO,
            SUPPORT_PHONE,
        )
        from utils.mailer import Envelope, Mailer

        event = row.event
        brand = (getattr(getattr(event, "tenant", None), "name", "") or "Ignite").strip()
        venue = (getattr(event, "name", None) or "your shift").strip()
        address = (getattr(event, "address", None) or "").strip()
        user = getattr(row.ambassador, "user", None)
        first = ((getattr(user, "first_name", "") or "").strip().split(" ")[0]) or "there"
        date_label, start_label, end_label = _shift_time_labels(event)
        when = ", ".join(p for p in (date_label, start_label) if p)
        if when and end_label:
            when = f"{when}–{end_label}"

        subject = f"Please confirm your {brand} shift — {venue}"
        body_html = (
            '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;'
            'max-width:520px;margin:0 auto;color:#111;line-height:1.5">'
            f"<p>Hi {_html.escape(first)},</p>"
            f"<p>You're scheduled for <strong>{_html.escape(brand)}</strong> at "
            f"<strong>{_html.escape(venue)}</strong>"
            + (f" ({_html.escape(when)})" if when else "")
            + ".</p>"
            + (f"<p style='color:#444'>Address: {_html.escape(address)}</p>" if address else "")
            + "<p style='margin:22px 0'>"
            f"<a href=\"{_html.escape(confirm_url)}\" "
            'style="display:inline-block;padding:12px 20px;background:#11140e;color:#c5f546;'
            'text-decoration:none;border-radius:8px;font-weight:700;margin-right:10px">'
            "Confirm Shift</a>"
            f"<a href=\"{_html.escape(release_url)}\" "
            'style="display:inline-block;padding:12px 18px;border:1px solid #d0d5dd;'
            'color:#b42318;text-decoration:none;border-radius:8px;font-weight:600">'
            "Need to Release</a>"
            "</p>"
            f"<p style='font-size:13px;color:#555'>Confirm link: "
            f"<a href=\"{_html.escape(confirm_url)}\">{_html.escape(confirm_url)}</a><br>"
            f"Questions? Reply to this email or text/call staffing at {_html.escape(SUPPORT_PHONE)}.</p>"
            "</div>"
        )

        class _ShiftConfirmationRequestMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(
                    subject=subject,
                    html=body_html,
                    to_emails=[to_email],
                    from_email=CONFIRMATION_FROM_EMAIL,
                    headers={"Reply-To": CONFIRMATION_REPLY_TO},
                )

        res = _ShiftConfirmationRequestMailer().send_now()
        return bool(res is not False and res is not None)

    def _send_alert(self, rows, *, dry: bool) -> bool:
        """One digest email to the Ignite team listing every unconfirmed
        row, grouped by event. Returns True when the email went out (so the
        caller keeps its stamps); dry-run logs and returns False. Never
        raises."""
        from ambassadors.queries import _shift_time_labels
        from utils.mailer import Envelope, Mailer

        try:
            from events.outbound_policy import apply_outbound_policy
            from tenants.support import staff_recipients

            # Always run policy (tenant=None strips Torch suppress). Ignite
            # roll-up already went through policy; re-apply is idempotent and
            # covers mixed-brand digests without a Torch-row gate.
            recipients = apply_outbound_policy(
                staff_recipients(),
                tenant=None,
                kind="generic",
                merge_internal=False,
            )
            if not recipients:
                self.stdout.write(
                    "  [alert] No Ignite recipients resolved — alert skipped."
                )
                return False

            by_event: dict[int, list] = {}
            for r in rows:
                by_event.setdefault(r.event_id, []).append(r)

            lines = [
                "These booked BAs have NOT confirmed their upcoming shift:",
                "",
            ]
            for group in by_event.values():
                ev = group[0].event
                date_label, start_label, end_label = _shift_time_labels(ev)
                when = ", ".join(x for x in (date_label, start_label) if x)
                if when and end_label:
                    when = f"{when}–{end_label}"
                name = (getattr(ev, "name", None) or "(unnamed event)")
                lines.append(f"• {name}" + (f" — {when}" if when else ""))
                for r in group:
                    user = getattr(r.ambassador, "user", None)
                    nm = ((user.get_full_name() if user else "") or "").strip()
                    em = (user.email if user else "") or ""
                    label = nm or em or f"BA #{r.ambassador_id}"
                    why = (
                        "no reply to our text or email"
                        if r.confirmation_requested_at
                        else "was never reached (no text or email got through)"
                    )
                    lines.append(f"    - {label}" + (f" <{em}>" if em else "") + f" — {why}")
                lines.append("")
            lines.append(
                "Chase them down or grab a backup from Staffing suggestions "
                "on the request page before doors open."
            )

            n = len(rows)
            subject = (
                f"[Spark] {n} unconfirmed BA{'s' if n != 1 else ''} "
                "for shifts starting soon"
            )
            body = "\n".join(lines)

            if dry:
                self.stdout.write(
                    f"[dry-run] alert to {len(recipients)} recipient(s):\n"
                    f"{subject}\n{body}"
                )
                return False

            # House Resend mailer — NOT django.core.mail: there is no SMTP
            # server on Cloud Run, so EmailMessage.send() dies with
            # ConnectionRefusedError and this alert never delivered (first
            # thing the error monitor ever caught, 2026-07-03).
            import html as _html

            body_html = (
                '<pre style="font-family:inherit;white-space:pre-wrap;'
                f'margin:0">{_html.escape(body)}</pre>'
            )

            class _UnconfirmedAlertMailer(Mailer):
                def envelope(self) -> Envelope:
                    return Envelope(
                        subject=subject,
                        html=body_html,
                        to_emails=recipients,
                    )

            return _UnconfirmedAlertMailer().send_now() is not False
        except Exception:
            logger.exception("unconfirmed-shift alert email failed")
            return False
