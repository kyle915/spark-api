"""Cron staleness watchdog: alert the Ignite team when a scheduled job
goes overdue or starts erroring.

The heartbeat table (digest.CronRun, stamped by the wrapper in
digest.urls on every `/internal/cron/<name>` hit) records WHEN each job
last ran and whether it returned 2xx. This command reads that table and
compares each recurring cron against its expected cadence — the piece
that turns the passive System Health page into a proactive alarm. It's
the fix for "the RQ scheduler died silently for weeks and nobody knew":
now a job that stops firing (workflow disabled, billing lapse, deploy
broke the endpoint) surfaces as an email within a cadence window.

Only RECURRING crons are watched (EXPECTED_MAX_HOURS below). Manual
one-off ops (repair-*, backfill-*, audit-*, provisioning) are triggered
ad hoc, so "stale" is meaningless for them — they're excluded.

A cron is a PROBLEM when it has a heartbeat and either:
  * OVERDUE — last run older than its cadence + jitter grace, or
  * ERRORED — last run returned a non-2xx status.

Never-fired crons (no heartbeat row yet) are reported but do NOT alert
by default (`--alert-never-seen` opts in): right after this ships the
table is cold, and daily/weekly/monthly jobs legitimately have no row
until their first fire. Overdue/errored are the false-positive-free
signals — a job that WAS working and stopped.

Staff get one email a day at most (digest.stopped_jobs), which also says when
a job from an earlier email works again. CronRun.last_alerted_at remembers
those jobs. `--dry-run` prints the plan and writes nothing.

Prod: CheckCronHealthView (/internal/cron/check-cron-health), which Google
Cloud Scheduler starts every morning; the check-cron-health workflow starts it
by hand.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from digest.models import CronRun
from digest.stopped_jobs import KIND, RECENT, StoppedJobsMailer
from tenants.models import Tenant
from utils.send_once import ALREADY_SENT, NOBODY, ops_day, send_once

logger = logging.getLogger(__name__)

# endpoint-name → max hours between runs before "overdue". Google starts jobs on
# the minute (GOOGLE_JOBS in scripts/sync_cloud_scheduler.py), so a daily job
# gets half an hour more than its longest wait and a rarer one an hour: long
# enough for a slow run, and short enough that a missed day shows the next
# morning. A test compares each limit with the plan. A job that was retired or that the
# owner keeps off does not belong here: it would raise a false alarm.
# Keys MUST match the CronRun.name recorded by digest.urls (the
# _registered_views() path segment).
_DAY = 24
_WEEK = 7 * _DAY
_MONTH = 31 * _DAY
EXPECTED_MAX_HOURS: dict[str, float] = {
    # every 10 min (shift-ops-tick + its steps, recap decks)
    "shift-ops-tick": 1,
    "ambassador-job-reminders": 1,
    "send-open-shift-alerts": 1,
    "shift-sms": 1,
    "send-event-confirmations": 1,
    "noshow-cascade": 1,
    "clock-links": 1,
    "build-recap-decks": 1,
    # every 15 or 30 min
    "read-recap-receipts": 2,
    "sync-sheet-staffing": 2,
    "reconcile-tracker-rows": 2,
    # hourly
    "auto-clock-out": 3,
    "propose-recap-retailers": 3,
    "shift-confirmations": 3,
    "walkup-draft-reminders": 3,
    "process-pos-feed-drops": 3,
    # every 2–6h: one missed run is allowed
    "score-recap-photos": 5,
    "tag-recap-photos": 9,
    "prebuild-feedback-themes": 9,
    "geocode-events": 13,
    # twice a day, 11h and 13h apart
    "generate-weekly-client-summaries": 14,
    # still on GitHub, which leaves up to a day between two starts. On Google
    # (group "shelf") it is 15h at most, so then make this 16.
    "read-shelf-photos": 36,
    # daily
    "abuse-usage-watch": _DAY + 0.5,
    "export-ld-recaps": _DAY + 0.5,
    "export-ld-summary": _DAY + 0.5,
    "export-recaps-to-sheet": _DAY + 0.5,
    "generate-brand-insights": _DAY + 0.5,
    "geocode-account-map": _DAY + 0.5,
    "inventory-ops-alerts": _DAY + 0.5,
    "link-walkin-recaps-to-requests": _DAY + 0.5,
    "send-document-expiry-reminders": _DAY + 0.5,
    "send-saved-view-digests": _DAY + 0.5,
    "tag-consumer-mentions": _DAY + 0.5,
    # weekly
    "audit-brand-group-sheet-config": _WEEK + 1,
    "audit-tenant-onboarding": _WEEK + 1,
    "recap-data-health": _WEEK + 1,
    "refresh-product-knowledge": _WEEK - 2,  # four starts each Monday
    "send-client-weekly-digest": _WEEK + 1,
    "send-executive-summary": _WEEK + 1,
    "send-weekly-buyer-digest": _WEEK + 1,
    "weekly-mileage-report": _WEEK + 1,
    # weekdays, still on GitHub, which starts late: a weekend and more
    "sales-assist": 4 * _DAY,
    # monthly: twice on the 1st, four hours apart
    "send-monthly-executive-snapshots": _MONTH - 3,
    "send-scheduled-client-reports": _MONTH - 3,
}

DEFAULT_THROTTLE_HOURS = 12


class Command(BaseCommand):
    help = (
        "Alert the Ignite team about scheduled crons that have gone overdue "
        "or are erroring (per digest.CronRun heartbeats). Dry-run prints only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the plan; send no email and stamp nothing.",
        )
        parser.add_argument(
            "--throttle-hours",
            type=int,
            default=DEFAULT_THROTTLE_HOURS,
            help=(
                "Don't re-alert about the same cron within this many hours "
                f"(default {DEFAULT_THROTTLE_HOURS})."
            ),
        )
        parser.add_argument(
            "--alert-never-seen",
            action="store_true",
            help=(
                "Also alert on watched crons that have no heartbeat at all "
                "(off by default to avoid cold-start false alarms)."
            ),
        )

    def handle(self, *args, **opts):
        w = self.stdout.write
        dry = opts["dry_run"]
        throttle_hours = opts["throttle_hours"]
        alert_never_seen = opts["alert_never_seen"]
        now = timezone.now()

        by_name = {c.name: c for c in CronRun.objects.all()}

        problems: list[dict] = []   # overdue / errored / never-seen
        healthy = 0
        back: list[CronRun] = []    # in an earlier email, and working now
        for name, max_hours in sorted(EXPECTED_MAX_HOURS.items()):
            row = by_name.get(name)
            if row is None or row.last_run_at is None:
                problems.append(
                    {
                        "name": name,
                        "kind": "never-seen",
                        "max_hours": max_hours,
                        "row": row,
                        "hours_since": None,
                    }
                )
                continue
            hours_since = (now - row.last_run_at).total_seconds() / 3600
            if not row.last_ok:
                problems.append(
                    {
                        "name": name,
                        "kind": "errored",
                        "max_hours": max_hours,
                        "row": row,
                        "hours_since": hours_since,
                    }
                )
            elif hours_since > max_hours:
                problems.append(
                    {
                        "name": name,
                        "kind": "overdue",
                        "max_hours": max_hours,
                        "row": row,
                        "hours_since": hours_since,
                    }
                )
            else:
                healthy += 1
                if row.last_alerted_at and now - row.last_alerted_at < RECENT:
                    back.append(row)

        w("")
        w(f"watched crons : {len(EXPECTED_MAX_HOURS)}")
        w(f"healthy       : {healthy}")
        w(f"problems      : {len(problems)}")

        # Decide which problems are alertable (respect throttle + never-seen
        # opt-in). never-seen rows have no CronRun to throttle on, so they
        # alert every run when opted in — acceptable, they're rare + urgent.
        alertable: list[dict] = []
        for p in problems:
            kind = p["kind"]
            if kind == "never-seen" and not alert_never_seen:
                w(f"  [never-seen] {p['name']} — no heartbeat yet (not alerting)")
                continue
            row = p["row"]
            throttled = False
            if row is not None and row.last_alerted_at is not None:
                since_alert = (now - row.last_alerted_at).total_seconds() / 3600
                throttled = since_alert < throttle_hours
            hs = p["hours_since"]
            hs_str = f"{hs:.1f}h ago" if hs is not None else "never"
            tag = "throttled" if throttled else "ALERT"
            w(f"  [{kind}] {p['name']} — last {hs_str} "
              f"(cadence ≤{p['max_hours']}h) [{tag}]")
            if not throttled:
                alertable.append(p)

        # Per-tenant sheet mirror health (silent 429 / sync gaps).
        sheet_problems = [
            {"brand": t.name, "at": t.linked_sheet_last_sync_at}
            for t in failed_sheet_copies(now)
        ]
        for sp in sheet_problems:
            w(f"  [sheet-sync] {sp['brand']} (at {sp['at']:%Y-%m-%d %H:%M} UTC)")
        for row in back:
            w(f"  [works-again] {row.name}")

        if not alertable and not sheet_problems and not back:
            w(self.style.SUCCESS("No new cron-health alerts."))
            return

        if dry:
            w(
                f"DRY-RUN — would alert on {len(alertable)} cron(s) "
                f"+ {len(sheet_problems)} sheet sync error(s), "
                f"{len(back)} working again; no email sent, nothing stamped."
            )
            return

        # Raises when the email is refused: the run then counts as failed.
        mail = StoppedJobsMailer(alertable, back, sheet_problems, now=now)
        outcome = send_once(KIND, ops_day(now).isoformat(), mail.send_now)
        if outcome == ALREADY_SENT:
            w("Staff already got today's email. The rest waits until tomorrow.")
            return
        if outcome == NOBODY:
            raise CommandError("No company address to send the alert to.")
        rows = CronRun.objects
        rows.filter(pk__in=[p["row"].pk for p in alertable if p["row"]]).update(
            last_alerted_at=now
        )
        rows.filter(pk__in=[row.pk for row in back]).update(last_alerted_at=None)
        w(
            self.style.SUCCESS(
                f"Alert emailed for {len(alertable)} cron(s) "
                f"+ {len(sheet_problems)} sheet sync error(s), "
                f"{len(back)} working again."
            )
        )


def failed_sheet_copies(now: datetime):
    """Brands whose last copy to their linked sheet failed, since yesterday. An
    older failure was in an earlier email, and only the next copy clears it."""
    return (
        Tenant.active()
        .filter(linked_sheet_last_sync_at__gte=now - timedelta(hours=25))
        .exclude(linked_sheet_last_sync_error__isnull=True)
        .exclude(linked_sheet_last_sync_error="")
        .only("name", "linked_sheet_last_sync_at")
        .order_by("name")
    )
