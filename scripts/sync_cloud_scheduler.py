#!/usr/bin/env python3
"""Idempotently sync Spark's 54 scheduled cron jobs to Google Cloud Scheduler.

Targets 51 unique `/internal/cron/*` endpoints across all scheduled automations
(`weekly-client-summaries` and `monthly-client-drafts` share
`/internal/cron/generate-weekly-client-summaries`; `sales-assist`,
`sales-assist-renewals-due`, and `sales-assist-renewals-quarterly` share
`/internal/cron/sales-assist` with distinct query params; `daily-retail-rollup`
consolidates its 19:00, 20:00, and 21:00 UTC triggers into `0 19,20,21 * * *`;
plus the Cloud Scheduler-native `check-pilot-lifecycle`,
`generate-faq-proposals`, and `send-overdue-invoice-reminders` crons).

Defaults to `--dry-run` (safe offline/unauthenticated preview). Pass `--apply`
with `INTERNAL_CRON_SECRET` (or `--secret-name`) to create/update live Cloud
Scheduler HTTP POST jobs in GCP.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import urlencode

DEFAULT_PROJECT = "spark-479222"
DEFAULT_LOCATION = "us-central1"
DEFAULT_BASE_URL = "https://spark-api-new-490085168610.us-central1.run.app"
DEFAULT_SECRET_ENV = "INTERNAL_CRON_SECRET"
DEFAULT_TIME_ZONE = "Etc/UTC"
DEFAULT_HTTP_METHOD = "POST"

# Exponential retry backoff policy for transient Cloud Run / network failures.
DEFAULT_MAX_RETRY_ATTEMPTS = 3
DEFAULT_MAX_RETRY_DURATION = "300s"
DEFAULT_MIN_BACKOFF = "10s"
DEFAULT_MAX_BACKOFF = "120s"
DEFAULT_MAX_DOUBLINGS = 4

# Candidate single-char delimiters for `gcloud` ArgDict `^<delim>^` escaping.
# Excludes `^` (alt-delim marker), `,` (default delim), `=` (key-value op),
# whitespace, quotes, and backslash.
_GCLOUD_HEADER_DELIM_CANDIDATES = (
    "@|:;~!#%&_+-*/?.<>[]{}()"
    "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
)


@dataclass(frozen=True)
class CronJobSpec:
    job_id: str
    slug: str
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


# Opt-in / dry-run-safe Cloud Scheduler specs kept separate from SCHEDULED_JOBS
# so adding them never silently creates or fires live jobs without explicit
# review (`--include-optional`).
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


def redact_text(text: str, secret: str | None = None) -> str:
    """Ensure secret values never leak into stdout or stderr."""
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "<REDACTED>")
    return cleaned


def redact_command(cmd: list[str], secret: str | None = None) -> list[str]:
    """Return a copy of `cmd` with `X-Cron-Secret` and any raw secret redacted."""
    redacted: list[str] = []
    for arg in cmd:
        if "X-Cron-Secret=" in arg:
            prefix, _, _ = arg.partition("X-Cron-Secret=")
            redacted.append(f"{prefix}X-Cron-Secret=<REDACTED>")
        else:
            redacted.append(redact_text(arg, secret))
    return redacted


def resolve_cron_secret(
    *,
    secret_env: str,
    secret_name: str,
    project: str,
    apply: bool,
) -> str:
    """Resolve INTERNAL_CRON_SECRET from env or GCP Secret Manager.

    In `--dry-run`, missing secrets return empty string so offline previews
    never fail. In `--apply`, a non-empty secret is mandatory.
    """
    env_val = (os.environ.get(secret_env) or "").strip()
    if env_val:
        return env_val

    if not apply:
        return ""

    if secret_name:
        cmd = [
            "gcloud",
            "secrets",
            "versions",
            "access",
            "latest",
            f"--secret={secret_name}",
            f"--project={project}",
            "--quiet",
        ]
        try:
            proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
            val = proc.stdout.strip()
            if val:
                return val
        except FileNotFoundError as exc:
            raise RuntimeError("gcloud CLI not found while accessing Secret Manager") from exc
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or exc.stdout or "").strip()
            raise RuntimeError(
                f"Failed to read secret {secret_name!r} from Secret Manager: {err}"
            ) from exc

    raise RuntimeError(
        f"Missing cron secret: set {secret_env} or pass --secret-name for --apply."
    )


def list_existing_jobs(
    *, project: str, location: str, apply: bool
) -> dict[str, dict]:
    """Fetch existing Cloud Scheduler jobs keyed by short job ID."""
    cmd = [
        "gcloud",
        "scheduler",
        "jobs",
        "list",
        f"--location={location}",
        f"--project={project}",
        "--format=json",
        "--quiet",
    ]
    try:
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        if not apply:
            return {}
        raise RuntimeError("gcloud CLI not found on PATH") from exc
    except subprocess.CalledProcessError as exc:
        if not apply:
            return {}
        err = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"Failed to list Cloud Scheduler jobs: {err}") from exc

    raw = (proc.stdout or "[]").strip() or "[]"
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        if not apply:
            return {}
        raise RuntimeError(f"Invalid JSON from gcloud scheduler jobs list: {exc}") from exc

    existing: dict[str, dict] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            full_name = str(item.get("name") or "")
            if full_name:
                short_id = full_name.rsplit("/", 1)[-1]
                existing[short_id] = item
    return existing


def _format_gcloud_header_arg(header_name: str, secret: str) -> str:
    """Format a `gcloud` ArgDict `key=value` entry, escaping `,` and `^`."""
    raw = f"{header_name}={secret}"
    if "," not in raw and "^" not in raw:
        return raw
    for delim in _GCLOUD_HEADER_DELIM_CANDIDATES:
        if delim not in raw:
            return f"^{delim}^{raw}"
    raise ValueError(
        "Unable to select a safe gcloud ArgDict delimiter for header value"
    )


def build_scheduler_command(
    spec: CronJobSpec,
    *,
    action: str,
    project: str,
    location: str,
    base_url: str,
    secret: str,
) -> list[str]:
    """Construct `gcloud scheduler jobs (create|update) http ...` argv."""
    if action not in ("create", "update"):
        raise ValueError(f"Unsupported scheduler action: {action}")

    header_arg = _format_gcloud_header_arg("X-Cron-Secret", secret)
    header_flag = (
        f"--headers={header_arg}"
        if action == "create"
        else f"--update-headers={header_arg}"
    )

    cmd = [
        "gcloud",
        "scheduler",
        "jobs",
        action,
        "http",
        spec.job_id,
        f"--location={location}",
        f"--project={project}",
        f"--schedule={spec.schedule}",
        f"--time-zone={DEFAULT_TIME_ZONE}",
        f"--uri={spec.build_uri(base_url)}",
        f"--http-method={DEFAULT_HTTP_METHOD}",
        header_flag,
        f"--attempt-deadline={spec.attempt_deadline_s}s",
        f"--max-retry-attempts={DEFAULT_MAX_RETRY_ATTEMPTS}",
        f"--max-retry-duration={DEFAULT_MAX_RETRY_DURATION}",
        f"--min-backoff={DEFAULT_MIN_BACKOFF}",
        f"--max-backoff={DEFAULT_MAX_BACKOFF}",
        f"--max-doublings={DEFAULT_MAX_DOUBLINGS}",
        "--quiet",
    ]
    if spec.description:
        cmd.append(f"--description={spec.description}")
    return cmd


def sync_jobs(
    *,
    apply: bool,
    project: str,
    location: str,
    base_url: str,
    secret_name: str,
    secret_env: str,
    include_optional: bool = False,
) -> int:
    secret = resolve_cron_secret(
        secret_env=secret_env,
        secret_name=secret_name,
        project=project,
        apply=apply,
    )
    effective_secret = secret or "<REDACTED>"
    existing = list_existing_jobs(project=project, location=location, apply=apply)
    jobs_to_sync = (
        SCHEDULED_JOBS + OPTIONAL_SCHEDULED_JOBS
        if include_optional
        else SCHEDULED_JOBS
    )

    mode_label = "APPLY" if apply else "DRY-RUN"
    print(
        f"Cloud Scheduler sync [{mode_label}] project={project} location={location} "
        f"base_url={base_url.rstrip('/')} jobs={len(jobs_to_sync)} "
        f"existing={len(existing)}"
    )

    created = 0
    updated = 0
    for spec in jobs_to_sync:
        action = "update" if spec.job_id in existing else "create"
        cmd = build_scheduler_command(
            spec,
            action=action,
            project=project,
            location=location,
            base_url=base_url,
            secret=effective_secret,
        )
        safe_cmd = redact_command(cmd, secret)
        print(f"[{action.upper()}] {spec.job_id} ({spec.schedule} {DEFAULT_TIME_ZONE}) -> {spec.build_uri(base_url)}")
        print("  +", " ".join(safe_cmd))

        if apply:
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as exc:
                err = redact_text((exc.stderr or exc.stdout or "").strip(), secret)
                print(
                    f"ERROR syncing {spec.job_id}: {err}",
                    file=sys.stderr,
                )
                return exc.returncode or 1

        if action == "create":
            created += 1
        else:
            updated += 1

    print(f"Summary [{mode_label}]: total={len(jobs_to_sync)} create={created} update={updated}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Idempotently sync Spark Cloud Scheduler HTTP jobs."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview create/update commands without mutating GCP (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Execute gcloud scheduler create/update commands against GCP.",
    )
    parser.add_argument(
        "--project",
        default=DEFAULT_PROJECT,
        help=f"GCP project ID (default: {DEFAULT_PROJECT}).",
    )
    parser.add_argument(
        "--region",
        "--location",
        dest="location",
        default=DEFAULT_LOCATION,
        help=f"Cloud Scheduler location/region (default: {DEFAULT_LOCATION}).",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Target Cloud Run base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--secret-name",
        default="",
        help="Optional GCP Secret Manager secret name for INTERNAL_CRON_SECRET.",
    )
    parser.add_argument(
        "--secret-env",
        default=DEFAULT_SECRET_ENV,
        help=f"Environment variable holding X-Cron-Secret (default: {DEFAULT_SECRET_ENV}).",
    )
    parser.add_argument(
        "--include-optional",
        action="store_true",
        help="Include dry-run-safe opt-in jobs from OPTIONAL_SCHEDULED_JOBS.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    apply = bool(args.apply)
    try:
        return sync_jobs(
            apply=apply,
            project=args.project,
            location=args.location,
            base_url=args.base_url,
            secret_name=args.secret_name,
            secret_env=args.secret_env,
            include_optional=bool(args.include_optional),
        )
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
