"""One reminder for a walk-up recap draft that never got submitted.

A BA who clocked out — or whose shift day simply passed — with answers
still sitting in ``WalkupRecapDraft`` gets a single email a few hours
later linking the standing check-in on the client host, where the same
draft restores. Filed recaps never trigger it, an empty draft never
triggers it, and ``reminder_sent_at`` stamps the one send so hourly
cron runs cannot repeat it. A reminder the mail service refused or did not
answer is tried again by the next run, ``MAX_TRIES`` times in all, as the same
message, so it arrives once at most. With TEXT_QUIET_HOURS_ENABLED it waits from 9 PM to 8 AM where the
shift was.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
import html
import logging

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

MAX_TRIES = 3


def draft_has_answers(payload: dict | None) -> bool:
    """Python twin of the check-in page's `draftHasAnswers`."""
    if not isinstance(payload, dict):
        return False
    if any(
        isinstance(p, dict) and (p.get("blobName") or p.get("id"))
        for p in payload.get("photos") or []
    ):
        return True
    if str(payload.get("engagements") or "").strip():
        return True
    if payload.get("usedCorpoCard") in (True, False):
        return True
    store = payload.get("store") if isinstance(payload.get("store"), dict) else {}
    if str(store.get("name") or "").strip() or str(store.get("number") or "").strip():
        return True
    if any(str(v or "").strip() for v in (payload.get("samples") or {}).values()):
        return True
    co = payload.get("coBrands") if isinstance(payload.get("coBrands"), dict) else {}
    if co.get("enabled") in (True, False) or co.get("selected"):
        return True
    for value in (payload.get("values") or {}).values():
        if isinstance(value, list):
            if value:
                return True
        elif str(value or "").strip():
            return True
    return False


def standing_checkin_url(event) -> str | None:
    """Standing tenant code wins; fall back to the event's own walk-up code."""
    tenant = getattr(event, "tenant", None)
    code = (getattr(tenant, "checkin_code", None) or "").strip()
    if not code:
        code = (getattr(event, "walkup_code", None) or "").strip()
    if not code:
        return None
    base = (getattr(settings, "PUBLIC_CHECKIN_BASE_URL", "") or "").rstrip("/")
    if not base:
        base = "https://client.igniteproductions.co"
    return f"{base}/checkin/{code}"


def _shift_passed(event, now) -> bool:
    for stamp in (
        getattr(event, "end_time", None),
        getattr(event, "date", None),
        getattr(event, "start_time", None),
    ):
        if stamp is not None:
            return stamp <= now
    return False


def _send_email(*, to_email: str, subject: str, body_html: str) -> bool | None:
    from utils.mailer import Envelope, Mailer

    class _DraftReminderMailer(Mailer):
        def envelope(self) -> Envelope:
            return Envelope(subject=subject, html=body_html, to_emails=[to_email])

    return _DraftReminderMailer().send_now()


def send_walkup_draft_reminders(
    *,
    now=None,
    grace_hours: int = 3,
    max_age_hours: int = 168,
    dry_run: bool = False,
    send_email=None,
) -> dict:
    """Send at most one reminder per unsubmitted, answered draft.

    Returns a counts dict; ``sent`` only counts stamped sends (or, in
    dry-run, drafts that would be sent). Guarded by a Postgres advisory lock
    and atomic per-draft claim (``reminder_sent_at__isnull=True``) so
    overlapping hourly cron runs can never double-email a BA.
    """
    from ambassadors.attendance_hours import clock_facts
    from ambassadors.models import WalkupRecapDraft
    from ambassadors.shift_sms import quiet_now
    from digest.cron_views import cron_advisory_lock
    from recaps.dismissals import active_dismissals
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap
    from utils.mailer import may_have_gone_out, valid_recipient_emails
    from utils.send_once import claim, not_sure, release, sending, tries_used

    now = now or timezone.now()
    grace_hours = max(0, int(grace_hours))
    max_age_hours = max(grace_hours + 1, int(max_age_hours))
    send = send_email or _send_email

    counts = {
        "sent": 0,
        "candidates": 0,
        "skipped_filed": 0,
        # Staff dismissed the shift as owing no recap — nobody is chased.
        "skipped_dismissed": 0,
        "skipped_empty": 0,
        "skipped_open_shift": 0,
        "skipped_no_contact": 0,
        # Subset of skipped_no_contact: the BA has no address that can
        # receive mail. Web check-in BAs are phone-keyed stubs whose
        # User.email is a @walkup.spark placeholder, so every one of them
        # lands here — this reminder is email-only and cannot reach them.
        "skipped_no_email": 0,
        "skipped_already_sent": 0,
        # Quiet hours there: a later run sends it.
        "held": 0,
        "failed": 0,
    }

    lock_ctx = (
        nullcontext(True)
        if dry_run
        else cron_advisory_lock("walkup_draft_reminders")
    )
    with lock_ctx as acquired:
        if not acquired:
            return {**counts, "locked": True, "skipped_reason": "locked"}

        drafts = list(
            WalkupRecapDraft.objects.select_related(
                "event",
                "event__tenant",
                "event__timezone",
                "event__state",
                "ambassador",
                "ambassador__user",
            )
            .filter(
                reminder_sent_at__isnull=True,
                updated_at__lte=now - timedelta(hours=grace_hours),
                updated_at__gte=now - timedelta(hours=max_age_hours),
            )
            .order_by("updated_at")
        )
        counts["candidates"] = len(drafts)
        if not drafts:
            return counts

        # O(1) batched preloads across all candidate drafts (eliminates N+1).
        event_ids = {d.event_id for d in drafts if d.event_id is not None}
        shift_event_ids = {
            d.event_id
            for d in drafts
            if d.scope == "shift" and d.event_id is not None
        }
        shift_ambassador_ids = {
            d.ambassador_id
            for d in drafts
            if d.scope == "shift" and d.ambassador_id is not None
        }

        filed_pairs: set[tuple[int, int]] = set()
        if shift_event_ids and shift_ambassador_ids:
            filed_pairs |= set(
                CustomRecap.objects.filter(
                    event_id__in=shift_event_ids,
                    ambassador_id__in=shift_ambassador_ids,
                )
                .filter(custom_filed_q())
                .values_list("ambassador_id", "event_id")
            )
            filed_pairs |= set(
                Recap.objects.filter(
                    event_id__in=shift_event_ids,
                    ambassador_id__in=shift_ambassador_ids,
                )
                .filter(legacy_filed_q())
                .values_list("ambassador_id", "event_id")
            )

        dismissed_events: set[int] = {
            d.event_id
            for d in drafts
            if d.event_id is not None
            and getattr(getattr(d.event, "tenant", None), "checkin_timesheet_only", False)
        }
        dismissed_pairs: set[tuple[int, int]] = set()
        if event_ids:
            for d_event_id, d_amb_id in (
                active_dismissals()
                .filter(event_id__in=event_ids)
                .values_list("event_id", "ambassador_id")
            ):
                if d_amb_id is None:
                    dismissed_events.add(d_event_id)
                else:
                    dismissed_pairs.add((d_amb_id, d_event_id))

        facts = clock_facts(event_ids) if event_ids else {}

        for draft in drafts:
            if not draft_has_answers(draft.payload):
                counts["skipped_empty"] += 1
                continue
            # A filed shift-scope recap means this draft's job is done. An
            # "additional" draft is a second filing: filing the first recap
            # does not clear it (submit clears the scope it filed), so its
            # presence still means unsubmitted answers.
            if (
                draft.scope == "shift"
                and (draft.ambassador_id, draft.event_id) in filed_pairs
            ):
                counts["skipped_filed"] += 1
                continue
            if (
                draft.event_id in dismissed_events
                or (draft.ambassador_id, draft.event_id) in dismissed_pairs
            ):
                counts["skipped_dismissed"] += 1
                continue

            fact = facts.get((draft.event_id, draft.ambassador_id))
            clocked_out = bool(fact and fact.get("latest_kind") == "clock_out")
            if not clocked_out and not _shift_passed(draft.event, now):
                counts["skipped_open_shift"] += 1
                continue

            url = standing_checkin_url(draft.event)
            user = getattr(draft.ambassador, "user", None)
            emails = valid_recipient_emails([getattr(user, "email", "") or ""])
            if not url or not emails:
                counts["skipped_no_contact"] += 1
                if not emails:
                    counts["skipped_no_email"] += 1
                continue

            if quiet_now(draft.event, now):
                counts["held"] += 1
                continue

            event = draft.event
            venue = html.escape((getattr(event, "name", None) or "your shift")[:120])
            first = html.escape(
                (getattr(user, "first_name", "") or "").strip() or "there"
            )
            subject = "Your recap draft is still waiting"
            body_html = f"""
            <p>Hi {first},</p>
            <p>Your recap for <strong>{venue}</strong> was saved as a draft but
            never submitted. Open your check-in link and it will be right where
            you left it:</p>
            <p><a href="{html.escape(url)}">Finish your recap</a></p>
            <p style="color:#888">This is the only reminder we'll send about
            this draft.</p>
            """

            if dry_run:
                counts["sent"] += 1
                continue

            # Atomically claim this draft before sending so overlapping cron
            # workers can never send two emails for the same draft.
            claim_ts = timezone.now()
            claimed = WalkupRecapDraft.objects.filter(
                id=draft.id,
                reminder_sent_at__isnull=True,
            ).update(reminder_sent_at=claim_ts)
            if not claimed:
                counts["skipped_already_sent"] += 1
                continue
            notice = claim(
                "walkup_draft_reminder", str(draft.id), tenant_id=event.tenant_id
            )
            if notice is None:  # it may have arrived, too long ago to try again
                counts["skipped_already_sent"] += 1
                continue
            unsure = False
            try:
                with sending(notice):
                    failed = (
                        send(to_email=emails[0], subject=subject, body_html=body_html)
                        is False
                    )
            except Exception as exc:  # noqa: BLE001 — one BA must not abort the run
                failed, unsure = True, may_have_gone_out(exc)
                logger.warning(
                    "walk-up draft reminder failed draft=%s", draft.id, exc_info=True
                )
            if failed:
                counts["failed"] += 1
                if unsure:
                    not_sure(notice)
                else:
                    release(notice, "Not accepted by the mail service.")
                if tries_used(notice) < MAX_TRIES:
                    WalkupRecapDraft.objects.filter(
                        id=draft.id, reminder_sent_at=claim_ts
                    ).update(reminder_sent_at=None)
                else:
                    # Staff get this one by email (utils.error_monitor).
                    logger.error(
                        "Gave up on the reminder for recap draft %s after %s tries.",
                        draft.id,
                        MAX_TRIES,
                    )
                continue
            counts["sent"] += 1

    return counts
