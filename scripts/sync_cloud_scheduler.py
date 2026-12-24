#!/usr/bin/env python3
"""Put named Spark cron jobs on Google Cloud Scheduler, a few at a time.

    # what may run on Google, what stays where it is, and why
    python3 scripts/sync_cloud_scheduler.py

    # exactly what would be created or updated (changes nothing)
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out,read-recap-receipts

    # do it: a new job is created paused, so starting it is a step of its own
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --apply
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --resume --apply

    # stop or remove one; or take one whole group instead of names
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --pause --apply
    python3 scripts/sync_cloud_scheduler.py --jobs auto-clock-out --delete --apply
    python3 scripts/sync_cloud_scheduler.py --group first --pause --apply

Only jobs in ``GOOGLE_JOBS`` can be touched, and only by name or one group at a
time: nothing here acts on "all jobs". ``SCHEDULED_JOBS`` stays the record of
every scheduled job and of GitHub's schedule for it. The jobs without a plan
were stopped on purpose or stay on GitHub (``LEFT_ON_GITHUB`` says why), so they
need the owner's decision first.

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
        query_params=(("execute", "true"), ("limit", "50")),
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
        query_params=(("dry_run", "false"), ("max_seconds", "400")),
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
        query_params=(("dry_run", "false"), ("days", "120"), ("limit", "5")),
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
            ("limit", "25"),
            ("since_days", "45"),
            ("max_seconds", "120"),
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
            ("max_photos", "15"),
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
        job_id="tag-consumer-mentions",
        slug="tag-consumer-mentions",
        schedule="20 9 * * *",
        query_params=(("dry_run", "false"), ("max_calls", "30"), ("max_seconds", "240")),
        attempt_deadline_s=840,
        description="Daily recap consumer brand-mention tagger",
        workflow_file="tag-consumer-mentions.yml",
    ),
    CronJobSpec(
        job_id="tag-recap-photos",
        slug="tag-recap-photos",
        schedule="56 * * * *",
        query_params=(("dry_run", "false"), ("max_calls", "40"), ("max_seconds", "120")),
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

    group: str
    schedule: str
    attempt_deadline_s: int
    # 0 when the next run is minutes away anyway, so failures cannot pile up.
    retries: int = 0
    # Another planned job does this one's work. Kept so the change can be undone:
    # a group never creates or starts it, only its own name does.
    replaced_by: str = ""


# Not a GitHub job of its own. shift-ops-tick has the same work as a step, so
# this one ends when the tick runs on Google. For a while both may be on: they
# start in the same minute, and one lock lets only one of them do the work.
CLOCK_LINKS_SYNC = CronJobSpec(
    job_id="clock-links-sync",
    slug="clock-links",
    schedule="",
    query_params=(("action", "sync"), ("apply", "true")),
    description="Retry clock-in and clock-out rows a linked Sheet missed",
)

# The jobs that may run on Google. No two start in the same minute, so they do
# not all reach one server copy together. Each is safe to run twice at once or
# back to back (digest/tests/test_scheduler_double_runs.py and
# test_message_jobs_once.py), so GitHub's schedule can stay on as a backup.
# Cloud Run ends a request after 900 seconds (deploy-cloud-run.yml), so no
# deadline is longer. The jobs that read photos, places or comments, write
# drafts or offer open shifts stop themselves earlier and leave the rest for
# their next run. The other message jobs are short; when one is cut off, its
# retry goes on with the people who were not reached.
#
# The groups can be switched on one at a time. Only the last six send messages:
#   shifts   ambassadors, about their own shifts, recaps and documents
#   staff    Ignite staff only
#   clients  can reach people at a brand, on that brand's own switches
#   health   tells staff when a job is late or failing; goes on after those
#   shelf    waits for the owner's yes: can email a brand's shelf alert
#   monthly  waits for the owner's yes: these emails have never gone out
#
# Elsewhere, auto-clock-out puts one note in the ambassador's Spark
# notifications for each shift it closes: no text or email. And
# process-pos-feed-drops tells a client's own system about an import when that
# client has set up a webhook for it.
#
# The AI jobs' limits (in SCHEDULED_JOBS) and times keep a day where every one
# of them reaches its limit near $4, below the $5 that pauses background AI.
GOOGLE_JOBS: dict[str, GooglePlan] = {
    "auto-clock-out": GooglePlan("first", "14 * * * *", 120, retries=1),
    "clock-links-sync": GooglePlan(
        "first", "1-59/10 * * * *", 240, replaced_by="shift-ops-tick"
    ),
    "read-recap-receipts": GooglePlan("first", "4,19,34,49 * * * *", 840),
    "reconcile-tracker-rows": GooglePlan("first", "29,59 * * * *", 300),
    "build-recap-decks": GooglePlan("first", "7-59/10 * * * *", 540),
    "process-pos-feed-drops": GooglePlan("first", "44 * * * *", 300, retries=1),
    # Six runs a day keep the pace of late 2026 through the old photos.
    "tag-recap-photos": GooglePlan("photos", "52 */4 * * *", 360),
    "score-recap-photos": GooglePlan("photos", "42 */2 * * *", 480),
    "prebuild-feedback-themes": GooglePlan("comments", "32 */4 * * *", 600),
    "tag-consumer-mentions": GooglePlan("comments", "52 9 * * *", 540),
    "propose-recap-retailers": GooglePlan("places", "12 * * * *", 480),
    "geocode-events": GooglePlan("places", "2 */6 * * *", 720),
    "geocode-account-map": GooglePlan("places", "52 6 * * *", 600),
    "sheet-staffing-sync": GooglePlan("sheets", "9,24,39,54 * * * *", 240),
    # Both write to the same spreadsheet, so well apart.
    "daily-ld-recaps": GooglePlan("sheets", "2 11 * * *", 300, retries=1),
    "daily-ld-summary": GooglePlan("sheets", "16 11 * * *", 300, retries=1),
    "daily-recap-sheet-export": GooglePlan("sheets", "22 11 * * *", 300, retries=1),
    "link-walkin-recaps-to-requests": GooglePlan("sheets", "2 9 * * *", 300),
    # Without alert=true it only reports in its answer.
    "audit-brand-group-sheet-config": GooglePlan("sheets", "2 14 * * 1", 300),
    # Five brands a run, longest-waiting first. Add a start above 20 brands.
    "refresh-product-knowledge": GooglePlan("writing", "36 9-12 * * 1", 900),
    "weekly-client-summaries": GooglePlan("writing", "40 3,14 * * *", 900),
    # The second run writes only what the first did not reach.
    "monthly-client-drafts": GooglePlan("writing", "10,40 15 1 * *", 900),
    "brand-insights": GooglePlan("writing", "50 14 * * *", 900),
    # Seven steps in one request, so nearly the whole ten minutes. It starts no
    # step it has no time for (TICK_LAST_START_SECONDS in digest/cron_views.py).
    "shift-ops-tick": GooglePlan("shifts", "1-59/10 * * * *", 540),
    "shift-confirmations": GooglePlan("shifts", "6 * * * *", 300, retries=1),
    "walkup-draft-reminders": GooglePlan("shifts", "20 * * * *", 300, retries=1),
    "daily-document-expiry-reminders": GooglePlan("shifts", "0 17 * * *", 600, retries=1),
    "weekly-mileage-report": GooglePlan("staff", "0 13 * * 1", 300, retries=1),
    "recap-data-health": GooglePlan("staff", "3 14 * * 1", 540, retries=1),
    "abuse-usage-watch": GooglePlan("staff", "18 14 * * *", 300, retries=1),
    "audit-tenant-onboarding": GooglePlan("staff", "8 15 * * 1", 300, retries=1),
    # Each message is written down before it goes (utils/send_once.py), so a
    # second try sends only what surely did not go out.
    "saved-view-digests": GooglePlan("clients", "0 14 * * *", 600, retries=1),
    "client-weekly-digest": GooglePlan("clients", "30 14 * * 1", 600, retries=1),
    "weekly-buyer-digest": GooglePlan("clients", "0 15 * * 1", 600, retries=1),
    # Staff and each brand's own admins.
    "weekly-executive-summary": GooglePlan("clients", "30 15 * * 1", 600, retries=1),
    # Low stock can go to a brand's own contacts; kits go to ambassadors.
    "inventory-ops-alerts": GooglePlan("clients", "0 16 * * *", 300, retries=1),
    # 7:33 AM Pacific in winter, 8:33 AM in summer.
    "check-cron-health": GooglePlan("health", "33 15 * * *", 300, retries=1),
    # Emails a brand's shelf alert when the recap was approved before its photo
    # was read. Working hours only, because of that.
    "read-shelf-photos": GooglePlan("shelf", "22 14,17,20,23 * * *", 480),
    # A missed month cannot wait for the next one, so these start twice that day.
    "send-scheduled-client-reports": GooglePlan(
        "monthly", "32 14,18 1 * *", 900, retries=1
    ),
    "monthly-executive-snapshot": GooglePlan("monthly", "32 15,19 1 * *", 900, retries=1),
}

_OFF = "the owner keeps it off"
_STOPPED = f"stopped on purpose; {_OFF}"
_CRM = "writes drafts in the CRM; stays on GitHub"
_PRACTICE = "practice runs only"

# Why every other job has no plan.
LEFT_ON_GITHUB: dict[str, str] = {
    "daily-retail-rollup": f"emails a client's executives; {_OFF}",
    "daily-admin-digest": _STOPPED,
    "check-pilot-lifecycle": f"has no schedule and would message clients; {_OFF}",
    "generate-faq-proposals": f"has no schedule and would message clients; {_OFF}",
    "send-overdue-invoice-reminders": f"has no schedule and would email clients; {_OFF}",
    "sales-assist": _CRM,
    "sales-assist-renewals-due": _CRM,
    "sales-assist-renewals-quarterly": _CRM,
    "ai-batch-overnight": _PRACTICE,
    "tag-recap-photos-batch-submit": _PRACTICE,
    "tag-recap-photos-batch-collect": _PRACTICE,
    "reconcile-wingspan-payroll": _PRACTICE,
}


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


def group_names() -> list[str]:
    return list(dict.fromkeys(plan.group for plan in GOOGLE_JOBS.values()))


def jobs_in_group(group: str, *, creating: bool = True) -> str:
    """The group's job names for ``--jobs``. One that another job replaces is
    left out and named, so it never starts again with the rest."""
    ready: list[str] = []
    for job_id, plan in GOOGLE_JOBS.items():
        if plan.group != group:
            continue
        if creating and plan.replaced_by:
            print(f"[REPLACED] {job_id}: {plan.replaced_by} does its work")
        else:
            ready.append(job_id)
    return ",".join(ready)


def pick_jobs(names: str) -> list[str]:
    """Validate ``--jobs``. Refuses the whole request if any name is refused."""
    wanted = list(dict.fromkeys(n.strip() for n in names.split(",") if n.strip()))
    if not wanted:
        raise SyncError("Name at least one job with --jobs.")
    problems = [
        f"{name}: {LEFT_ON_GITHUB.get(name, 'unknown job')}"
        for name in wanted
        if name not in GOOGLE_JOBS
    ]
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
    print("Ready for Google (name them with --jobs, or take a --group):")
    for group in group_names():
        print(f" {group}")
        for job_id, plan in GOOGLE_JOBS.items():
            if plan.group != group:
                continue
            note = f"  ends when {plan.replaced_by} runs" if plan.replaced_by else ""
            print(f"  {job_id} ({plan.schedule} {DEFAULT_TIME_ZONE}){note}")
            print(f"      {known[job_id].build_uri(base_url)}")
    print("\nStaying where they are:")
    for job_id, spec in known.items():
        if job_id not in GOOGLE_JOBS:
            print(f"  {job_id} ({spec.schedule} {DEFAULT_TIME_ZONE})")
            print(f"      {spec.build_uri(base_url)}")
            print(f"      {LEFT_ON_GITHUB[job_id]}")
    print("\nNothing was changed.")


def sync_jobs(
    names: str,
    *,
    action: str = "sync",
    apply: bool = False,
    project: str = DEFAULT_PROJECT,
    location: str = DEFAULT_LOCATION,
    base_url: str = DEFAULT_BASE_URL,
    service_account: str = DEFAULT_SERVICE_ACCOUNT,
) -> None:
    """Create/update (``sync``), ``pause``, ``resume`` or ``delete`` named jobs.

    A new job is paused as soon as it is created. An update leaves a job
    running or paused, as it was.
    """

    def simple(verb: str, job_id: str) -> list[str]:
        return [
            "gcloud",
            "scheduler",
            "jobs",
            verb,
            job_id,
            f"--location={location}",
            f"--project={project}",
            "--quiet",
        ]

    job_ids = pick_jobs(names)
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
            cmds = [
                build_sync_command(
                    job_id,
                    action=verb,
                    project=project,
                    location=location,
                    base_url=base_url,
                    service_account=service_account,
                )
            ]
            if verb == "create":  # gcloud cannot create a job paused
                cmds.append(simple("pause", job_id))
        elif readable and job_id not in existing:
            print(f"[SKIP] {job_id}: not on Google")
            continue
        else:
            verb = action
            cmds = [simple(action, job_id)]
        state = f" (now {existing[job_id]})" if existing.get(job_id) else ""
        print(f"[{verb.upper()}] {job_id}{state}")
        for cmd in cmds:
            print(f"  + {shlex.join(cmd)}")
        if apply:
            _run_gcloud(cmds[0])
            for cmd in cmds[1:]:
                try:
                    _run_gcloud(cmd)
                except SyncError as exc:
                    raise SyncError(
                        f"{job_id} was created but NOT paused, so it runs on its schedule. "
                        f"Pause it: --jobs {job_id} --pause --apply\n{exc}"
                    ) from exc
        if verb == "create":
            print(f"  new jobs start paused; to start it: --jobs {job_id} --resume --apply")
        done += 1

    outcome = "done" if apply else "would run; nothing was changed"
    print(f"Summary [{mode}]: {done} of {len(job_ids)} {outcome}")
    if action not in ("pause", "delete"):
        return
    for job_id, plan in GOOGLE_JOBS.items():
        if plan.replaced_by not in job_ids or existing.get(job_id) == "ENABLED":
            continue
        # Its work was the replaced job's, which must start again.
        print(f"NEXT: {plan.replaced_by} also did the work of {job_id}. Start that one now:")
        script = "  python3 scripts/sync_cloud_scheduler.py"
        if job_id not in existing:
            print(f"{script} --jobs {job_id} --apply")
        print(f"{script} --jobs {job_id} --resume --apply")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create, update, pause, resume or remove named Cloud Scheduler jobs."
    )
    parser.add_argument(
        "--jobs",
        default="",
        help="Comma-separated job names. Without names or a group, print the overview.",
    )
    parser.add_argument(
        "--group",
        default="",
        choices=["", *group_names()],
        help="One group of planned jobs, instead of --jobs.",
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
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--location", default=DEFAULT_LOCATION)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument(
        "--service-account",
        default=DEFAULT_SERVICE_ACCOUNT,
        help="Account Google signs as; the server must be set to accept it.",
    )
    args = parser.parse_args(argv)
    if args.jobs.strip() and args.group:
        parser.error("Use --jobs or --group, not both")
    if not (args.jobs.strip() or args.group) and (args.apply or args.action):
        parser.error("--apply, --pause, --resume and --delete need --jobs or --group")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    action = args.action or "sync"
    if not (args.jobs.strip() or args.group):
        print_overview(args.base_url)
        return 0
    try:
        names = args.jobs or jobs_in_group(args.group, creating=action in ("sync", "resume"))
        sync_jobs(
            names,
            action=action,
            apply=args.apply,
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
