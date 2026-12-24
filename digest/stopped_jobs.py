"""The email staff get when a scheduled job stops, fails or works again.

``check_cron_health`` decides what is wrong. This names the jobs in plain words
and writes the email, for the company's own staff only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from digest.models import CronRun
from events.live_board import OPS_TZ
from pilot.webhook_cards import _admin_portal_base
from utils.graphql.permissions import is_ignite_domain_email
from utils.mailer import Envelope, Mailer

# How the email is written down (``utils.send_once``), one for each day.
KIND = "stopped_jobs_email"

# After an email about a job, how long staff still want to hear it is back.
RECENT = timedelta(days=7)

# What each watched job does, for people who never see its technical name.
JOB_NAMES: dict[str, str] = {
    "shift-ops-tick": "The shift checks that run every 10 minutes",
    "ambassador-job-reminders": "Reminder emails to ambassadors before a job",
    "send-open-shift-alerts": "Texts that offer an open shift to ambassadors",
    "shift-sms": "Shift reminder texts and missing-recap texts",
    "send-event-confirmations": "Reminder emails for shifts that staff confirmed",
    "noshow-cascade": "Late-ambassador emails to staff",
    "clock-links": "Clock-in times copied to client sheets",
    "build-recap-decks": "Finishing recap decks",
    "read-recap-receipts": "Reading receipts",
    "sync-sheet-staffing": "Reading who works each shift from the staffing sheets",
    "auto-clock-out": "Clocking out ambassadors who forgot",
    "propose-recap-retailers": "Store suggestions for recaps without a store",
    "shift-confirmations": "Asking ambassadors to confirm tomorrow's shift",
    "walkup-draft-reminders": "Reminders to finish a recap that was started",
    "process-pos-feed-drops": "Reading store sales files",
    "score-recap-photos": "Picking the best recap photos",
    "tag-recap-photos": "Labeling recap photos",
    "prebuild-feedback-themes": "The \"What consumers said\" summaries",
    "geocode-events": "Map positions of upcoming events",
    "read-shelf-photos": "Reading shelf photos",
    "abuse-usage-watch": "The check for unusual use of Spark",
    "export-ld-recaps": "Recaps copied to the Liquid Death sheet",
    "export-ld-summary": "Totals copied to the Liquid Death sheet",
    "export-recaps-to-sheet": "Recaps copied to the Girl Beer sheet",
    "generate-brand-insights": "Store advice on brand dashboards",
    "generate-weekly-client-summaries": "Written weekly summaries on brand dashboards",
    "geocode-account-map": "Map positions on the Account Map",
    "inventory-ops-alerts": "Demo kit reminders and low-stock warnings",
    "link-walkin-recaps-to-requests": "Matching walk-up shifts to scheduled requests",
    "reconcile-tracker-rows": "Adding missing requests to the tracker sheets",
    "send-document-expiry-reminders": "Reminders about expiring documents",
    "send-saved-view-digests": "Saved reports that clients asked for by email",
    "tag-consumer-mentions": "Sorting shopper comments by topic",
    "audit-brand-group-sheet-config": "The weekly check of brand sheet settings",
    "audit-tenant-onboarding": "The weekly check of brand setup",
    "recap-data-health": "The weekly check for wrong recap numbers",
    "refresh-product-knowledge": "Product answers for ambassadors",
    "sales-assist": "Draft notes and emails for sales leads",
    "send-client-weekly-digest": "The weekly email to clients",
    "send-executive-summary": "The weekly summary for brand admins",
    "send-weekly-buyer-digest": "The weekly store report to buyers",
    "weekly-mileage-report": "The weekly mileage report",
    "send-monthly-executive-snapshots": "The monthly one-page brief to brands",
    "send-scheduled-client-reports": "The monthly report to clients",
}


def job_name(slug: str) -> str:
    return JOB_NAMES.get(slug) or slug.replace("-", " ").capitalize()


def _when(moment: datetime) -> str:
    return f"{moment.astimezone(ZoneInfo(OPS_TZ)):%a, %b %-d, %-I:%M %p}"


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


class StoppedJobsMailer(Mailer):
    """``problems`` and ``sheets`` are the lists ``check_cron_health`` makes."""

    def __init__(
        self,
        problems: list[dict[str, Any]],
        back: list[CronRun],
        sheets: list[dict[str, Any]],
        *,
        now: datetime,
    ):
        self.problems, self.back, self.sheets, self.now = problems, back, sheets, now

    def _item(self, problem: dict[str, Any]) -> str:
        row = problem["row"]
        if row is None or row.last_run_at is None:
            what = "It has never run."
        else:
            due = row.last_run_at + timedelta(hours=problem["max_hours"])
            what = (
                f"Last ran {_when(row.last_run_at)}"
                + ("." if row.last_ok else ", and that run failed.")
                + (" Should have run again by " if due < self.now else " Runs again by ")
                + f"{_when(due)}."
            )
        return self._job(problem["name"], what)

    def _job(self, slug: str, what: str) -> str:
        return (
            f"<li style='margin:0 0 8px'><b>{escape(job_name(slug))}</b>"
            f" <span style='color:#666'>({escape(slug)})</span><br>{escape(what)}</li>"
        )

    def envelope(self) -> Envelope:
        from tenants.support import _resolve_ignite_recipients

        subject, parts = [], []
        if self.problems:
            subject.append(
                _count(
                    len(self.problems),
                    "scheduled job is not working",
                    "scheduled jobs are not working",
                )
            )
            parts.append(
                "<p><b>Not working</b></p><ul>"
                + "".join(self._item(p) for p in self.problems)
                + "</ul>"
            )
        if self.sheets:
            subject.append(_count(len(self.sheets), "sheet copy failed", "sheet copies failed"))
            parts.append(
                "<p><b>Requests that did not reach the brand's Google Sheet</b></p><ul>"
                + "".join(
                    f"<li>{escape(s['brand'])}, {escape(_when(s['at']))}</li>"
                    for s in self.sheets
                )
                + "</ul>"
            )
        if parts:
            parts.append(
                "<p><b>What to do:</b> tell the person who looks after Spark. Until it"
                " works again, do by hand what cannot wait, such as a shift reminder.</p>"
            )
        if self.back:
            subject.append(_count(len(self.back), "job works again", "jobs work again"))
            parts.append(
                "<p><b>Works again</b></p><ul>"
                + "".join(self._job(r.name, f"Last ran {_when(r.last_run_at)}.") for r in self.back)
                + "</ul>"
            )
        return Envelope(
            subject="[Spark] " + ", ".join(subject),
            html=(
                "".join(parts)
                + f"<p><a href='{escape(_admin_portal_base())}/system-health'>"
                "Open System health</a></p>"
                "<p style='color:#666'>Times are Pacific. Only staff get this email,"
                " at most once a day.</p>"
            ),
            to_emails=[a for a in _resolve_ignite_recipients() if is_ignite_domain_email(a)],
        )
