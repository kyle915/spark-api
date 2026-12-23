#!/usr/bin/env python3
"""Put named Spark cron jobs on Google Cloud Scheduler, a few at a time.

    # what is ready, what waits, what stays on GitHub, and why
    python3 scripts/sync_cloud_scheduler.py

    # exactly what would be created or updated (changes nothing)
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out,read-recap-receipts

    # do it; then stop, restart or remove them
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --apply
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --pause --apply
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --resume --apply
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --delete --apply

Only jobs in ``GOOGLE_JOBS`` can be touched, and only when named: nothing here
acts on "all jobs". ``SCHEDULED_JOBS`` stays the record of every scheduled job
and of GitHub's schedule for it. Several of those send messages, spend on AI,
or were stopped on purpose, so they need a decision before they get a plan.

Google signs each request for one service account that has no other rights
(``digest/cron_google_auth.py`` checks it). The ``X-Cron-Secret`` key opens
every cron endpoint, so it is never read here or copied into a job.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import urlencode

DEFAULT_PROJECT = "spark-479222"
DEFAULT_LOCATION = "us-central1"
DEFAULT_BASE_URL = "https://spark-api-new-490085168610.us-central1.run.app"
DEFAULT_SERVICE_ACCOUNT = "spark-scheduler@spark-479222.iam.gserviceaccount.com"
DEFAULT_TIME_ZONE = "Etc/UTC"
DEFAULT_HTTP_METHOD = "POST"

# Google retries until BOTH the count and the duration are used up, so the
# duration equals the wait before the first retry: one retry, never more.
RETRY_WAIT_S = 60


@dataclass(frozen=True)
class CronJobSpec:
    job_id: str
    slug: str
    # GitHub's schedule. What Google uses is in GOOGLE_JOBS.
    schedule: str
    query_params: tuple[tuple[str, str], ...] = ()
    attempt_deadline_s: int = 300
    description: str = ""
    workflow_file: str = ""

    def build_uri(self, base_url: str) -> str:
        clean_base = base_url.rstrip("/")
        path = f"{clean_base}/internal/cron/{self.slug}"
        if not self.query_params:
            return path
        return f"{path}?{urlencode(self.query_params)}"


SCHEDULED_JOBS: tuple[CronJobSpec, ...] = (
    CronJobSpec(
        job_id="abuse-usage-watch",
        slug="abuse-usage-watch",
        schedule="20 14 * * *",
        query_params=(
            ("dry_run", "false"),
            ("notify", "true"),
            ("window_hours", "24"),
        ),
        attempt_deadline_s=300,
        description="Daily suspicious GraphQL usage detector",
        workflow_file="abuse-usage-watch.yml",
    ),
    CronJobSpec(
        job_id="activation-autopilot",
        slug="activation-autopilot",
        schedule="0 */6 * * *",
        query_params=(("window_hours", "72"), ("dry_run", "false")),
        attempt_deadline_s=540,
        description="Email never-signed-in BAs with upcoming shifts (72h window)",
        workflow_file="activation-autopilot.yml",
    ),
    CronJobSpec(
        job_id="ai-batch-overnight",
        slug="ai-batch-overnight",
        schedule="40 9 * * *",
        query_params=(
            ("dry_run", "true"),
            ("job", "all"),
            ("mode", "submit"),
            ("limit", "100"),
        ),
        attempt_deadline_s=900,
        description="Overnight AI batch helper coordinator (dry-run default until reviewed)",
        workflow_file="ai-batch-overnight.yml",
    ),
    CronJobSpec(
        job_id="audit-brand-group-sheet-config",
        slug="audit-brand-group-sheet-config",
        schedule="0 14 * * 1",
        query_params=(),
        attempt_deadline_s=300,
        description="Weekly read-only audit of brand-group sheet config",
        workflow_file="audit-brand-group-sheet-config.yml",
    ),
    CronJobSpec(
        job_id="audit-tenant-onboarding",
        slug="audit-tenant-onboarding",
        schedule="7 15 * * 1",
        query_params=(("execute", "false"), ("notify", "true")),
        attempt_deadline_s=300,
        description="Weekly read-only audit of tenant onboarding seeds",
        workflow_file="audit-tenant-onboarding.yml",
    ),
    CronJobSpec(
        job_id="auto-clock-out",
        slug="auto-clock-out",
        schedule="0 * * * *",
        query_params=(
            ("grace_minutes", "120"),
            ("lookback_hours", "24"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Hourly auto-clock-out after shift end plus grace period",
        workflow_file="auto-clock-out.yml",
    ),
    CronJobSpec(
        job_id="brand-insights",
        slug="generate-brand-insights",
        schedule="50 14 * * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=900,
        description="Daily tenant brand insights generation",
        workflow_file="brand-insights.yml",
    ),
    CronJobSpec(
        job_id="build-recap-decks",
        slug="build-recap-decks",
        schedule="7-59/10 * * * *",
        query_params=(("max_decks", "5"),),
        attempt_deadline_s=600,
        description="Every 10m recap PDF deck pre-builder",
        workflow_file="build-recap-decks.yml",
    ),
    CronJobSpec(
        job_id="check-cron-health",
        slug="check-cron-health",
        schedule="20 */6 * * *",
        query_params=(
            ("dry_run", "false"),
            ("throttle_hours", "12"),
            ("alert_never_seen", "false"),
        ),
        attempt_deadline_s=540,
        description="Every 6h cron staleness and failure watchdog",
        workflow_file="check-cron-health.yml",
    ),
    CronJobSpec(
        job_id="check-pilot-lifecycle",
        slug="check-pilot-lifecycle",
        schedule="15 15 * * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Daily stalled onboarding, expiring pilot, and failed payment lifecycle monitor",
        workflow_file="",
    ),
    CronJobSpec(
        job_id="client-weekly-digest",
        slug="send-client-weekly-digest",
        schedule="30 14 * * 1",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Monday client weekly digest email",
        workflow_file="client-weekly-digest.yml",
    ),
    CronJobSpec(
        job_id="daily-admin-digest",
        slug="send-admin-digest",
        schedule="30 15 * * *",
        query_params=(
            ("window", "daily"),
            ("skip_empty", "true"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Daily Ignite admin digest email",
        workflow_file="daily-admin-digest.yml",
    ),
    CronJobSpec(
        job_id="daily-document-expiry-reminders",
        slug="send-document-expiry-reminders",
        schedule="0 17 * * *",
        query_params=(("days", "14"), ("dry_run", "false")),
        attempt_deadline_s=300,
        description="Daily BA document expiration reminders",
        workflow_file="daily-document-expiry-reminders.yml",
    ),
    CronJobSpec(
        job_id="daily-ld-recaps",
        slug="export-ld-recaps",
        schedule="0 11 * * *",
        query_params=(
            ("tenant_slug", "ighn-liquid-death"),
            (
                "sheet_url",
                "https://docs.google.com/spreadsheets/d/1P1k5bpGuce_qAeh1qg9kNI4QjzRYLZhHTDm2vnQQKi0/edit",
            ),
            ("tab", "Spark Recaps"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Daily Liquid Death raw recaps Google Sheet export",
        workflow_file="daily-ld-recaps.yml",
    ),
    CronJobSpec(
        job_id="daily-ld-summary",
        slug="export-ld-summary",
        schedule="15 11 * * *",
        query_params=(
            ("tenant_slug", "ighn-liquid-death"),
            (
                "sheet_url",
                "https://docs.google.com/spreadsheets/d/1P1k5bpGuce_qAeh1qg9kNI4QjzRYLZhHTDm2vnQQKi0/edit",
            ),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Daily Liquid Death summary tab rebuild",
        workflow_file="daily-ld-summary.yml",
    ),
    CronJobSpec(
        job_id="daily-new-gig-digest",
        slug="send-new-gig-digest",
        schedule="30 16 * * *",
        query_params=(("hours", "24"), ("dry_run", "false")),
        attempt_deadline_s=300,
        description="Daily new gig digest email",
        workflow_file="daily-new-gig-digest.yml",
    ),
    CronJobSpec(
        job_id="daily-payment-notifications",
        slug="send-payment-notifications",
        schedule="0 17 * * *",
        query_params=(("since_days", "10"), ("dry_run", "false")),
        attempt_deadline_s=300,
        description="Daily ambassador payment notification emails",
        workflow_file="daily-payment-notifications.yml",
    ),
    CronJobSpec(
        job_id="daily-recap-reminders",
        slug="send-recap-reminders",
        schedule="30 2 * * *",
        query_params=(
            ("max_age_days", "7"),
            ("grace_hours", "2"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Daily overdue recap reminders to BAs",
        workflow_file="daily-recap-reminders.yml",
    ),
    CronJobSpec(
        job_id="daily-recap-sheet-export",
        slug="export-recaps-to-sheet",
        schedule="0 11 * * *",
        query_params=(
            ("tenant_slug", "girl-beer"),
            (
                "sheet_url",
                "https://docs.google.com/spreadsheets/d/1gp0N1MOJ98Sx9MtAhwRYCMKQ5qATVfQkgr9zxZSxWgA/edit",
            ),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Daily Girl Beer recap data Google Sheet export",
        workflow_file="daily-recap-sheet-export.yml",
    ),
    CronJobSpec(
        job_id="daily-retail-rollup",
        slug="send-daily-retail-rollup",
        schedule="0 19,20,21 * * *",
        query_params=(
            ("dry_run", "false"),
            ("not_before", "12"),
            ("not_after", "14"),
        ),
        attempt_deadline_s=300,
        description="Daily retail rollup email gated to 12:00-13:59 Pacific",
        workflow_file="daily-retail-rollup.yml",
    ),
    CronJobSpec(
        job_id="generate-faq-proposals",
        slug="generate-faq-proposals",
        schedule="30 14 * * 1",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=540,
        description="Weekly Monday BA product-question FAQ proposal generator",
        workflow_file="",
    ),
    CronJobSpec(
        job_id="geocode-account-map",
        slug="geocode-account-map",
        schedule="18 6 * * *",
        query_params=(("execute", "true"), ("limit", "75")),
        attempt_deadline_s=300,
        description="Daily Account Map store discovery and Places backfill",
        workflow_file="geocode-account-map.yml",
    ),
    CronJobSpec(
        job_id="geocode-events",
        slug="geocode-events",
        schedule="12 */6 * * *",
        query_params=(("dry_run", "false"), ("limit", "100")),
        attempt_deadline_s=300,
        description="Every 6h event map coordinate lookup",
        workflow_file="geocode-events.yml",
    ),
    CronJobSpec(
        job_id="inventory-ops-alerts",
        slug="inventory-ops-alerts",
        schedule="0 16 * * *",
        query_params=(("dry_run", "false"), ("days_ahead", "0"), ("max_weeks", "2.0")),
        attempt_deadline_s=300,
        description="Daily overdue demo kit return reminders and low-runway sample stock alerts",
        workflow_file="inventory-ops-alerts.yml",
    ),
    CronJobSpec(
        job_id="link-walkin-recaps-to-requests",
        slug="link-walkin-recaps-to-requests",
        schedule="0 9 * * *",
        query_params=(
            ("tenant_slug", "famus-energy"),
            ("days_back", "45"),
            ("apply", "true"),
            ("diagnose", "false"),
        ),
        attempt_deadline_s=300,
        description="Nightly link of filed walk-in recaps to Tracker requests",
        workflow_file="link-walkin-recaps-to-requests.yml",
    ),
    CronJobSpec(
        job_id="monthly-client-drafts",
        slug="generate-weekly-client-summaries",
        schedule="10 15 1 * *",
        query_params=(("period", "month"), ("dry_run", "false")),
        attempt_deadline_s=900,
        description="Monthly 1st-of-month client email drafts",
        workflow_file="monthly-client-drafts.yml",
    ),
    CronJobSpec(
        job_id="monthly-executive-snapshot",
        slug="send-monthly-executive-snapshots",
        schedule="30 15 1 * *",
        query_params=(("dry_run", "false"), ("force", "false")),
        attempt_deadline_s=300,
        description="Monthly 1st-of-month executive snapshot emails",
        workflow_file="monthly-executive-snapshot.yml",
    ),
    CronJobSpec(
        job_id="prebuild-feedback-themes",
        slug="prebuild-feedback-themes",
        schedule="27 */3 * * *",
        query_params=(("dry_run", "false"), ("max_seconds", "150")),
        attempt_deadline_s=840,
        description="Every 3h feedback themes prebuilder",
        workflow_file="prebuild-feedback-themes.yml",
    ),
    CronJobSpec(
        job_id="process-pos-feed-drops",
        slug="process-pos-feed-drops",
        schedule="20 * * * *",
        query_params=(("limit", "50"),),
        attempt_deadline_s=300,
        description="Hourly POS feed drops processor",
        workflow_file="process-pos-feed-drops.yml",
    ),
    CronJobSpec(
        job_id="propose-recap-retailers",
        slug="propose-recap-retailers",
        schedule="20 * * * *",
        query_params=(("dry_run", "false"), ("days", "120"), ("limit", "25")),
        attempt_deadline_s=840,
        description="Hourly recap retailer suggestion sweep",
        workflow_file="propose-recap-retailers.yml",
    ),
    CronJobSpec(
        job_id="read-recap-receipts",
        slug="read-recap-receipts",
        schedule="8,23,38,53 * * * *",
        query_params=(
            ("dry_run", "false"),
            ("since_days", "45"),
            ("limit", "40"),
            ("flags", "on"),
        ),
        attempt_deadline_s=900,
        description="Every 15m recap receipt AI reader and flag checker",
        workflow_file="read-recap-receipts.yml",
    ),
    CronJobSpec(
        job_id="read-shelf-photos",
        slug="read-shelf-photos",
        schedule="20 */3 * * *",
        query_params=(
            ("limit", "40"),
            ("since_days", "45"),
            ("max_seconds", "240"),
        ),
        attempt_deadline_s=540,
        description="Every 3h retail shelf photo AI reader",
        workflow_file="read-shelf-photos.yml",
    ),
    CronJobSpec(
        job_id="recap-data-health",
        slug="recap-data-health",
        schedule="0 14 * * 1",
        query_params=(("all_time", "false"), ("email", "true")),
        attempt_deadline_s=540,
        description="Weekly Monday recap data health anomaly scan",
        workflow_file="recap-data-health.yml",
    ),
    CronJobSpec(
        job_id="recap-nudges",
        slug="recap-nudges",
        schedule="0 * * * *",
        query_params=(
            ("grace_hours", "1"),
            ("max_age_hours", "24"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Hourly recap nudge SMS/emails",
        workflow_file="recap-nudges.yml",
    ),
    CronJobSpec(
        job_id="reconcile-tracker-rows",
        slug="reconcile-tracker-rows",
        schedule="*/30 * * * *",
        query_params=(("apply", "true"),),
        attempt_deadline_s=540,
        description="Every 30m additive request tracker sheet row reconciliation",
        workflow_file="reconcile-tracker-rows.yml",
    ),
    CronJobSpec(
        job_id="refresh-product-knowledge",
        slug="refresh-product-knowledge",
        schedule="0 9 * * 1",
        query_params=(("action", "refresh_all"), ("limit", "5")),
        attempt_deadline_s=600,
        description="Weekly Monday BA product knowledge refresh (bounded batch)",
        workflow_file="refresh-product-knowledge.yml",
    ),
    CronJobSpec(
        job_id="sales-assist",
        slug="sales-assist",
        schedule="17 15-23/2 * * 1-5",
        query_params=(("action", "prospects"), ("apply", "true")),
        attempt_deadline_s=900,
        description="Weekday Close CRM sales-assist prospect draft sweep",
        workflow_file="sales-assist.yml",
    ),
    CronJobSpec(
        job_id="sales-assist-renewals-due",
        slug="sales-assist",
        schedule="17 15-23/2 * * 1-5",
        query_params=(("action", "renewals"), ("mode", "due"), ("apply", "true")),
        attempt_deadline_s=900,
        description="Weekday Close CRM sales-assist due-soon renewal draft sweep",
        workflow_file="sales-assist.yml",
    ),
    CronJobSpec(
        job_id="sales-assist-renewals-quarterly",
        slug="sales-assist",
        schedule="37 15 3 1,4,7,10 *",
        query_params=(("action", "renewals"), ("mode", "quarterly"), ("apply", "true")),
        attempt_deadline_s=900,
        description="Quarterly Close CRM sales-assist client results renewal draft sweep",
        workflow_file="sales-assist.yml",
    ),
    CronJobSpec(
        job_id="saved-view-digests",
        slug="send-saved-view-digests",
        schedule="0 14 * * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Daily check & delivery for due scheduled Saved Report View digests",
        workflow_file="saved-view-digests.yml",
    ),
    CronJobSpec(
        job_id="score-recap-photos",
        slug="score-recap-photos",
        schedule="41 * * * *",
        query_params=(
            ("since_days", "45"),
            ("limit", "40"),
            ("max_photos", "60"),
        ),
        attempt_deadline_s=900,
        description="Hourly approved recap photo scorer",
        workflow_file="score-recap-photos.yml",
    ),
    CronJobSpec(
        job_id="send-overdue-invoice-reminders",
        slug="send-overdue-invoice-reminders",
        schedule="0 15 * * 1-5",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Weekday morning overdue invoice AR reminder sweep",
        workflow_file="",
    ),
    CronJobSpec(
        job_id="send-scheduled-client-reports",
        slug="send-scheduled-client-reports",
        schedule="30 14 1 * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Monthly 1st-of-month scheduled client reports",
        workflow_file="send-scheduled-client-reports.yml",
    ),
    CronJobSpec(
        job_id="sheet-staffing-sync",
        slug="sync-sheet-staffing",
        schedule="5,20,35,50 * * * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=240,
        description="Every 15m Google Sheet staffing sync",
        workflow_file="sheet-staffing-sync.yml",
    ),
    CronJobSpec(
        job_id="shift-confirmations",
        slug="shift-confirmations",
        schedule="7 * * * *",
        query_params=(
            ("lead_hours", "26"),
            ("alert_hours", "4"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=180,
        description="Hourly 24h shift confirmation reminders and Ignite alerts",
        workflow_file="shift-confirmations.yml",
    ),
    CronJobSpec(
        job_id="shift-ops-tick",
        slug="shift-ops-tick",
        schedule="3-59/10 * * * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=240,
        description="Every 10m shift start/no-show/SMS/alert tick",
        workflow_file="shift-ops-tick.yml",
    ),
    CronJobSpec(
        job_id="sync-tenant-to-sheet-incremental",
        slug="sync-tenant-to-sheet-incremental",
        schedule="20 */4 * * *",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Every 4h incremental tenant Google Sheet sync",
        workflow_file="sync-tenant-to-sheet-incremental.yml",
    ),
    CronJobSpec(
        job_id="tag-consumer-mentions",
        slug="tag-consumer-mentions",
        schedule="20 9 * * *",
        query_params=(("dry_run", "false"), ("max_calls", "40"), ("max_seconds", "240")),
        attempt_deadline_s=840,
        description="Daily recap consumer brand-mention tagger",
        workflow_file="tag-consumer-mentions.yml",
    ),
    CronJobSpec(
        job_id="tag-recap-photos",
        slug="tag-recap-photos",
        schedule="56 * * * *",
        query_params=(("dry_run", "false"), ("max_calls", "100"), ("max_seconds", "240")),
        attempt_deadline_s=900,
        description="Hourly searchable photo library tagger",
        workflow_file="tag-recap-photos.yml",
    ),
    CronJobSpec(
        job_id="walkup-draft-reminders",
        slug="walkup-draft-reminders",
        schedule="20 * * * *",
        query_params=(
            ("grace_hours", "3"),
            ("max_age_hours", "168"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Hourly unfinished walk-up recap draft reminders",
        workflow_file="walkup-draft-reminders.yml",
    ),
    CronJobSpec(
        job_id="weekly-buyer-digest",
        slug="send-weekly-buyer-digest",
        schedule="0 15 * * 1",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Weekly Monday buyer digest email",
        workflow_file="weekly-buyer-digest.yml",
    ),
    CronJobSpec(
        job_id="weekly-client-summaries",
        slug="generate-weekly-client-summaries",
        schedule="40 3,14 * * *",
        query_params=(("dry_run", "false"), ("lookback_weeks", "4")),
        attempt_deadline_s=900,
        description="Daily morning & nightly catch-up/refresh for weekly client summaries",
        workflow_file="weekly-client-summaries.yml",
    ),
    CronJobSpec(
        job_id="weekly-executive-summary",
        slug="send-executive-summary",
        schedule="30 15 * * 1",
        query_params=(
            ("days", "7"),
            ("skip_empty", "true"),
            ("dry_run", "false"),
        ),
        attempt_deadline_s=300,
        description="Weekly Monday executive summary email",
        workflow_file="weekly-executive-summary.yml",
    ),
    CronJobSpec(
        job_id="weekly-mileage-report",
        slug="weekly-mileage-report",
        schedule="0 13 * * 1",
        query_params=(("dry_run", "false"),),
        attempt_deadline_s=300,
        description="Weekly Monday ambassador mileage report",
        workflow_file="weekly-mileage-report.yml",
    ),
)


# Dry-run-safe specs that no scheduler runs yet, kept apart from SCHEDULED_JOBS.
OPTIONAL_SCHEDULED_JOBS: tuple[CronJobSpec, ...] = (
    CronJobSpec(
        job_id="tag-recap-photos-batch-submit",
        slug="tag-recap-photos-batch",
        schedule="15 4 * * *",
        query_params=(("mode", "submit"), ("apply", "false")),
        attempt_deadline_s=540,
        description="Nightly photo-library /v1/batches submit (dry-run default until reviewed)",
        workflow_file="",
    ),
    CronJobSpec(
        job_id="tag-recap-photos-batch-collect",
        slug="tag-recap-photos-batch",
        schedule="15 12 * * *",
        query_params=(("mode", "collect"), ("apply", "false")),
        attempt_deadline_s=540,
        description="Morning photo-library /v1/batches collect (dry-run default until reviewed)",
        workflow_file="",
    ),
    CronJobSpec(
        job_id="reconcile-wingspan-payroll",
        slug="reconcile-wingspan-payroll",
        schedule="45 14 * * *",
        query_params=(("apply", "false"),),
        attempt_deadline_s=300,
        description="Daily Wingspan payroll approval reconciliation (dry-run default until reviewed)",
        workflow_file="",
    ),
)


@dataclass(frozen=True)
class GooglePlan:
    """How one job runs on Google. Times are UTC."""

    schedule: str
    attempt_deadline_s: int
    # 0 when the next run is minutes away anyway, so failures cannot pile up.
    retries: int = 0
    # Set while something else must happen first; needs --release to apply.
    waits_for: str = ""


# Not a GitHub job of its own: there it is one step of shift-ops-tick, which
# also sends messages. On its own it only retries clock rows a Sheet missed.
CLOCK_LINKS_SYNC = CronJobSpec(
    job_id="clock-links-sync",
    slug="clock-links",
    schedule="",
    query_params=(("action", "sync"), ("apply", "true")),
    description="Retry clock-in and clock-out rows a linked Sheet missed",
)

# The jobs that may run on Google. Start minutes are at least two apart, so
# they do not all reach one server copy together. Each is safe to run twice at
# once or back to back (digest/tests/test_scheduler_double_runs.py), so GitHub's
# schedule can stay on as a backup.
#
# One of them leaves people a message: auto-clock-out puts one note in the
# ambassador's Spark notifications for each shift it closes. It sends no text or
# email, and no phone alert while MOBILE_APP_ENABLED is off. Also,
# process-pos-feed-drops tells a client's own system about an import when that
# client has set up a webhook for it.
GOOGLE_JOBS: dict[str, GooglePlan] = {
    "auto-clock-out": GooglePlan("14 * * * *", 120, retries=1),
    "clock-links-sync": GooglePlan("1-59/10 * * * *", 240),
    "read-recap-receipts": GooglePlan("4,19,34,49 * * * *", 840),
    "reconcile-tracker-rows": GooglePlan("29,59 * * * *", 300),
    "build-recap-decks": GooglePlan("7-59/10 * * * *", 540),
    "process-pos-feed-drops": GooglePlan("44 * * * *", 300, retries=1),
    "sheet-staffing-sync": GooglePlan(
        "9,24,39,54 * * * *",
        240,
        waits_for="the sync's memory fix must be live first",
    ),
}

_SENDS = "sends messages to people"
_SPENDS = "spends on AI every run"
_STOPPED = "stopped on purpose; starting it again is the owner's decision"

# Why the other frequent jobs, and the ones that must not start by accident,
# have no plan.
LEFT_ON_GITHUB: dict[str, str] = {
    "shift-ops-tick": f"{_SENDS}; its steps can send twice when runs overlap",
    "shift-confirmations": f"{_SENDS}; can send twice when runs overlap",
    "walkup-draft-reminders": _SENDS,
    "recap-nudges": "app notifications only, and the app is retired",
    "daily-retail-rollup": _SENDS,
    "tag-recap-photos": f"{_SPENDS}, with a large backlog waiting",
    "score-recap-photos": _SPENDS,
    "prebuild-feedback-themes": _SPENDS,
    "read-shelf-photos": _SPENDS,
    "propose-recap-retailers": "suggestions only; uses paid map lookups",
    "sync-tenant-to-sheet-incremental": "rewrites client Sheets; no overlap guard yet",
    "sales-assist": "writes drafts in the CRM",
    "check-cron-health": _STOPPED,
    "daily-admin-digest": _STOPPED,
    "daily-new-gig-digest": _STOPPED,
    "daily-recap-reminders": _STOPPED,
    "send-overdue-invoice-reminders": "emails clients; has never been scheduled",
}
_NO_PLAN = "no Google plan: runs at most a few times a day"


class SyncError(RuntimeError):
    """A refusal or a failed gcloud call, shown to the user as one line."""


def _catalogue() -> dict[str, CronJobSpec]:
    specs = (CLOCK_LINKS_SYNC, *SCHEDULED_JOBS, *OPTIONAL_SCHEDULED_JOBS)
    return {spec.job_id: spec for spec in specs}


def _run_gcloud(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError as exc:
        raise SyncError("gcloud CLI not found on PATH") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise SyncError(f"{shlex.join(cmd[:5])} failed: {detail}") from exc


def list_existing_jobs(*, project: str, location: str) -> dict[str, str]:
    """Jobs already on Google: short job ID -> state (ENABLED, PAUSED, ...)."""
    raw = _run_gcloud(
        [
            "gcloud",
            "scheduler",
            "jobs",
            "list",
            f"--location={location}",
            f"--project={project}",
            "--format=json(name,state)",
            "--quiet",
        ]
    )
    try:
        items = json.loads(raw.strip() or "[]")
    except json.JSONDecodeError as exc:
        raise SyncError(f"Invalid JSON from gcloud scheduler jobs list: {exc}") from exc
    return {
        str(item["name"]).rsplit("/", 1)[-1]: str(item.get("state") or "")
        for item in items
        if item.get("name")
    }


def pick_jobs(names: str, *, release: str = "", creating: bool = True) -> list[str]:
    """Validate ``--jobs``. Refuses the whole request if any name is refused."""

    def split(raw: str) -> list[str]:
        return list(dict.fromkeys(n.strip() for n in raw.split(",") if n.strip()))

    wanted = split(names)
    released = split(release)
    if not wanted:
        raise SyncError("Name at least one job with --jobs.")
    if stray := [name for name in released if name not in wanted]:
        raise SyncError(f"--release names jobs that are not in --jobs: {', '.join(stray)}")
    known = _catalogue()
    problems: list[str] = []
    for name in wanted:
        plan = GOOGLE_JOBS.get(name)
        if name not in known:
            problems.append(f"{name}: unknown job")
        elif plan is None:
            problems.append(f"{name}: {LEFT_ON_GITHUB.get(name, _NO_PLAN)}")
        elif creating and plan.waits_for and name not in released:
            problems.append(f"{name}: {plan.waits_for} (then add --release {name})")
    if problems:
        raise SyncError("Refused, nothing was changed:\n  " + "\n  ".join(problems))
    return wanted


def build_sync_command(
    job_id: str,
    *,
    action: str,
    project: str,
    location: str,
    base_url: str,
    service_account: str,
) -> list[str]:
    """``gcloud scheduler jobs (create|update) http ...`` for one planned job."""
    if action not in ("create", "update"):
        raise ValueError(f"Unsupported scheduler action: {action}")
    spec = _catalogue()[job_id]
    plan = GOOGLE_JOBS[job_id]
    return [
        "gcloud",
        "scheduler",
        "jobs",
        action,
        "http",
        job_id,
        f"--location={location}",
        f"--project={project}",
        f"--schedule={plan.schedule}",
        f"--time-zone={DEFAULT_TIME_ZONE}",
        f"--uri={spec.build_uri(base_url)}",
        f"--http-method={DEFAULT_HTTP_METHOD}",
        f"--oidc-service-account-email={service_account}",
        f"--oidc-token-audience={base_url.rstrip('/')}",
        f"--attempt-deadline={plan.attempt_deadline_s}s",
        f"--max-retry-attempts={plan.retries}",
        f"--max-retry-duration={RETRY_WAIT_S if plan.retries else 0}s",
        f"--min-backoff={RETRY_WAIT_S}s",
        f"--max-backoff={RETRY_WAIT_S}s",
        "--max-doublings=0",
        f"--description={spec.description}",
        "--quiet",
    ]


def print_overview(base_url: str) -> None:
    """Every scheduled job, and whether it may move to Google."""
    known = _catalogue()
    print("Ready for Google (name them with --jobs):")
    for job_id, plan in GOOGLE_JOBS.items():
        note = f"  WAITS: {plan.waits_for}" if plan.waits_for else ""
        print(f"  {job_id} ({plan.schedule} {DEFAULT_TIME_ZONE}){note}")
        print(f"      {known[job_id].build_uri(base_url)}")
    print("\nStaying where they are:")
    for job_id, spec in known.items():
        if job_id not in GOOGLE_JOBS:
            print(f"  {job_id} ({spec.schedule} {DEFAULT_TIME_ZONE})")
            print(f"      {spec.build_uri(base_url)}")
            print(f"      {LEFT_ON_GITHUB.get(job_id, _NO_PLAN)}")
    print("\nNothing was changed.")


def sync_jobs(
    names: str,
    *,
    action: str = "sync",
    apply: bool = False,
    release: str = "",
    project: str = DEFAULT_PROJECT,
    location: str = DEFAULT_LOCATION,
    base_url: str = DEFAULT_BASE_URL,
    service_account: str = DEFAULT_SERVICE_ACCOUNT,
) -> None:
    """Create/update (``sync``), ``pause``, ``resume`` or ``delete`` named jobs."""
    job_ids = pick_jobs(names, release=release, creating=action in ("sync", "resume"))
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"Cloud Scheduler {action} [{mode}] project={project} location={location}")
    readable = True
    existing: dict[str, str] = {}
    try:
        existing = list_existing_jobs(project=project, location=location)
    except SyncError as exc:
        if apply:
            raise
        readable = False
        print(f"  Could not read which jobs exist, showing the plan only: {str(exc)[:200]}")

    done = 0
    for job_id in job_ids:
        if action == "sync":
            verb = "update" if job_id in existing else "create"
            cmd = build_sync_command(
                job_id,
                action=verb,
                project=project,
                location=location,
                base_url=base_url,
                service_account=service_account,
            )
        elif readable and job_id not in existing:
            print(f"[SKIP] {job_id}: not on Google")
            continue
        else:
            verb = action
            cmd = [
                "gcloud",
                "scheduler",
                "jobs",
                action,
                job_id,
                f"--location={location}",
                f"--project={project}",
                "--quiet",
            ]
        state = f" (now {existing[job_id]})" if existing.get(job_id) else ""
        print(f"[{verb.upper()}] {job_id}{state}")
        print(f"  + {shlex.join(cmd)}")
        if apply:
            _run_gcloud(cmd)
        done += 1

    outcome = "done" if apply else "would run; nothing was changed"
    print(f"Summary [{mode}]: {done} of {len(job_ids)} {outcome}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create, update, pause, resume or remove named Cloud Scheduler jobs."
    )
    parser.add_argument(
        "--jobs",
        default="",
        help="Comma-separated job names. Without it, print the overview and stop.",
    )
    action = parser.add_mutually_exclusive_group()
    for name, text in (
        ("pause", "Stop the named jobs from firing; keeps their settings."),
        ("resume", "Let the named, paused jobs fire again."),
        ("delete", "Remove the named jobs from Google."),
    ):
        action.add_argument(
            f"--{name}", dest="action", action="store_const", const=name, help=text
        )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Print the commands only (default)."
    )
    mode.add_argument("--apply", action="store_true", help="Run the commands.")
    parser.add_argument(
        "--release",
        default="",
        help="Named jobs whose waiting condition has been met.",
    )
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--location", default=DEFAULT_LOCATION)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument(
        "--service-account",
        default=DEFAULT_SERVICE_ACCOUNT,
        help="Account Google signs as; the server must be set to accept it.",
    )
    args = parser.parse_args(argv)
    if not args.jobs.strip() and (args.apply or args.action or args.release):
        parser.error("--apply, --pause, --resume, --delete and --release need --jobs")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.jobs.strip():
        print_overview(args.base_url)
        return 0
    try:
        sync_jobs(
            args.jobs,
            action=args.action or "sync",
            apply=args.apply,
            release=args.release,
            project=args.project,
            location=args.location,
            base_url=args.base_url,
            service_account=args.service_account,
        )
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
