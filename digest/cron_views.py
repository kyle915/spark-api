"""
HTTP entry points the scheduler hits to fire scheduled jobs.

This module exposes the admin digest as a POST endpoint so a cron
runner (GitHub Actions, Cloud Scheduler, Render Cron, etc.) can
trigger it on a wall-clock schedule. The endpoint runs the existing
`send_admin_digest` management command synchronously — for a tenant
of any reasonable size this returns in well under 30 seconds.

Security posture:
  - `X-Cron-Secret` HTTP header must match `settings.INTERNAL_CRON_SECRET`
  - Unauthenticated otherwise (no Django auth — the secret is the only
    barrier). The endpoint URL is also obfuscated (`/internal/cron/…`)
    to keep it off opportunistic-scanner radar, but the secret check
    is the real guard.
  - Returns 401 on bad/missing secret, 503 if the secret env var
    isn't configured (fail-closed rather than fail-open).

Why not just expose it via Cloud Scheduler → OIDC auth? That works
but adds GCP-specific plumbing the user would have to wire per
environment. A simple header-secret keeps the option open to host
on any cron runner with a curl-shaped trigger.
"""

from __future__ import annotations

import io
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from django.core.management import call_command
from django.core.management.base import CommandError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)


from digest.cron_core import (  # noqa: E402, F401
    _check_secret,
    _concise_exc,
    cron_advisory_lock,
    job_ran,
    locked_answer,
    mark_checked,
)


from digest.cron_digest_views import (  # noqa: E402, F401
    SendActivationRemindersView,
    SendAdminDigestView,
    SendAmbassadorJobRemindersView,
    SendClientWeeklyDigestView,
    SendDocumentExpiryRemindersView,
    SendExecutiveSummaryView,
    SendNewGigDigestView,
    SendOpenShiftAlertsView,
    SendPaymentNotificationsView,
    SendPreShiftChecklistsView,
    SendRecapNudgesView,
    SendRecapRemindersView,
    SendScheduledClientReportsView,
    SendWalkupDraftRemindersView,
)

from digest.cron_maintenance_views import (  # noqa: E402, F401
    AuditAccessMisuseView,
    AuditBaAccountsView,
    AuditBrandGroupSheetConfigView,
    AuditClientSubmissionsView,
    AuditIgniteDomainAccountsView,
    AuditLdTrackerSyncView,
    AuditLegacyRecapsView,
    AuditNumberFixesView,
    AuditRecapProductOptionsView,
    AuditRequestStatusesView,
    AuditRoutingStateView,
    AuditTenantAccountSpendView,
    AuditTenantConsumersView,
    AuditTenantOnboardingView,
    AuditTorchPlanBucketsView,
    AuditTorchRecapsView,
    BackfillAmbassadorCoordinatesView,
    BackfillEventCoordinatesView,
    BackfillEventStateView,
    BackfillGirlBeerReceiptsView,
    BackfillLdMasterTrackerView,
    BackfillRecapRetailersView,
    BackfillRequestRmmRoutingView,
    BackfillStoreRecapNamesView,
    BackfillTorchPublicFormSheetView,
    DumpFieldSamplingView,
    DumpRecapFieldsView,
    DumpTenantReceiptsView,
    RepairApprovedEventStatusView,
    RepairEventDatesView,
    RepairMissingEventsForApprovedRequestsView,
    RepairRequestActivationTimeView,
)

from digest.cron_sheet_export_views import (  # noqa: E402, F401
    AddLdOthersRowView,
    AddLdTypeRowsView,
    BuildPoliTabView,
    BuildTorchCombinedTabView,
    DescribeSheetTabsView,
    DiagnoseTorchSheetView,
    ExplainRequestMirrorView,
    ExportExpenseReceiptsView,
    ExportGirlbeerSummaryView,
    ExportLdRecapsView,
    ExportLdSummaryView,
    ExportRecapPdfView,
    ExportRecapsToSheetView,
    FixLdKpiTotalsView,
    FixLdOrphanLogRowsView,
    FlattenTorchSheetView,
    ReconcileTrackerRowsView,
    ReflowTorchSheetView,
    SyncEventCalendarScheduleView,
    SyncSheetStaffingView,
    SyncTenantToSheetIncrementalView,
    WeeklyMileageReportView,
)

# A job that goes brand by brand starts no other brand after this long. Cloud
# Run ends a request after 15 minutes, and one brand can wait on the AI service.
BRAND_LOOP_SECONDS = 600


@method_decorator(csrf_exempt, name="dispatch")
class GenerateWeeklyNarrationView(View):
    """POST `/internal/cron/generate-weekly-narration`.

    Writes the admin-only weekly narration from insight buckets. Dry-run
    is the default (stores nothing, calls no model). ``dry_run=false``
    passes ``--apply``. This endpoint never sends email.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw = (request.GET.get("dry_run") or request.POST.get("dry_run") or "true").lower()
        dry_run = raw not in ("0", "false", "no", "off")
        tenant = (request.GET.get("tenant_id") or request.POST.get("tenant_id") or "").strip()
        week_start = (request.GET.get("week_start") or request.POST.get("week_start") or "").strip()
        if tenant:
            try:
                int(tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id must be an integer"},
                    status=400,
                )

        cmd_args: list[str] = []
        if not dry_run:
            cmd_args.append("--apply")
        if tenant:
            cmd_args.extend(["--tenant-id", tenant])
        if week_start:
            cmd_args.extend(["--week-start", week_start])

        out = io.StringIO()
        try:
            call_command("generate_weekly_narration", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Weekly narration cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc)},
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "endpoint": "generate-weekly-narration",
                "dry_run": dry_run,
                "emails_sent": 0,
                "output": out.getvalue(),
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class GenerateWeeklyClientSummariesView(View):
    """POST `/internal/cron/generate-weekly-client-summaries`.

    Drafts last week's written summary for each brand that had approved
    recaps, for Ignite staff to review in Spark. Dry-run is the default
    (lists the brands, calls no model, stores nothing); ``dry_run=false``
    writes the drafts. A brand that already has a draft for the week is
    left alone, so staff edits are never overwritten. ``period=month``
    drafts last month's client email instead (``week_start`` is then any
    day in the month). This endpoint never sends email, Slack or texts.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from recaps.weekly_summary import (
            PERIODS,
            catch_up_week_drafts,
            generate_week_drafts,
            period_bounds,
            week_bounds,
        )
        from utils.ai_telemetry import is_daily_spend_cap_exceeded

        raw = (request.GET.get("dry_run") or request.POST.get("dry_run") or "true").lower()
        dry_run = raw not in ("0", "false", "no", "off")
        tenant = (request.GET.get("tenant_id") or request.POST.get("tenant_id") or "").strip()
        week_start = (request.GET.get("week_start") or request.POST.get("week_start") or "").strip()
        raw_lookback = (
            request.GET.get("lookback_weeks")
            or request.POST.get("lookback_weeks")
            or ""
        ).strip()
        tenant_id = None
        if tenant:
            try:
                tenant_id = int(tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id must be an integer"},
                    status=400,
                )
        lookback_weeks = 1
        if raw_lookback:
            try:
                lookback_weeks = int(raw_lookback)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "lookback_weeks must be an integer"},
                    status=400,
                )
            if lookback_weeks < 1 or lookback_weeks > 12:
                return JsonResponse(
                    {"ok": False, "error": "lookback_weeks must be between 1 and 12"},
                    status=400,
                )
        period = (request.GET.get("period") or request.POST.get("period") or "week").lower()
        if period not in PERIODS:
            return JsonResponse(
                {"ok": False, "error": "period must be week or month"},
                status=400,
            )
        # With no date, a week is the last finished one by the server's date,
        # as before; a month is the last finished calendar month.
        if period == "week" and not week_start:
            bounds = week_bounds(None)
        else:
            bounds = period_bounds(period, week_start)
        if bounds is None:
            return JsonResponse(
                {"ok": False, "error": "week_start must be YYYY-MM-DD"},
                status=400,
            )

        with cron_advisory_lock("generate-weekly-client-summaries") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                if period == "week" and not week_start and lookback_weeks > 1:
                    summary = catch_up_week_drafts(
                        lookback_weeks=lookback_weeks,
                        tenant_id=tenant_id,
                        apply=not dry_run,
                        deadline=time.monotonic() + BRAND_LOOP_SECONDS,
                    )
                else:
                    summary = generate_week_drafts(
                        bounds[0],
                        bounds[1],
                        tenant_id=tenant_id,
                        apply=not dry_run,
                        period=period,
                        deadline=time.monotonic() + BRAND_LOOP_SECONDS,
                    )
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Weekly client summaries cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc)},
                    status=500,
                )
        # Paused by the daily AI stop is not a failure: the next run writes them.
        failed = bool(summary["failed"]) and not is_daily_spend_cap_exceeded()
        return JsonResponse(
            {
                "ok": not failed,
                "endpoint": "generate-weekly-client-summaries",
                "dry_run": dry_run,
                **summary,
            },
            status=500 if failed else 200,
        )


@method_decorator(csrf_exempt, name="dispatch")
class GenerateBrandInsightsView(View):
    """POST `/internal/cron/generate-brand-insights`.

    Works out each brand's store recommendations ("where to go next") and
    alerts (last finished week) from approved recaps, and stores new and
    changed ones as DRAFTS for Ignite staff to publish in Spark (Client
    summaries > Store insights). Findings staff already published or hid
    are left alone. Dry-run is the default (lists what each brand would get,
    calls no model, stores nothing); ``dry_run=false`` writes. Optional
    ``tenant_id``. This endpoint never sends email, Slack or texts.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from brand_insights.service import generate_all

        raw = (request.GET.get("dry_run") or request.POST.get("dry_run") or "true").lower()
        dry_run = raw not in ("0", "false", "no", "off")
        tenant = (request.GET.get("tenant_id") or request.POST.get("tenant_id") or "").strip()
        tenant_id = None
        if tenant:
            try:
                tenant_id = int(tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id must be an integer"},
                    status=400,
                )
        with cron_advisory_lock("generate-brand-insights") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                summary = generate_all(
                    tenant_id=tenant_id,
                    apply=not dry_run,
                    deadline=time.monotonic() + BRAND_LOOP_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Brand insights cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc)},
                    status=500,
                )
        return JsonResponse(
            {
                "ok": not summary["failed"],
                "endpoint": "generate-brand-insights",
                "dry_run": dry_run,
                **summary,
            },
            status=500 if summary["failed"] else 200,
        )


@method_decorator(csrf_exempt, name="dispatch")
class DedupeSkillsView(View):
    """POST `/internal/cron/dedupe-skills`.

    Fires `dedupe_skills` — merges duplicate global Skill rows
    (case-insensitive name): AmbassadorSkill links are repointed to the
    lowest-id keeper (redundant double-links dropped), then the duplicate
    Skill rows are deleted. The command refuses to run if any relation other
    than AmbassadorSkill points at Skill. One-off manual cleanup approved by
    Kyle (the create-side guard shipped in #772 stops new duplicates).

    SAFE — DRY-RUN by default; only an explicit `execute=true` writes.

    Body / query params (all optional):
      - execute: "1"/"true"/"yes" — apply the merge (default OFF → dry-run).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw = (
            request.GET.get("execute") or request.POST.get("execute") or ""
        ).lower()
        execute = raw in ("1", "true", "yes", "on")

        out = io.StringIO()
        try:
            call_command("dedupe_skills", stdout=out, execute=execute)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Skill dedupe cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {"ok": True, "executed": execute, "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "dedupe-skills"})


@method_decorator(csrf_exempt, name="dispatch")
class ApplyGirlBeerBrandingView(View):
    """POST `/internal/cron/apply-girl-beer-branding`.

    Fires `apply_girl_beer_branding` — sets Tenant.image (logo), a light
    TenantTheme (brand purple #830DFF, sampled from the live girlbeer.com
    stylesheet), and the "girlbeer" ReceiptCampaign's hero_image /
    product_image, all downloaded from the official girlbeer.com storefront.
    Requested by Kyle to make /c/girlbeer look like the real Girl Beer
    brand instead of Spark's neutral default. One-off manual apply —
    idempotent (each of the three writes skips if already set, unless
    `force=true`).

    SAFE — DRY-RUN IS THE DEFAULT. dry_run=true → no writes, just narrates
    what would happen. Set dry_run=false to apply.

    Body / query params (all optional):
      - dry_run: "1"/"true"/"yes" — preview only (default ON → dry-run).
      - force: "1"/"true"/"yes" — re-download + overwrite already-set values.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        dry_run_raw = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or "1"
        ).lower()
        dry_run = dry_run_raw in ("1", "true", "yes", "on")
        force_raw = (
            request.GET.get("force") or request.POST.get("force") or ""
        ).lower()
        force = force_raw in ("1", "true", "yes", "on")

        out = io.StringIO()
        try:
            call_command(
                "apply_girl_beer_branding",
                stdout=out,
                dry_run=dry_run,
                force=force,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("apply-girl-beer-branding cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {"ok": True, "dry_run": dry_run, "force": force, "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "apply-girl-beer-branding"})


@method_decorator(csrf_exempt, name="dispatch")
class SendShiftConfirmationsView(View):
    """POST `/internal/cron/shift-confirmations`.

    Fires the `send_shift_confirmations` command — the day-before
    "confirm you're in" push for every approved shift starting within
    `lead_hours` (default 26, once per shift via
    confirmation_requested_at), plus the morning-of "still unconfirmed"
    alert email to the Ignite team for shifts starting within
    `alert_hours` (default 4, once per row via unconfirmed_alerted_at).
    Designed for an hourly GHA cron; windows are wider than the cadence
    so nothing slips between runs.

    Body / query params (all optional):
      - lead_hours: int (default 26)
      - alert_hours: int (default 4)
      - dry_run: "1" / "true" / "yes" — log, send nothing, stamp nothing.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        def _int(name: str, default: int) -> int | None:
            raw = request.GET.get(name) or request.POST.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        lead_hours = _int("lead_hours", 26)
        alert_hours = _int("alert_hours", 4)
        if lead_hours is None or alert_hours is None:
            return JsonResponse(
                {"ok": False, "error": "lead_hours/alert_hours must be integers"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = [
            "--lead-hours", str(lead_hours),
            "--alert-hours", str(alert_hours),
        ]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            with cron_advisory_lock("shift-confirmations", needed=not dry_run) as acquired:
                if not acquired:
                    return locked_answer()
                call_command("send_shift_confirmations", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Shift confirmations cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "ok": True,
                "lead_hours": lead_hours,
                "alert_hours": alert_hours,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class ProvisionReviewAmbassadorView(View):
    """POST `/internal/cron/provision-review-ambassador`.

    One-off, secret-gated provisioning of the app-store review BA login
    (see ambassadors/management/commands/seed_review_ambassador.py).
    Bounded HARD to a single allow-listed email so this endpoint can
    never touch any other account — the password arrives in the POST
    body (never the URL/logs).

    Body params: email (must be allow-listed), password.
    """

    # Only this account may be provisioned through the public endpoint.
    _ALLOWED = {"kylechristiansen93@gmail.com"}

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        email = (
            request.POST.get("email") or request.GET.get("email") or ""
        ).strip().lower()
        password = request.POST.get("password") or request.GET.get("password") or ""
        if email not in self._ALLOWED:
            return JsonResponse(
                {"ok": False, "error": "email not allow-listed"}, status=400
            )
        if not password:
            return JsonResponse(
                {"ok": False, "error": "password required"}, status=400
            )

        out = io.StringIO()
        try:
            call_command(
                "seed_review_ambassador",
                "--email", email,
                "--password", password,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Review-ambassador provisioning failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc)},
                status=500,
            )
        # Never echo the password back; log is the command's own summary.
        return JsonResponse({"ok": True, "log": out.getvalue()})


@method_decorator(csrf_exempt, name="dispatch")
class ImportEventScheduleView(View):
    """POST `/internal/cron/import-event-schedule`.

    Bulk-creates a client's activation schedule (approved Requests + approved
    Events on the Master Tracker) from a committed JSON file, via the
    `import_event_schedule` command — which reuses the same importer the admin
    Bulk Upload UI calls (per-store+start-time DEDUP, atomic rollback). Used to
    load Stone House Bread's Q2–Q3 2026 Kroger sampling schedule without
    hand-copying tenant IDs into a sheet (the command resolves tenant +
    Retail Sampling type + Eastern timezone by name).

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes the events:
    the import runs with dry_run=True unless `execute=true` is passed. (The
    command does idempotent get_or_create on the tenant's EventType /
    RequestType / approved statuses regardless, since the rows can't validate
    without them — but that's safe, reusable setup, not the bulk data.)

    Body / query params (all optional):
      - execute: "1"/"true"/"yes" — perform the writes. Default OFF → dry-run.
      - schedule: schedule key (default "stone_house_q2q3_2026").
      - tenant_name: override the tenant name baked into the schedule JSON.

    The command's full stdout report (resolved IDs, timezone sample, per-row
    outcomes) is captured and returned verbatim under `report`.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        # DRY-RUN is the default: only an explicit execute=true writes events.
        execute = _bool("execute", default=False)
        schedule = (
            request.GET.get("schedule")
            or request.POST.get("schedule")
            or "stone_house_q2q3_2026"
        )
        tenant_name = (
            request.GET.get("tenant_name") or request.POST.get("tenant_name") or None
        )

        # Opt-in: create the tenant when the schedule is for a brand-new
        # client (name + slug, owned by the command's owner-email). Happens
        # even on dry-run — same idempotent-setup rationale as EventType.
        create_tenant = _bool("create_tenant", default=False)

        cmd_kwargs: dict[str, Any] = {"schedule": schedule, "commit": execute}
        if tenant_name:
            cmd_kwargs["tenant_name"] = tenant_name
        if create_tenant:
            cmd_kwargs["create_tenant"] = True

        out = io.StringIO()
        try:
            call_command("import_event_schedule", stdout=out, **cmd_kwargs)
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Import event schedule failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "executed": execute,
                    "schedule": schedule,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "schedule": schedule,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "import-event-schedule"})


@method_decorator(csrf_exempt, name="dispatch")
class VerifyUserView(View):
    """POST `/internal/cron/verify-user`.

    Marks a user verified + active (gqlauth `UserStatus.verified=True`,
    `is_active=True`) so they can sign in — via the `verify_user` command.
    Unblocks a client/RMM user stuck at "Please verify your account" when the
    create-client flow left them unverified. Does NOT touch role/password.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger only reports the user's
    current state; pass `execute=true` to apply.

    Body / query params:
      - email: REQUIRED — the account to verify.
      - execute: "1"/"true"/"yes" — apply. Default OFF → dry-run.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        execute = _bool("execute", default=False)
        email = request.GET.get("email") or request.POST.get("email")
        if not email:
            return JsonResponse(
                {"ok": False, "error": "email-required"}, status=400
            )

        out = io.StringIO()
        try:
            call_command("verify_user", email=email, commit=execute, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("verify_user failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "executed": execute,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse({"executed": execute, "report": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "verify-user"})


@method_decorator(csrf_exempt, name="dispatch")
class DemoteAdminView(View):
    """POST `/internal/cron/demote-admin`.

    Strip platform-admin access from a user by email: clears `is_staff` and
    `is_superuser` (this is what removes Django `/admin/` access). The
    in-app GraphQL admin surfaces are removed in CODE via
    `utils.graphql.permissions.IGNITE_ADMIN_EXCLUDE` (the @igniteproductions.co
    domain otherwise auto-grants admin), so this endpoint handles only the
    DB-flag side.

    A `role` of "spark-admin" is reassigned to a non-admin role (the FK is NOT
    NULL, so we reassign rather than clear). Default target is "client", the
    only safe demotion target — the inverted `role == "client"` gates restrict
    it to the user's own tenant (a removed admin has none → no data), whereas
    "ambassador" would fall through those gates to the admin branch. A
    non-spark-admin role is left as-is.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger only reports the user's
    current flags; pass `apply=true` to write.

    Body / query params:
      - email: REQUIRED — the account to demote.
      - apply: "1"/"true"/"yes" — apply. Default OFF → dry-run.
      - demote_to: target role slug for a spark-admin (default "client").
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        email = (request.GET.get("email") or request.POST.get("email") or "").strip()
        if not email:
            return JsonResponse({"ok": False, "error": "email-required"}, status=400)
        apply = _bool("apply", default=False)

        from django.contrib.auth import get_user_model

        User = get_user_model()
        user = (
            User.objects.select_related("role").filter(email__iexact=email).first()
        )
        if user is None:
            return JsonResponse(
                {"ok": False, "error": "user-not-found", "email": email}, status=404
            )

        from tenants.models import Role

        # Target non-admin role for a spark-admin (the role FK is NOT NULL, so
        # we reassign rather than clear). "client" is the only safe demotion
        # target: the inverted `role == "client"` gates restrict it to the
        # user's own tenant (a removed admin has none → no data), whereas
        # "ambassador" would fall through those gates to the admin branch.
        demote_to = (
            request.GET.get("demote_to") or request.POST.get("demote_to") or "client"
        ).strip().lower()
        cur_role = getattr(user.role, "slug", None)

        before = {
            "email": user.email,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
            "role": cur_role,
            "is_active": user.is_active,
        }
        will_reassign_role = cur_role == Role.SPARK_ADMIN_SLUG
        if not apply:
            return JsonResponse(
                {
                    "ok": True,
                    "dry_run": True,
                    "before": before,
                    "planned": {
                        "is_staff": False,
                        "is_superuser": False,
                        "role": demote_to if will_reassign_role else cur_role,
                    },
                    "note": (
                        "clears Django /admin/ flags; reassigns a spark-admin "
                        "role to the demote_to role; @ignite domain admin is "
                        "cleared in-app via IGNITE_ADMIN_EXCLUDE"
                    ),
                }
            )

        changed: list[str] = []
        if user.is_staff:
            user.is_staff = False
            changed.append("is_staff")
        if user.is_superuser:
            user.is_superuser = False
            changed.append("is_superuser")
        if will_reassign_role:
            target = Role.objects.filter(slug=demote_to).first()
            if target is None:
                return JsonResponse(
                    {"ok": False, "error": "demote-to-role-not-found",
                     "demote_to": demote_to, "before": before}, status=422
                )
            user.role = target
            changed.append("role")
        if changed:
            user.save(update_fields=changed)

        fresh = User.objects.select_related("role").filter(pk=user.pk).first()
        after = {
            "email": fresh.email,
            "is_staff": fresh.is_staff,
            "is_superuser": fresh.is_superuser,
            "role": getattr(fresh.role, "slug", None),
            "is_active": fresh.is_active,
        }
        return JsonResponse(
            {"ok": True, "applied": True, "changed_fields": changed,
             "before": before, "after": after}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "demote-admin"})


@method_decorator(csrf_exempt, name="dispatch")
class EnsureAmbassadorProfileView(View):
    """POST `/internal/cron/ensure-ambassador-profile`.

    Give an EXISTING user a BA (Ambassador) profile so the mobile BA flows
    ("my gigs / today", apply, accept shift offers — all keyed on
    `Ambassador.objects.get(user=...)`) resolve for them. Used to let a
    staff/admin use their own account as a test BA.

    SAFE: only `get_or_create`s the Ambassador row (+ reactivates it if it
    was soft-disabled). It NEVER touches the user's password, role, staff
    flags, or verification — unlike seed_review_ambassador, which repurposes
    an account into a pure reviewer BA. So an admin keeps their admin access
    and login; they just additionally gain a BA profile.

    Body / query params:
      - email: REQUIRED — the existing user to give a BA profile.
      - remove: optional ("1"/"true") — REMOVE the user's BA profile instead.
        Hard-deletes the Ambassador row when it has no protected children
        (the common case for a never-used test profile); if FK-protected
        because it carries bookings, it soft-disables (is_active=False).
        Still NEVER touches the user's password, role, or staff flags.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on")

        email = (
            request.GET.get("email") or request.POST.get("email") or ""
        ).strip()
        if not email:
            return JsonResponse({"ok": False, "error": "email-required"}, status=400)

        from django.contrib.auth import get_user_model
        from django.db import transaction
        from ambassadors.models import Ambassador

        User = get_user_model()
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            return JsonResponse(
                {"ok": False, "error": "user-not-found", "email": email}, status=404
            )

        # Removal mode: take away the (stray) BA profile.
        if _bool("remove"):
            amb = Ambassador.objects.filter(user=user).first()
            if amb is None:
                return JsonResponse(
                    {
                        "ok": True,
                        "email": user.email,
                        "removed": False,
                        "note": "no ambassador profile to remove",
                        "role_unchanged": getattr(user.role, "slug", None),
                    }
                )
            amb_uuid = str(amb.uuid)
            try:
                with transaction.atomic():
                    amb.delete()
                action = "deleted"
            except Exception as exc:  # noqa: BLE001 — FK-protected → soft-disable
                logger.warning(
                    "Hard-delete of ambassador %s blocked (%s); deactivating",
                    amb_uuid, exc,
                )
                amb.is_active = False
                amb.save(update_fields=["is_active"])
                action = "deactivated"
            return JsonResponse(
                {
                    "ok": True,
                    "email": user.email,
                    "removed": True,
                    "action": action,
                    "ambassador_uuid": amb_uuid,
                    "role_unchanged": getattr(user.role, "slug", None),
                    "note": "password/role/flags untouched",
                }
            )

        amb, created = Ambassador.objects.get_or_create(
            user=user,
            defaults={"created_by": user, "updated_by": user, "is_active": True},
        )
        reactivated = False
        if not created and not amb.is_active:
            amb.is_active = True
            amb.save(update_fields=["is_active"])
            reactivated = True

        return JsonResponse(
            {
                "ok": True,
                "email": user.email,
                "ambassador_uuid": str(amb.uuid),
                "created": created,
                "reactivated": reactivated,
                "already_existed": (not created and not reactivated),
                "role_unchanged": getattr(user.role, "slug", None),
                "note": "password/role/flags untouched",
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "ensure-ambassador-profile"})


@method_decorator(csrf_exempt, name="dispatch")
class SetEventDateView(View):
    """POST `/internal/cron/set-event-date`.

    Move a single Event to a new calendar date (default: TODAY, server-local),
    shifting its ``start_time`` / ``end_time`` / ``date`` by the same whole-day
    delta so the time-of-day and duration are preserved. The mobile BA shift
    screens (my_active_shifts / my_upcoming_shifts) key off ``event.start_time``
    / ``event.date`` — so this is how you make an accepted booking appear on a
    BA's Today/Upcoming (handy for testing, or to fix a stale gig date).

    Resolve the target event by exactly ONE of:
      - event_uuid: the Event uuid directly, OR
      - job_uuid:   a Job uuid → its linked event, OR
      - ba_email:   a BA's email → their single APPROVED booking's event
                    (refuses + lists them if they have 0 or >1).

    Params:
      - date: YYYY-MM-DD (optional; default = today, server-local).
      - execute: "1"/"true" to write. DRY-RUN by default (reports only).
    """

    def _resolve_event(self, request: HttpRequest):
        """Return (event, meta_dict) or (None, error_dict)."""
        from events.models import Event
        from jobs.models import Job
        from ambassadors.models import Ambassador, AmbassadorEvent

        def _p(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        event_uuid = _p("event_uuid")
        job_uuid = _p("job_uuid")
        ba_email = _p("ba_email")

        if event_uuid:
            ev = Event.objects.filter(uuid=event_uuid).first()
            if ev is None:
                return None, {"error": "event-not-found", "event_uuid": event_uuid}
            return ev, {"resolved_by": "event_uuid"}

        if job_uuid:
            job = Job.objects.filter(uuid=job_uuid).select_related("event").first()
            if job is None:
                return None, {"error": "job-not-found", "job_uuid": job_uuid}
            if not job.event_id:
                return None, {"error": "job-has-no-event", "job_uuid": job_uuid}
            return job.event, {"resolved_by": "job_uuid"}

        if ba_email:
            amb = Ambassador.objects.filter(user__email__iexact=ba_email).first()
            if amb is None:
                return None, {"error": "ba-not-found", "ba_email": ba_email}
            bookings = list(
                AmbassadorEvent.objects.filter(
                    ambassador=amb, is_approved=True
                ).select_related("event")
            )
            events = [b.event for b in bookings if b.event_id]
            if len(events) == 0:
                return None, {"error": "no-approved-bookings", "ba_email": ba_email}
            if len(events) > 1:
                return None, {
                    "error": "multiple-approved-bookings",
                    "ba_email": ba_email,
                    "events": [
                        {"uuid": str(e.uuid), "name": e.name} for e in events
                    ],
                    "hint": "pass event_uuid to pick one",
                }
            return events[0], {"resolved_by": "ba_email"}

        return None, {"error": "no-target", "hint": "pass event_uuid, job_uuid, or ba_email"}

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from datetime import datetime, time as dtime, timedelta
        from django.utils import timezone
        from ambassadors.models import AmbassadorEvent

        def _bool(name: str) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on")

        execute = _bool("execute")

        date_raw = (
            request.GET.get("date") or request.POST.get("date") or ""
        ).strip()
        if date_raw:
            try:
                target = datetime.strptime(date_raw, "%Y-%m-%d").date()
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "bad-date", "date": date_raw,
                     "hint": "use YYYY-MM-DD"},
                    status=400,
                )
        else:
            target = timezone.localdate()

        event, meta = self._resolve_event(request)
        if event is None:
            return JsonResponse({"ok": False, **meta}, status=400)

        # Anchor the shift on the event's current start (fall back to date).
        anchor = event.start_time or event.date
        before = {
            "start_time": event.start_time.isoformat() if event.start_time else None,
            "end_time": event.end_time.isoformat() if event.end_time else None,
            "date": event.date.isoformat() if event.date else None,
        }

        changed_fields: list[str] = []
        if anchor is None:
            # No basis to shift — seat the event at noon on the target day.
            seat = timezone.make_aware(datetime.combine(target, dtime(12, 0)))
            event.start_time = seat
            event.date = seat
            changed_fields = ["start_time", "date"]
            delta_days = 0
        else:
            old_local = timezone.localdate(anchor)
            delta_days = (target - old_local).days
            for f in ("start_time", "end_time", "date"):
                v = getattr(event, f, None)
                if v is not None:
                    setattr(event, f, v + timedelta(days=delta_days))
                    changed_fields.append(f)

        after = {
            "start_time": event.start_time.isoformat() if event.start_time else None,
            "end_time": event.end_time.isoformat() if event.end_time else None,
            "date": event.date.isoformat() if event.date else None,
        }

        # Who's booked on it (so the caller can confirm it's the right event).
        bookings = [
            {
                "ba_email": getattr(getattr(b.ambassador, "user", None), "email", None),
                "is_approved": b.is_approved,
            }
            for b in AmbassadorEvent.objects.filter(event=event).select_related(
                "ambassador__user"
            )
        ]

        if execute and changed_fields:
            event.save(update_fields=changed_fields)

        return JsonResponse(
            {
                "ok": True,
                "executed": execute,
                "resolved_by": meta.get("resolved_by"),
                "event_uuid": str(event.uuid),
                "event_name": event.name,
                "target_date": target.isoformat(),
                "delta_days": delta_days,
                "before": before,
                "after": after,
                "bookings": bookings,
                "note": (
                    "wrote changes" if (execute and changed_fields)
                    else "dry-run — pass execute=true to write"
                ),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "set-event-date"})


@method_decorator(csrf_exempt, name="dispatch")
class BookAmbassadorOnEventView(View):
    """POST `/internal/cron/book-ambassador-on-event`.

    Create (or approve) an ``AmbassadorEvent`` linking a BA to an Event so the
    booking shows on that BA's mobile shift screens (my_active_shifts /
    my_upcoming_shifts read APPROVED AmbassadorEvents). This mirrors the
    accept-flow's `_confirm_booking` helper (jobs/mutations.py): it
    get_or_creates the row with is_approved=True, and flips an existing
    unapproved row to approved.

    Use this when an admin "assigned a BA to a gig" but no booking landed on
    the event (e.g. the assignment only created a job-level row, or the
    approve path that calls `_confirm_booking` never fired), so the gig is
    missing from the BA's app.

    Resolve the event by ONE of: event_uuid OR job_uuid → its linked event.
    Resolve the BA by ba_email.

    Params:
      - ba_email: REQUIRED — the BA to book.
      - event_uuid OR job_uuid: REQUIRED — which event.
      - execute: "1"/"true" to write. DRY-RUN by default.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from events.models import Event
        from jobs.models import Job
        from ambassadors.models import Ambassador, AmbassadorEvent

        def _p(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str) -> bool:
            return _p(name).lower() in ("1", "true", "yes", "on")

        execute = _bool("execute")
        ba_email = _p("ba_email")
        event_uuid = _p("event_uuid")
        job_uuid = _p("job_uuid")

        if not ba_email:
            return JsonResponse(
                {"ok": False, "error": "ba_email-required"}, status=400
            )

        # Resolve the event.
        event = None
        if event_uuid:
            event = Event.objects.filter(uuid=event_uuid).first()
            if event is None:
                return JsonResponse(
                    {"ok": False, "error": "event-not-found",
                     "event_uuid": event_uuid}, status=400
                )
        elif job_uuid:
            job = Job.objects.filter(uuid=job_uuid).select_related("event").first()
            if job is None:
                return JsonResponse(
                    {"ok": False, "error": "job-not-found",
                     "job_uuid": job_uuid}, status=400
                )
            if not job.event_id:
                return JsonResponse(
                    {"ok": False, "error": "job-has-no-event",
                     "job_uuid": job_uuid}, status=400
                )
            event = job.event
        else:
            return JsonResponse(
                {"ok": False, "error": "no-event-target",
                 "hint": "pass event_uuid or job_uuid"}, status=400
            )

        amb = Ambassador.objects.filter(user__email__iexact=ba_email).first()
        if amb is None:
            return JsonResponse(
                {"ok": False, "error": "ba-not-found", "ba_email": ba_email},
                status=400,
            )

        existing = AmbassadorEvent.objects.filter(
            ambassador=amb, event=event
        ).first()
        before = {
            "exists": existing is not None,
            "is_approved": getattr(existing, "is_approved", None),
        }

        action = "noop"
        if not execute:
            action = "would-create" if existing is None else (
                "already-approved" if existing.is_approved else "would-approve"
            )
        else:
            if existing is None:
                AmbassadorEvent.objects.create(
                    ambassador=amb,
                    event=event,
                    tenant_id=event.tenant_id,
                    is_approved=True,
                    created_by=amb.user,
                    updated_by=amb.user,
                )
                action = "created"
            elif not existing.is_approved:
                existing.is_approved = True
                existing.updated_by = amb.user
                existing.save(
                    update_fields=["is_approved", "updated_by", "updated_at"]
                )
                action = "approved"
            else:
                action = "already-approved"

        return JsonResponse(
            {
                "ok": True,
                "executed": execute,
                "action": action,
                "ba_email": ba_email,
                "ambassador_uuid": str(amb.uuid),
                "event_uuid": str(event.uuid),
                "event_name": event.name,
                "event_start_time": (
                    event.start_time.isoformat() if event.start_time else None
                ),
                "before": before,
                "note": (
                    "wrote booking" if execute
                    else "dry-run — pass execute=true to write"
                ),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "book-ambassador-on-event"})


@method_decorator(csrf_exempt, name="dispatch")
class SetTenantEventTypesView(View):
    """POST `/internal/cron/set-tenant-event-types`.

    Standardizes tenant EventTypes to Retail Sampling / On-Premise Sampling /
    Event — via the `set_tenant_event_types` command. "Swap stock, keep
    custom": ensures the three exist + Retail Sampling default, retires only
    the legacy stock types (Sampling / Promotion / Launch / Special Event,
    repointing their events + recap templates onto Retail Sampling first), and
    leaves any client-specific custom types alone. Jeeter is excluded.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger writes NOTHING: it reports
    per-tenant what a real run would create / repoint / delete / keep. Pass
    `execute=true` to apply.

    Body / query params (all optional):
      - execute: "1"/"true"/"yes" — apply. Default OFF → dry-run.
      - tenant_name: scope to ONE tenant. Default (empty) → the whole fleet.
      - exclude: comma-separated tenant names to skip (default "Jeeter").
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        execute = _bool("execute", default=False)
        tenant_name = (
            request.GET.get("tenant_name") or request.POST.get("tenant_name") or None
        )
        exclude = request.GET.get("exclude") or request.POST.get("exclude") or None

        cmd_kwargs: dict[str, Any] = {"commit": execute}
        if tenant_name:
            cmd_kwargs["tenant_name"] = tenant_name
        else:
            cmd_kwargs["all_tenants"] = True
        if exclude:
            cmd_kwargs["exclude"] = exclude

        out = io.StringIO()
        try:
            call_command("set_tenant_event_types", stdout=out, **cmd_kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set_tenant_event_types failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "executed": execute,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse({"executed": execute, "report": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "set-tenant-event-types"})


@method_decorator(csrf_exempt, name="dispatch")
class ReadRecapReceiptsView(View):
    """POST `/internal/cron/read-recap-receipts`.

    Reads receipt photos that have not been read yet (see
    `recaps/receipt_reader.py`): store, ticket, items, fees, tax and total.
    Idempotent: each image is read once. Then checks the staff-only fraud
    flags (`recaps/receipt_flags.py`) on the recaps whose receipts were just
    read plus recaps filed or updated recently — only when
    RECEIPT_FLAGS_ENABLED is on, or `flags=force` on a dry run.

    Params: tenant_id (optional), since_days (default 45), limit (default 40,
    max 200), reread_older (re-read rows from an older reader), date_from /
    date_to (YYYY-MM-DD, event date; replaces since_days — for a backfill),
    dry_run (read nothing, write nothing, report what would happen; default
    false so the hourly schedule keeps working), flags (`on` default, `off`
    to skip the flag check, `force` to check even when RECEIPT_FLAGS_ENABLED
    is off), flag_hours (recaps filed or updated in the last N hours, default
    2; a date range replaces it), flag_limit (default 300). The daily cost
    cap is RECEIPT_READER_DAILY_MAX_READS. file_ids (comma-separated
    CustomRecapFile ids) reads exactly those photos again, even if already
    read, to correct a misread. find_merchant (read-only) lists photos already
    read whose store contains the text, with their file ids, and reads nothing.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.POST.get(name) or request.GET.get(name) or "").strip()

        def _int(name: str, default: int | None) -> int | None:
            raw = _param(name)
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        def _date(name: str):
            from datetime import date as _d

            raw = _param(name)
            try:
                return _d.fromisoformat(raw) if raw else None
            except ValueError:
                return None

        def _bool(name: str) -> bool:
            return _param(name).lower() in ("1", "true", "yes", "on")

        from recaps.receipt_flags import check_recaps, flags_enabled
        from recaps.receipt_reader import read_pending_receipts, reconcile_stored_readings
        from utils.ai_telemetry import ai_failed_the_run

        dry_run = _bool("dry_run")
        tenant_id = _int("tenant_id", None)
        date_from, date_to = _date("date_from"), _date("date_to")
        if (_param("date_from") and date_from is None) or (_param("date_to") and date_to is None):
            return JsonResponse({"ok": False, "error": "bad-date", "detail": "Use YYYY-MM-DD."}, status=400)
        file_ids: list[int] = []
        for part in _param("file_ids").replace(" ", "").split(","):
            if not part:
                continue
            if not part.isdigit():
                return JsonResponse(
                    {"ok": False, "error": "bad-file-ids", "detail": "Comma-separated file ids."},
                    status=400,
                )
            file_ids.append(int(part))
        find_merchant = _param("find_merchant")
        if find_merchant:
            from recaps.receipt_reader import find_read_receipts

            return JsonResponse({
                "ok": True,
                "found": find_read_receipts(
                    merchant=find_merchant[:60], tenant_id=tenant_id,
                    date_from=date_from, date_to=date_to,
                    limit=max(1, min(_int("limit", 40) or 40, 200)),
                ),
            })
        with cron_advisory_lock("read-recap-receipts") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                report = read_pending_receipts(
                    tenant_id=tenant_id,
                    since_days=max(1, min(_int("since_days", 45) or 45, 365)),
                    limit=max(1, min(_int("limit", 40) or 40, 200)),
                    reread_older=_bool("reread_older"),
                    dry_run=dry_run,
                    date_from=date_from,
                    date_to=date_to,
                    file_ids=file_ids or None,
                )
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Read recap receipts cron failed")
                return JsonResponse(
                    {"ok": False, "error": "read-failed", "detail": str(exc)}, status=500
                )

            reconcile_raw = _param("reconcile").lower()
            run_reconcile = not file_ids and reconcile_raw not in ("0", "false", "no", "off")
            reconciled: dict = {"skipped": True}
            if run_reconcile:
                try:
                    reconciled = reconcile_stored_readings(
                        tenant_id=tenant_id,
                        date_from=date_from,
                        date_to=date_to,
                        dry_run=dry_run,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Receipt stored-reading reconciliation failed")
                    reconciled = {"error": str(exc)[:200]}

            touched_recap_ids = list(
                dict.fromkeys([*(report.get("recap_ids") or []), *(reconciled.get("recap_ids") or [])])
            )

            flags_mode = (_param("flags") or "on").lower()
            flag_report: dict = {"skipped": True}
            run_flags = flags_mode != "off" and (flags_enabled() or (flags_mode == "force" and dry_run))
            if run_flags:
                try:
                    flag_report = check_recaps(
                        tenant_id=tenant_id,
                        recap_ids=touched_recap_ids,
                        since_hours=max(1, min(_int("flag_hours", 2) or 2, 24 * 60)),
                        date_from=date_from,
                        date_to=date_to,
                        limit=max(1, min(_int("flag_limit", 300) or 300, 2000)),
                        dry_run=dry_run,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Receipt flag check failed")
                    flag_report = {"error": str(exc)[:200]}
            elif flags_mode != "off":
                flag_report = {"skipped": True, "reason": "RECEIPT_FLAGS_ENABLED is off"}
            report = {**report, "recap_ids": len(report.get("recap_ids") or [])}
            reconciled_summary = {
                **reconciled,
                "recap_ids": len(reconciled.get("recap_ids") or []),
            }
            answer = {"report": report, "reconciled": reconciled_summary, "flags": flag_report}
            if ai_failed_the_run(str(report.get("stopped") or "")):
                return JsonResponse({"ok": False, "error": "ai-failed", **answer}, status=500)
            if "error" in reconciled or "error" in flag_report or flag_report.get("errors"):
                return JsonResponse({"ok": False, "error": "step-failed", **answer}, status=500)
            return JsonResponse({"ok": True, **answer})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        return await run_offthread(self._run, request)


@method_decorator(csrf_exempt, name="dispatch")
class ReadShelfPhotosView(View):
    """POST `/internal/cron/read-shelf-photos`.

    Reads on-shelf photos from retail recaps that have no answer yet (see
    `recaps/shelf_check.py`): product on shelf, facings, price tag, gap.
    Idempotent: a photo with an answer is never read again. Each run stops
    at `limit` photos or `max_seconds`, whichever comes first, and early
    when the model is failing.

    Params: tenant_id (optional), since_days (default 45), limit (default
    40, max 200), max_seconds (default 240, max 480).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _int(name: str, default: int | None) -> int | None:
            raw = (request.POST.get(name) or request.GET.get(name) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        from recaps.shelf_check import (
            DEFAULT_RUN_LIMIT,
            DEFAULT_RUN_SECONDS,
            read_pending_shelf_photos,
        )
        from utils.ai_telemetry import ai_failed_the_run

        with cron_advisory_lock("read-shelf-photos") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                report = read_pending_shelf_photos(
                    tenant_id=_int("tenant_id", None),
                    since_days=max(1, min(_int("since_days", 45) or 45, 365)),
                    limit=_int("limit", DEFAULT_RUN_LIMIT) or DEFAULT_RUN_LIMIT,
                    max_seconds=_int("max_seconds", DEFAULT_RUN_SECONDS) or DEFAULT_RUN_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Read shelf photos cron failed")
                return JsonResponse(
                    {"ok": False, "error": "read-failed", "detail": str(exc)}, status=500
                )
            if ai_failed_the_run(report["stopped"]):
                return JsonResponse(
                    {"ok": False, "error": "ai-failed", "report": report}, status=500
                )
            return JsonResponse({"ok": True, "report": report})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        return await run_offthread(self._run, request)


@method_decorator(csrf_exempt, name="dispatch")
class BuildRecapDecksView(View):
    """POST `/internal/cron/build-recap-decks`.

    Finishes client recap decks left ``building`` (big programs: the
    summary, takeaways and next steps are written outside the staff
    member's request; see `recap_decks/builder.py`). Each deck is claimed
    with one conditional UPDATE, so this never races the Cloud Task that
    may also be finishing it. Sends nothing; shares nothing (a finished
    deck is a staff draft).

    Params: max_decks (default 5, cap 20), max_seconds (default 240, cap 800).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _int(name: str, default: int) -> int:
            raw = (request.POST.get(name) or request.GET.get(name) or "").strip()
            try:
                return int(raw) if raw else default
            except ValueError:
                return default

        from recap_decks.builder import finish_pending_builds

        with cron_advisory_lock("build-recap-decks") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                report = finish_pending_builds(
                    max_decks=max(1, min(_int("max_decks", 5), 20)),
                    max_seconds=max(10, min(_int("max_seconds", 240), 800)),
                )
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Build recap decks cron failed")
                return JsonResponse(
                    {"ok": False, "error": "build-failed", "detail": str(exc)}, status=500
                )
            if report["failed"]:
                return JsonResponse(
                    {"ok": False, "error": "build-failed", "report": report}, status=500
                )
            return JsonResponse({"ok": True, "report": report})

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "build-recap-decks"})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        return await run_offthread(self._run, request)


@method_decorator(csrf_exempt, name="dispatch")
class ScoreRecapPhotosView(View):
    """POST `/internal/cron/score-recap-photos`.

    Scores the photos on approved recaps that have not been looked at yet
    (see `recaps/photo_picks.py`) and marks each recap's best three or four
    for client reports. Idempotent: a photo is scored once. Sends nothing
    and changes no recap.

    Bounded per run by `max_photos` vision calls and `max_seconds`; what is
    left waits for the next run.

    Params: tenant_id (optional), since_days (default 45), limit (recaps,
    default 40), max_photos (default 60, cap 200), max_seconds (default 200).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _int(name: str, default: int | None) -> int | None:
            raw = (request.POST.get(name) or request.GET.get(name) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        from recaps.photo_picks import (
            DEFAULT_RUN_PHOTOS,
            DEFAULT_RUN_RECAPS,
            DEFAULT_RUN_SECONDS,
            DEFAULT_SINCE_DAYS,
            MAX_RUN_PHOTOS,
            score_pending_photos,
        )
        from utils.ai_telemetry import ai_failed_the_run

        with cron_advisory_lock("score-recap-photos") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                report = score_pending_photos(
                    tenant_id=_int("tenant_id", None),
                    since_days=max(1, min(_int("since_days", DEFAULT_SINCE_DAYS) or DEFAULT_SINCE_DAYS, 730)),
                    limit=max(1, min(_int("limit", DEFAULT_RUN_RECAPS) or DEFAULT_RUN_RECAPS, 200)),
                    max_photos=max(
                        1, min(_int("max_photos", DEFAULT_RUN_PHOTOS) or DEFAULT_RUN_PHOTOS, MAX_RUN_PHOTOS)
                    ),
                    max_seconds=max(
                        10, min(_int("max_seconds", DEFAULT_RUN_SECONDS) or DEFAULT_RUN_SECONDS, 800)
                    ),
                )
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Score recap photos cron failed")
                return JsonResponse(
                    {"ok": False, "error": "score-failed", "detail": str(exc)}, status=500
                )
            if ai_failed_the_run(report["stopped"]):
                return JsonResponse(
                    {"ok": False, "error": "ai-failed", "report": report}, status=500
                )
            return JsonResponse({"ok": True, "report": report})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        return await run_offthread(self._run, request)


@method_decorator(csrf_exempt, name="dispatch")
class RegenerateRecapPdfsView(View):
    """POST `/internal/cron/regenerate-recap-pdfs`.

    Re-renders the stored Spark PDF on approved recaps with the current
    layout (see `recaps/management/commands/regenerate_recap_pdfs.py`). Only
    recaps that already have a Spark PDF are touched; no email is sent.
    DRY-RUN unless `apply` is truthy. Paged: pass the returned
    `report.next_after_id` back as `after_id` until it is null.

    Params: start, end (YYYY-MM-DD, required), tenant_id, limit, after_id, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.POST.get(name) or request.GET.get(name) or "").strip()

        start, end = _param("start"), _param("end")
        if not start or not end:
            return JsonResponse(
                {"ok": False, "error": "start-and-end-required (YYYY-MM-DD)"}, status=400
            )
        kwargs: dict = {"start": start, "end": end}
        for name in ("tenant_id", "limit", "after_id"):
            raw = _param(name)
            if raw:
                try:
                    kwargs[name] = int(raw)
                except ValueError:
                    return JsonResponse(
                        {"ok": False, "error": f"{name}-must-be-int"}, status=400
                    )
        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        out = io.StringIO()
        with cron_advisory_lock("regenerate-recap-pdfs") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("regenerate_recap_pdfs", stdout=out, **kwargs)
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("Regenerate recap PDFs cron failed")
                return JsonResponse(
                    {
                        "ok": False,
                        "error": "command-failed",
                        "detail": str(exc),
                        "log": out.getvalue(),
                    },
                    status=500,
                )
        log = out.getvalue()
        report = None
        for line in log.splitlines():
            if line.startswith("JSON_RESULT: "):
                try:
                    report = json.loads(line[len("JSON_RESULT: "):])
                except ValueError:
                    report = None
        return JsonResponse({"ok": True, "report": report, "log": log})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        return await run_offthread(self._run, request)


@method_decorator(csrf_exempt, name="dispatch")
class CampaignToDateView(View):
    """GET/POST `/internal/cron/campaign-to-date`.

    READ-ONLY: builds the existing per-Request Client Campaign Report
    (`recaps.report_service.build_campaign_report`) for EVERY live request
    of ONE tenant and returns the reports as a JSON array — the raw
    material for a whole-campaign "to date" deliverable when a tenant's
    campaign spans many tracker Requests (one per event) rather than one
    multi-event Request. Each entry also carries its `shareToken` so any
    single request's public report link
    (`/api/public/report/<token>[/pdf]`) can be handed out as-is.

    Query params:
      - tenant: id / request-url-name / name (required)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        ident = request.GET.get("tenant") or request.POST.get("tenant")
        if not ident:
            return JsonResponse(
                {"ok": False, "error": "tenant-required (id / name / url-name)"},
                status=400,
            )

        from django.utils import timezone as _tz

        from recaps import report_service
        from recaps.management.commands.audit_tenant_consumers import (
            _resolve_tenant,
        )
        from recaps.report_tokens import make_report_token

        try:
            tenant = _resolve_tenant(str(ident))
        except Exception as exc:  # noqa: BLE001 — CommandError et al.
            return JsonResponse(
                {"ok": False, "error": "tenant-not-found", "detail": str(exc)},
                status=404,
            )

        generated_at = _tz.now().isoformat()
        qs = (
            report_service.report_request_queryset()
            .filter(tenant_id=tenant.id)
            .order_by("start_time", "id")
        )

        reports = []
        errors = []
        for req in qs:
            try:
                data = report_service.build_campaign_report(
                    req, generated_at=generated_at
                )
            except Exception as exc:  # noqa: BLE001 — skip, keep going
                logger.exception(
                    "campaign-to-date: report build failed for request %s",
                    req.id,
                )
                errors.append({"requestId": str(req.id), "error": str(exc)})
                continue
            payload = report_service.report_to_dict(data)
            payload["shareToken"] = make_report_token(req.id)
            reports.append(payload)

        return JsonResponse(
            {
                "ok": True,
                "tenant": {"id": tenant.id, "name": tenant.name},
                "generatedAt": generated_at,
                "count": len(reports),
                "reports": reports,
                "errors": errors,
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetCustomRecapFieldView(View):
    """GET/POST `/internal/cron/set-custom-recap-field`.

    Targeted, reversible correction of ONE custom-recap field value (e.g.
    fixing a "Consumers Sampled" typed as 1960 -> 30). Fires the
    `set_custom_recap_field` command; the response `log` shows the before/after
    (and, on a dry-run, exactly what WOULD change). DRY-RUN unless apply=true.

    Query params:
      - recap: CustomRecap id or uuid (required)
      - field_contains: case-insensitive substring of the field NAME (required)
      - value: new value (required)
      - expect_current: only write if the current value equals this (optional
        safety guard — makes re-runs idempotent)
      - apply: "1"/"true"/"yes" — actually write (omit for dry-run)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        recap = _param("recap")
        field_contains = _param("field_contains")
        value = _param("value")
        if not recap or not field_contains or value is None:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "recap, field_contains and value are required",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "recap": str(recap),
            "field_contains": str(field_contains),
            "value": str(value),
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        expect = _param("expect_current")
        if expect is not None:
            kwargs["expect_current"] = str(expect)

        out = io.StringIO()
        try:
            call_command("set_custom_recap_field", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set_custom_recap_field cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


from digest.cron_brand_setup_views import (  # noqa: E402, F401
    AddTorchCompetitorFeedbackView,
    AddTorchDryDemoFieldsView,
    DeleteTenantView,
    ExcludeThirdPartyFromAggregatesView,
    MigrateTorchProductSpendView,
    OnboardBrewDrProductsView,
    OnboardDaouProductsView,
    OnboardDrekkerProductsView,
    OnboardLongDrinkProductsView,
    OnboardMabProductsView,
    OnboardTorchProductsView,
    ReclassifyOnpremiseToRetailView,
    RenameTorchOnshelfBucketView,
    ResendRecentSendsView,
    SeedBrewDrRecapTemplateView,
    SeedDaouRecapTemplateView,
    SeedDrekkerRecapTemplateView,
    SeedLdProductSeedingRecapTemplateView,
    SeedMabRecapTemplateView,
    SeedNeutonicRecapTemplateView,
    SeedWorkspacePreviewView,
    SetupBrewDrCheckinView,
    SetupDaouCheckinView,
    SetupDrekkerCheckinView,
    SetupFeelFreeEventActivationView,
    SetupLdRetailCheckinView,
    SetupMabCheckinView,
    SetupMabLongDrinkCheckinView,
    SetupNeutonicCheckinView,
    SetupTorchEventActivationView,
    SetupTorchExecutionTypesView,
    SetupTorchG7GuerillaSamplingView,
    TagTorchDryDemosView,
    _run_dry_run_command,
)

@method_decorator(csrf_exempt, name="dispatch")
class ImportDemoRecapsView(View):
    """GET/POST `/internal/cron/import-demo-recaps`.

    Bulk-creates custom recaps (+ standalone approved events) for a tenant from
    a committed JSON data file (e.g. Girl Beer's internal H-E-B make-good demos).
    Fires `import_demo_recaps`. DRY-RUN unless apply=true; the parsed per-run
    `summary` (resolved tenant/template, column→field mapping, per-row outcome)
    is returned alongside the full `report` stdout so a GH Actions run log shows
    exactly what would / did get written.

    Params (query or POST):
      - dataset: dataset key → recaps/management/commands/data/<key>.json
                 (default the Girl Beer H-E-B make-good set)
      - apply: "1"/"true"/"yes" — actually write (omit for dry-run)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "dataset": _param("dataset") or "girlbeer_heb_makegood_2026_07_04",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }

        out = io.StringIO()
        try:
            call_command("import_demo_recaps", stdout=out, **kwargs)
            raw = out.getvalue()
            summary = None
            for line in raw.splitlines():
                if line.startswith("JSON_RESULT: "):
                    summary = json.loads(line[len("JSON_RESULT: ") :])
                    break
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("import_demo_recaps cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "applied": kwargs["apply"],
                "summary": summary,
                "report": out.getvalue(),
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class NormalizeRecapLocationsView(View):
    """POST `/internal/cron/normalize-recap-locations`.

    Proposes (and with `apply=true` writes) each recap's retailer, store
    number, city and state from what the recap and its event already carry,
    then the AI model for what is still blank (location text only). See
    `recaps.recap_location` / the `normalize_recap_locations` command.

    SAFE — DRY-RUN by default; only `apply=true` (alias execute=true) writes.
    Fills blanks only, plus a retailer that is the same chain spelled another
    way; a retailer set on the recap by hand is never replaced. Idempotent.

    Params (query or POST): tenant (id or slug, REQUIRED), since / until
    (YYYY-MM-DD, event date, inclusive), after_id (only recaps with a larger
    id), limit, use_ai (default true), max_ai_calls (per call), time_budget
    (seconds, default 200, max 240), show (per-recap rows returned, default
    300), max_web_lookups (paid web searches for store numbers in this call,
    one per store; default 20, max 100, 0 = none).

    Store numbers: `store_numbers` in the answer counts, per chain, the recaps
    with a number, what each step fills, and the stores left to look up on the
    chain's website. A dry run makes no web lookup and only counts them. With
    `apply=true`, call again until `store_numbers.web.stores_left` stops
    falling: a store is looked up once and the outcome is remembered.

    BOUNDED: no new batch starts after `time_budget` seconds, so a call
    returns before Cloud Run's 300 s limit however big the tenant is; what
    was written before that is kept. `partial: true` means recaps are left:
    call again with `after_id=<next_after_id>` until `partial` is false.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str):
            return (request.GET.get(name) or request.POST.get(name) or "").strip() or None

        def _bool(name: str, default: bool = False) -> bool:
            raw = (_str(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        def _int(name: str):
            raw = _str(name)
            try:
                return int(raw) if raw else None
            except ValueError:
                return None

        from datetime import date as _date

        from recaps.recap_location import (
            CRON_TIME_BUDGET_S,
            DEFAULT_MAX_AI_CALLS,
            DEFAULT_MAX_WEB_LOOKUPS,
            MAX_WEB_LOOKUPS,
            resolve_tenant,
            run,
        )

        apply = _bool("apply") or _bool("execute")
        try:
            tenant = resolve_tenant(_str("tenant") or _str("tenant_slug") or _str("tenant_id"))
        except ValueError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        dates = {}
        for name in ("since", "until"):
            dates[name] = None
            if _str(name):
                try:
                    dates[name] = _date.fromisoformat(_str(name))
                except ValueError:
                    return JsonResponse(
                        {"ok": False, "error": f"bad {name} (expected YYYY-MM-DD)"}, status=400
                    )
        if _str("after_id") and _int("after_id") is None:
            return JsonResponse({"ok": False, "error": "bad after_id (expected an integer)"}, status=400)
        budget = CRON_TIME_BUDGET_S
        if _str("time_budget"):
            try:
                budget = float(_str("time_budget"))
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "bad time_budget (expected seconds)"}, status=400
                )
        budget = min(max(budget, 1.0), 240.0)
        lookups = DEFAULT_MAX_WEB_LOOKUPS
        if _str("max_web_lookups"):
            lookups = _int("max_web_lookups")
            if lookups is None or lookups < 0:
                return JsonResponse(
                    {"ok": False, "error": "bad max_web_lookups (expected 0 or more)"}, status=400
                )
        try:
            report = run(
                tenant,
                since=dates["since"],
                until=dates["until"],
                after_id=_int("after_id"),
                time_budget_s=budget,
                limit=_int("limit"),
                apply=apply,
                use_ai=_bool("use_ai", default=True),
                max_ai_calls=_int("max_ai_calls") or DEFAULT_MAX_AI_CALLS,
                max_web_lookups=min(lookups, MAX_WEB_LOOKUPS),
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("normalize-recap-locations cron failed")
            return JsonResponse(
                {"ok": False, "error": "run-failed", **_concise_exc(exc)}, status=500
            )
        show = _int("show")
        show = 300 if show is None else max(show, 0)
        total_rows = len(report["rows"])
        report["rows"] = report["rows"][:show]
        report["rows_total"] = total_rows
        return JsonResponse(report)

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OffboardClientUsersView(View):
    """POST `/internal/cron/offboard-client-users`.

    Fires `offboard_client_users` — deactivates people who left a client
    brand, drops them from recap mail, and hands their upcoming requests and
    events to `reassign_to`. DRY-RUN by default; only `apply=true` writes.

    Params (query or POST): tenant_slug, emails (comma-separated) required;
    reassign_to, apply/execute optional.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on")

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        apply = _bool("apply") or _bool("execute")
        kwargs: dict[str, Any] = {
            "apply": apply,
            "tenant_slug": _str("tenant_slug"),
            "emails": _str("emails"),
            "reassign_to": _str("reassign_to"),
        }

        out = io.StringIO()
        try:
            call_command("offboard_client_users", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("offboard-client-users cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "applied": apply, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class StripTorchSuppressRecipientsView(View):
    """POST `/internal/cron/strip-torch-suppress-recipients`.

    Fires `strip_torch_suppress_recipients` — removes TORCH_SUPPRESS_EMAILS
    (baesha@…) from Torch tenant `recap_recipient_emails` and
    `request_approved_cc_emails` only. Does not deactivate the user or touch
    other brands. DRY-RUN by default; only `apply=true` writes.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on")

        apply = _bool("apply") or _bool("execute")
        out = io.StringIO()
        try:
            call_command("strip_torch_suppress_recipients", stdout=out, apply=apply)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("strip-torch-suppress-recipients cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "applied": apply, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ImportStoreRosterView(View):
    """POST `/internal/cron/import-store-roster`.

    Fires `import_store_roster` — preloads a committed store roster CSV as
    Retailer accounts on each brand it lists. DRY-RUN by default; only
    `apply=true` writes.

    Params (query or POST): owner_email required; file, tenant, apply optional.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        apply = _str("apply").lower() in ("1", "true", "yes", "on")
        kwargs: dict[str, Any] = {
            "apply": apply,
            "owner_email": _str("owner_email"),
            "tenant": _str("tenant"),
        }
        if _str("file"):
            kwargs["file"] = _str("file")

        out = io.StringIO()
        try:
            call_command("import_store_roster", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("import-store-roster cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "applied": apply, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class LinkWalkinRecapsToRequestsView(View):
    """GET/POST `/internal/cron/link-walkin-recaps-to-requests`.

    Attaches filed request-less walk-up Events onto Tracker Requests that
    still show DUE (same day + fuzzy place / unique store name). Default
    tenant is Famus Energy. Dry-run unless apply=1.

    Params: tenant_slug (default famus-energy), days_back, apply, diagnose.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        val = request.GET.get("tenant_slug") or request.POST.get("tenant_slug")
        if val:
            kwargs["tenant_slug"] = str(val)
        raw_n = request.GET.get("days_back") or request.POST.get("days_back")
        if raw_n:
            try:
                kwargs["days_back"] = int(raw_n)
            except (TypeError, ValueError):
                pass
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True
        raw_d = (
            request.GET.get("diagnose") or request.POST.get("diagnose") or ""
        ).lower()
        diagnose_it = raw_d in ("1", "true", "yes", "on")
        if diagnose_it:
            kwargs["diagnose"] = True

        out = io.StringIO()
        with cron_advisory_lock("link-walkin-recaps-to-requests") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("link_walkin_recaps_to_requests", stdout=out, **kwargs)
            except Exception as exc:  # noqa: BLE001 — surface to caller
                logger.exception("link-walkin-recaps-to-requests cron failed")
                return JsonResponse(
                    {
                        "ok": False,
                        "error": "command-failed",
                        "detail": str(exc),
                        "log": out.getvalue(),
                    },
                    status=500,
                )
        log = out.getvalue()
        report = None
        for line in log.splitlines():
            if line.startswith("JSON_RESULT:"):
                try:
                    report = json.loads(line[len("JSON_RESULT:") :])
                except Exception:  # noqa: BLE001
                    report = None
        return JsonResponse(
            {"ok": True, "apply": apply_it, "report": report, "log": log}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTotalWirelessCheckinView(View):
    """GET/POST `/internal/cron/setup-total-wireless-checkin`.

    Sets Total Wireless up for field capture in one shot: seeds the
    "Total Wireless - BA Event Recap" template and mints the tenant's STANDING
    check-in code. They ship together because neither is useful alone — the
    link has nothing to file without the template, and the template has no
    BA-facing entry point without the link.

    The standing code is the point of the whole feature: one durable URL pinned
    on the client page, so BAs never type an event code. They open it, give name
    + cell, pick store + date, clock in/out and file the recap. Several BAs at
    one store on one day land on the SAME event.

    Idempotent: get_or_create for the template, and an existing checkin_code is
    left alone (rotating it would break every copy already shared).

    Params: tenant (default "total-wireless"), template_name, event_type,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_total_wireless_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-total-wireless-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupFeelFreeCheckinView(View):
    """GET/POST `/internal/cron/setup-feel-free-checkin`.

    The Feel Free twin of setup-total-wireless-checkin: seeds the
    "Feel Free - Sampling Recap" template off the client's own PDF and mints
    the tenant's STANDING check-in code.

    Unlike Total Wireless, Feel Free is an ESTABLISHED tenant, so the dry run
    also dumps every template already on it. Run it dry and READ that list
    before applying — a second near-identical template splits the brand's
    recaps across two forms and halves every dashboard number.

    Idempotent: get_or_create for the template, and an existing checkin_code is
    left alone (rotating it breaks every copy already shared).

    Params: tenant (default "feel free"), template_name, event_type,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in (
            "tenant", "template_name", "event_type", "location_mode",
            "add_photo_field", "photo_section", "prefix",
        ):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True
        co = (request.GET.get("code_only") or request.POST.get("code_only") or "").lower()
        if co in ("1", "true", "yes", "on"):
            kwargs["code_only"] = True
        asd = (
            request.GET.get("add_sampling_details")
            or request.POST.get("add_sampling_details")
            or ""
        ).lower()
        if asd in ("1", "true", "yes", "on"):
            kwargs["add_sampling_details"] = True
        pet = (
            request.GET.get("pin_event_type")
            or request.POST.get("pin_event_type")
            or ""
        ).lower()
        if pet in ("1", "true", "yes", "on"):
            kwargs["pin_event_type"] = True
        ssu = (
            request.GET.get("seed_storage_units")
            or request.POST.get("seed_storage_units")
            or ""
        ).lower()
        if ssu in ("1", "true", "yes", "on"):
            kwargs["seed_storage_units"] = True

        out = io.StringIO()
        try:
            call_command("setup_feel_free_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-feel-free-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupKrispyKrunchyCheckinView(View):
    """GET/POST `/internal/cron/setup-krispy-krunchy-checkin`.

    The KKC twin of setup-feel-free-checkin: creates the tenant if missing
    (createTenant-style seeds), seeds the Field Sampling Recap template off
    the client's PDF (minus City / Sampling Location #1 / sample time),     mints
    the standing ``KKC-`` check-in code, pins Event (and retires Retail
    Sampling / On-Premise Sampling so there is no program picker), and labels
    the photo buckets.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared).

    Params: tenant (default "krispy"), template_name, event_type, prefix,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_krispy_krunchy_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-krispy-krunchy-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupG7EntertainmentCheckinView(View):
    """GET/POST `/internal/cron/setup-g7-entertainment-checkin`.

    The G7 twin of setup-krispy-krunchy-checkin: creates the tenant if
    missing (createTenant-style seeds), seeds the BA Event Recap template
    off the client's PDF (minus Date / Event Location), mints the standing
    ``G7-`` check-in code, pins Event (and retires Retail Sampling /
    On-Premise Sampling so there is no program picker), and labels the
    photo buckets. Recaps stay human-reviewed.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared).

    Params: tenant (default "g7"), template_name, event_type, prefix,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_g7_entertainment_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-g7-entertainment-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupLuckinCheckinView(View):
    """GET/POST `/internal/cron/setup-luckin-checkin`.

    Creates the Luckin Coffee tenant if missing, seeds the Sampling Recap
    template off the client's Connecteam PDF fields, mints the standing
    ``LC-`` check-in code, pins Event, and labels the photo bucket.

    Params: tenant (default "luckin"), template_name, event_type, prefix,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_luckin_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-luckin-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupBrandRevolutionCheckinView(View):
    """GET/POST `/internal/cron/setup-brand-revolution-checkin`.

    Creates the Brand Revolution tenant if missing (createTenant-style seeds),
    seeds the Event Activation recap (interact + survey counts), labels the
    Recap pictures photo bucket, mints the standing ``BR-`` check-in code, and
    pins Event Activation as the only selectable program.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared). Recaps stay
    human-reviewed (walk-up leaves approved=False).

    Params: tenant (default "brand-revolution"), template_name, event_type,
    prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_brand_revolution_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-brand-revolution-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupAnthropicCheckinView(View):
    """GET/POST `/internal/cron/setup-anthropic-checkin`.

    Creates the Anthropic tenant if missing (createTenant-style seeds), seeds
    the BA Event Recap template off the client's PDF (minus Date / Event
    Location and Expense Receipts), mints the standing ``AN-`` check-in code,
    pins Event, and labels the Consumer Sampling Pictures bucket.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared).

    Params: tenant (default "anthropic"), template_name, event_type, prefix,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_anthropic_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-anthropic-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupGrubhubCheckinView(View):
    """GET/POST `/internal/cron/setup-grubhub-checkin`.

    Creates the Grub Hub tenant if missing (createTenant-style seeds), seeds
    the BA Event Recap template off the client's PDF (minus Date / Event
    Location) plus campus account-linking counts, mints the standing ``GH-``
    check-in code, pins Event, and labels the photo buckets.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared).

    Params: tenant (default "grub"), template_name, event_type, prefix,
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_grubhub_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-grubhub-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupSipliCheckinView(View):
    """GET/POST `/internal/cron/setup-sipli-checkin`.

    The Sipli twin of setup-g7-entertainment-checkin: creates the tenant if
    missing (createTenant-style seeds), seeds Event Sampling Recap (PDF minus
    Date / Sampling Location) plus a Retail Sampling twin (Store Number +
    inventory), mints the standing ``SIP-`` check-in code, and makes Retail
    Sampling vs Event Activation selectable on that one link (Liquid Death
    picker). Recaps stay human-reviewed. Location mode is Event-style
    address/GPS.

    Idempotent: get_or_create for the templates, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared).

    Params: tenant (default "sipli"), prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_sipli_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-sipli-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupBreakawayCheckinView(View):
    """GET/POST `/internal/cron/setup-breakaway-checkin`.

    The Breakaway twin of setup-sipli-checkin: creates the tenant if missing
    (createTenant-style seeds), seeds the Jimmy Johns recap (PDF minus Date;
    Festival Location stays as open city/state text) plus the Hiyo recap and
    a White Claw Surge recap (Hiyo-mirrored fields), mints the standing
    ``BRK-`` check-in code (never remints an existing code), and makes
    Jimmy Johns / Hiyo / White Claw Surge selectable on that one link (same
    picker as Sipli/Liquid Death). Recaps stay human-reviewed. Location mode
    is Event-style address/GPS. Existing Breakaway event types are left alone
    — nothing is retired.

    Idempotent: get_or_create for the templates, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared).

    Params: tenant (default "breakaway"), prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_breakaway_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-breakaway-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupDrinkLyftCheckinView(View):
    """GET/POST `/internal/cron/setup-drink-lyft-checkin`.

    Creates the LYT tenant if missing (slug ``drink-lyft``), seeds the six
    storefront 12-pack SKUs (images copied onto Product.image), seeds
    "LYT-Event Activation" mirroring Liquid Death Event Activation, mints
    the standing ``LYT-`` check-in code, and pins Event Activation with the
    LD event photo buckets. Address location mode.

    Idempotent: an existing checkin_code is left alone. Recaps stay
    human-reviewed. ``apply`` defaults to a dry run.

    Params: tenant (default "drink-lyft"), template_name, event_type,
    prefix, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_drink_lyft_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-drink-lyft-checkin cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupKalshiCheckinView(View):
    """GET/POST `/internal/cron/setup-kalshi-checkin`.

    Creates the Kalshi tenant if missing (createTenant-style seeds), seeds
    the 0-field photo-only template ("Shift Photos") so the public check-in
    link is strictly unbranded clock in/out + photo upload, keeps the standing
    ``KA-`` check-in code untouched, and pins Event Activation.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared). Recaps stay
    human-reviewed (walk-up leaves approved=False).

    Params: tenant (default "kalshi"), template_name, event_type,
    prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_kalshi_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-kalshi-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupPivotEnergyCheckinView(View):
    """GET/POST `/internal/cron/setup-pivot-energy-checkin`.

    Creates the Pivot Energy Drink tenant if missing (createTenant-style seeds),
    keeps the Event Activation recap, and adds Retail Sampling
    ("Pivot Energy Drink · Retail Sampling Recap") plus the Pivot catalog SKUs.
    The standing check-in code is left alone (``PE-Y7VPYC`` is never reminted).
    Walk-up offers Event Activation and Retail Sampling. Event Activation stays
    the pinned default. Photo buckets stay per program (library + camera).

    Idempotent: get_or_create for templates and SKUs, and an existing
    checkin_code is left alone. Recaps stay human-reviewed.

    Params: tenant (exact slug "pivot-energy-drink"), template_name, event_type,
    prefix, apply (default DRY RUN). A substring like "pivot" is rejected.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_pivot_energy_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-pivot-energy-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupBrandGroupView(View):
    """GET/POST `/internal/cron/setup-brand-group`.

    FAMUS Energy, Alcohol Armor and Wook Water: tenants (exact slug, then
    exact request_url_name; created when missing), Retail Sampling + Event
    Activation programs, catalogs + SKU images, co-activation recap
    templates, photo buckets, theme/logo, the "sales" trend series, one
    standing check-in code each (minted once, never rotated) and the shared
    BrandGroup. Recaps stay admin-approved.

    Params: tenant (one exact brand slug; blank runs the FAMUS group only —
    ``martinellis`` is the event-only tenant and is not in that group),
    skip_images, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _flag(key: str) -> bool:
            raw = (request.GET.get(key) or request.POST.get(key) or "").lower()
            return raw in ("1", "true", "yes", "on")

        kwargs: dict = {}
        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            kwargs["tenant"] = str(tenant)
        if _flag("skip_images"):
            kwargs["skip_images"] = True
        apply_it = _flag("apply")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_brand_group", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-brand-group cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedBrandGroupDemoView(View):
    """POST `/internal/cron/seed-brand-group-demo`.

    Runs `seed_brand_group_demo`: the FAMUS / Alcohol Armor / Wook Water demo
    activations (DEMO-labeled requests, events, approved recaps incl. split
    co-activations). Sends nothing. `mode=purge` removes every demo row.

    Params: mode (seed|purge, default seed), apply (default DRY RUN).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip().lower()

        mode = _param("mode") or "seed"
        if mode not in ("seed", "purge"):
            return JsonResponse({"ok": False, "error": "mode must be seed or purge"}, status=400)
        apply_it = _param("apply") in ("1", "true", "yes", "on")

        out = io.StringIO()
        try:
            call_command(
                "seed_brand_group_demo",
                stdout=out,
                apply=apply_it,
                purge=mode == "purge",
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed-brand-group-demo cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "mode": mode, "apply": apply_it, "log": out.getvalue()})


@method_decorator(csrf_exempt, name="dispatch")
class SetupRealAmericanBeerWorkspaceView(View):
    """GET/POST `/internal/cron/setup-real-american-beer-workspace`.

    Runs `setup_real_american_beer_workspace`: Torch-style workspace metrics,
    Brand Kit defaults, 4 walk-up execution types (never reminting RAB-MTC9BD),
    and optional reversible client-review preview seed / purge.

    Params: mode (setup_and_demo|setup_only|purge_demo, default setup_and_demo),
    tenant (default real-american-beer), apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        mode = (_param("mode") or "setup_and_demo").lower()
        if mode not in ("setup_and_demo", "setup_only", "purge_demo"):
            return JsonResponse(
                {
                    "ok": False,
                    "error": "mode must be setup_and_demo, setup_only, or purge_demo",
                },
                status=400,
            )
        tenant_slug = _param("tenant") or "real-american-beer"
        apply_it = _param("apply").lower() in ("1", "true", "yes", "on")

        out = io.StringIO()
        try:
            call_command(
                "setup_real_american_beer_workspace",
                tenant=tenant_slug,
                apply=apply_it,
                skip_demo=mode == "setup_only",
                purge_demo=mode == "purge_demo",
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-real-american-beer-workspace cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "mode": mode,
                "tenant": tenant_slug,
                "apply": apply_it,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupDudeWipesCheckinView(View):
    """GET/POST `/internal/cron/setup-dude-wipes-checkin`.

    Creates the Dude Wipes tenant if missing (createTenant-style seeds),
    seeds the Event recap template ("Dude Wipes · Event Recap") mirroring
    White Claw Surge structure with all Dude Wipes branding, mints the
    standing ``DW-`` check-in code, pins Event, and labels photo buckets.

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared). Recaps stay
    human-reviewed (walk-up leaves approved=False).

    Params: tenant (default "dude-wipes"), template_name, event_type,
    prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_dude_wipes_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-dude-wipes-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupStrengthOfNatureCheckinView(View):
    """GET/POST `/internal/cron/setup-strength-of-nature-checkin`.

    Creates the Strength of Nature tenant if missing (createTenant-style seeds),
    links active Spark admin users, seeds the Motions Xpress product catalog,
    creates the generic non-beverage Event recap template
    ("Strength of Nature · Event Recap"), labels photo buckets, pins Event,
    and mints the standing ``SON-`` check-in code.

    Idempotent: existing checkin_code is never rotated, and extra products,
    fields, or programs added later are preserved. Recaps stay human-reviewed
    (walk-up leaves approved=False).

    Params: tenant (default "strength-of-nature"), template_name, event_type,
    prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_strength_of_nature_checkin", stdout=out, **kwargs)
        except CommandError as exc:
            logger.info("setup-strength-of-nature-checkin cron rejected: %s", exc)
            return JsonResponse(
                {
                    "ok": False,
                    "error": "bad-input",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-strength-of-nature-checkin cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupBastionBuntinCheckinView(View):
    """GET/POST `/internal/cron/setup-bastion-buntin-checkin`.

    Creates the Bastion Buntin agency tenant if missing (createTenant-style
    seeds), seeds Future Golf + Avocados from Mexico Event Activation recaps
    (LD/Martinelli shape minus samples-given), mints the standing `BB-`
    check-in code, pins Future Golf as the default selectable program, and
    labels LD event photo buckets. Address location mode.

    Idempotent: get_or_create for templates, and an existing checkin_code is
    left alone (rotating it breaks every copy already shared). Recaps stay
    human-reviewed (walk-up leaves approved=False).

    Params: tenant (default "bastion-buntin"), prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_bastion_buntin_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-bastion-buntin-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupFreshVintageCheckinView(View):
    """GET/POST `/internal/cron/setup-fresh-vintage-checkin`.

    Creates the Fresh Vintage Farms tenant if missing (createTenant-style
    seeds), seeds the Costco Roadshow recap template, mints the standing
    ``FVF-`` check-in code, pins Costco Roadshow as the only event type,
    and labels photo buckets (including Expense Receipts).

    Idempotent: get_or_create for the template, and an existing checkin_code
    is left alone (rotating it breaks every copy already shared). Recaps stay
    human-reviewed (walk-up leaves approved=False). Tenant lookup is an exact
    slug or exact name — never a substring.

    Params: tenant (default "fresh-vintage-farms"), template_name, event_type,
    prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "template_name", "event_type", "prefix"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_fresh_vintage_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-fresh-vintage-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class InspectTenantsView(View):
    """GET/POST `/internal/cron/inspect-tenants`.

    READ-ONLY inventory of every tenant matching a name/slug substring, with
    per-relation row counts. Exists because `Tenant.slug` has no unique
    constraint, so duplicate rows can share a name AND a slug — at which point
    every name-based tool is ambiguous and you cannot tell which row holds the
    client's real data.

    Run this before any destructive tenant work. It writes nothing.

    Params: name (required), all_relations.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        name = (request.GET.get("name") or request.POST.get("name") or "").strip()
        if not name:
            return JsonResponse(
                {"ok": False, "error": "name-required"}, status=400
            )
        kwargs: dict = {"name": name}
        ar = (
            request.GET.get("all_relations")
            or request.POST.get("all_relations")
            or ""
        ).lower()
        if ar in ("1", "true", "yes", "on"):
            kwargs["all_relations"] = True

        out = io.StringIO()
        try:
            call_command("inspect_tenants", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("inspect-tenants cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AddRecapTemplateFieldsView(View):
    """GET/POST `/internal/cron/add-recap-template-fields`.

    Adds questions to an existing recap template from a JSON spec.

    `list_types` prints the available field types and writes nothing — the
    spec's "type" has to match one exactly, because the renderers key off it
    and an unknown type renders as an invisible field.

    DRY-RUN unless `apply` is truthy; idempotent either way.

    Params: list_types, template_id, spec (JSON array), create_sections,
    owner_email, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        def _flag(key: str) -> bool:
            return _param(key).lower() in ("1", "true", "yes", "on")

        kwargs: dict = {}
        if _flag("list_types"):
            kwargs["list_types"] = True
        else:
            raw_id = _param("template_id")
            spec = _param("spec")
            if not raw_id or not spec:
                return JsonResponse(
                    {"ok": False, "error": "template-id-and-spec-required"},
                    status=400,
                )
            try:
                kwargs["template_id"] = int(raw_id)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "template-id-must-be-an-integer"},
                    status=400,
                )
            kwargs["spec"] = spec
            for flag in ("create_sections", "apply"):
                if _flag(flag):
                    kwargs[flag] = True
            owner_email = _param("owner_email")
            if owner_email:
                kwargs["owner_email"] = owner_email

        out = io.StringIO()
        try:
            call_command("add_recap_template_fields", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("add-recap-template-fields cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AttachFpoRecapImagesView(View):
    """GET/POST `/internal/cron/attach-fpo-recap-images`.

    Generates and attaches FPO ("for position only") placeholder photos to a
    recap, one per photo category the tenant has. For demoing a completed recap
    before real field photos exist.

    DRY-RUN unless `apply` is truthy. `remove` deletes the placeholders (and
    their blobs) again, which is how the demo gets cleaned up.

    Params: recap_id (required), owner_email, remove, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        raw_id = _param("recap_id")
        if not raw_id:
            return JsonResponse(
                {"ok": False, "error": "recap-id-required"}, status=400
            )
        try:
            kwargs: dict = {"recap_id": int(raw_id)}
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "recap-id-must-be-an-integer"}, status=400
            )

        owner_email = _param("owner_email")
        if owner_email:
            kwargs["owner_email"] = owner_email
        for flag in ("remove", "apply"):
            if _param(flag).lower() in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("attach_fpo_recap_images", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("attach-fpo-recap-images cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class CloneRecapTemplateView(View):
    """GET/POST `/internal/cron/clone-recap-template`.

    Copies a recap template (sections + fields, never recaps) from one tenant
    to another. Three modes, mirroring the command:

      source_tenant only                     -> list that tenant's templates
      + source_template_id                   -> dump the full structure
      + target_tenant_id (+ apply)           -> clone it

    DRY-RUN unless `apply` is truthy, and idempotent when it isn't, so this is
    safe to hit while working out which template you actually want.

    Params: source_tenant, source_template_id, target_tenant_id, name,
    event_type, owner_email, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (
                request.GET.get(key) or request.POST.get(key) or ""
            ).strip()

        kwargs: dict = {}
        for key in (
            "source_tenant", "name", "event_type", "owner_email",
            "products_field",
        ):
            value = _param(key)
            if value:
                kwargs[key] = value

        # Repeatable on the command; accept newline- or pipe-separated here so
        # a single workflow input can carry more than one swap.
        raw_swaps = _param("replace_text")
        if raw_swaps:
            kwargs["replace_text"] = [
                part.strip()
                for part in raw_swaps.replace("|", "\n").splitlines()
                if part.strip()
            ]
        if _param("products_from_target").lower() in ("1", "true", "yes", "on"):
            kwargs["products_from_target"] = True
        for key in ("source_template_id", "target_tenant_id"):
            value = _param(key)
            if value:
                try:
                    kwargs[key] = int(value)
                except ValueError:
                    return JsonResponse(
                        {"ok": False, "error": f"{key}-must-be-an-integer"},
                        status=400,
                    )
        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        if not kwargs.get("source_tenant") and not kwargs.get("source_template_id"):
            return JsonResponse(
                {"ok": False, "error": "source-tenant-or-template-id-required"},
                status=400,
            )

        out = io.StringIO()
        try:
            call_command("clone_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("clone-recap-template cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class RecategorizeRecapFilesView(View):
    """GET/POST `/internal/cron/recategorize-recap-files`.

    Moves SPECIFIC recap files into another photo category — for receipts that
    landed in a bucket the expense export can't see (it matches categories
    containing "receipt"), leaving an invoice line unsubstantiated.

    Takes explicit file ids rather than a source category, because a
    tenant-wide source->target move would re-file genuine sampling photos as
    receipts on every other recap. Ids come from `dump_tenant_receipts`.

    DRY-RUN unless `execute`. Never deletes a file or moves a blob.

    Params: file_ids (required), target (required), execute.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        file_ids = _param("file_ids")
        target = _param("target")
        if not file_ids or not target:
            return JsonResponse(
                {"ok": False, "error": "file_ids-and-target-required"}, status=400
            )

        kwargs: dict = {"file_ids": file_ids, "target": target}
        if _param("execute").lower() in ("1", "true", "yes", "on"):
            kwargs["execute"] = True

        out = io.StringIO()
        try:
            call_command("recategorize_recap_files", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("recategorize-recap-files cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "execute": bool(kwargs.get("execute")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ListTenantRequestsView(View):
    """GET/POST `/internal/cron/list-tenant-requests`.

    Lists a tenant's requests by SUBMISSION date. Read-only.

    Exists to pick ids safely for the Torch Sheet backfill: that command takes
    explicit ids and will append whatever you give it, while the Sheet is only
    meant to carry public spark-form submissions. Nothing on the row records
    which path created it, so this prints the signals that distinguish them
    (created_by, requestor_email, created_at) rather than guessing.

    Params: tenant_id (required), days, since, until, public_only.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        raw_tid = _param("tenant_id")
        if not raw_tid:
            return JsonResponse(
                {"ok": False, "error": "tenant_id-required"}, status=400
            )
        try:
            kwargs: dict = {"tenant_id": int(raw_tid)}
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "tenant_id-must-be-an-integer"}, status=400
            )

        for key in ("since", "until"):
            v = _param(key)
            if v:
                kwargs[key] = v
        days = _param("days")
        if days:
            try:
                kwargs["days"] = int(days)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "days-must-be-an-integer"}, status=400
                )
        if _param("public_only").lower() in ("1", "true", "yes", "on"):
            kwargs["public_only"] = True

        out = io.StringIO()
        try:
            call_command("list_tenant_requests", stdout=out, **kwargs)
        except CommandError as exc:
            logger.info("list-tenant-requests cron rejected: %s", exc)
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc),
                 "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("list-tenant-requests cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class CountUserEventsView(View):
    """GET/POST `/internal/cron/count-user-events`.

    "How many <event type> are mapped to <person>?" — answered across every
    attribution column at once (Event.rmm_asigned, Request.rmm_asigned,
    requestor_email, created_by), broken out by event type.

    All four are reported rather than one, because they disagree and picking
    one silently is how a confident wrong number gets sent to a client.
    Soft-deleted requests are counted separately, since the dashboard KPIs
    exclude them and a total including them won't reconcile.

    READ-ONLY — no apply flag.

    Params: name or user_id (one required), tenant, event_type, list.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        kwargs: dict = {}
        for key in ("name", "tenant", "event_type"):
            value = _param(key)
            if value:
                kwargs[key] = value

        raw_id = _param("user_id")
        if raw_id:
            try:
                kwargs["user_id"] = int(raw_id)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "user_id-must-be-an-integer"}, status=400
                )
        if not kwargs.get("name") and not kwargs.get("user_id"):
            return JsonResponse(
                {"ok": False, "error": "name-or-user_id-required"}, status=400
            )
        if _param("list").lower() in ("1", "true", "yes", "on"):
            kwargs["list"] = True

        out = io.StringIO()
        try:
            call_command("count_user_events", stdout=out, **kwargs)
        except CommandError as exc:
            logger.info("count-user-events cron rejected: %s", exc)
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc),
                 "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("count-user-events cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ListCheckinLinksView(View):
    """GET/POST `/internal/cron/list-checkin-links`.

    Every live walk-up check-in link and what each is wired to — the pinned
    program, the recap form that program opens, and the photo buckets the page
    will actually serve.

    READ-ONLY, so there is no apply flag and no way to break anything with it.
    Exists because the failure modes here are silent: an unpinned link hands
    BAs an arbitrary recap form, and a photo bucket with no category row is
    dropped at render without a word.

    Params: tenant_id (optional — default is every tenant with a code).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw_id = (
            request.GET.get("tenant_id") or request.POST.get("tenant_id") or ""
        ).strip()
        if raw_id:
            try:
                kwargs["tenant_id"] = int(raw_id)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id-must-be-an-integer"},
                    status=400,
                )

        out = io.StringIO()
        try:
            call_command("list_checkin_links", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("list-checkin-links cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AddTenantUserView(View):
    """GET/POST `/internal/cron/add-tenant-user`.

    Adds a person to a tenant (client contact, admin, or BA). Same work as the
    `inviteUser` mutation behind the admin UI, reachable from a workflow.

    TWO SEPARATE GATES, and that is deliberate: `apply` creates the account and
    the tenant link; `send_invite` emails a real person at a client. Neither
    implies the other, so nobody emails an external contact by mis-reading a
    dry run. `send_invite` without `apply` is rejected rather than silently
    downgraded.

    Idempotent — an existing user keeps their role, gains the tenant link, and
    is reactivated if they were previously removed.

    Params: tenant_id, email (required), first_name, last_name, role
    (client|admin|ambassador), apply, send_invite.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        def _flag(key: str) -> bool:
            return _param(key).lower() in ("1", "true", "yes", "on")

        email = _param("email")
        if not email:
            return JsonResponse(
                {"ok": False, "error": "email-required"}, status=400
            )

        kwargs: dict = {"email": email, "role": _param("role") or "client"}
        for key in ("first_name", "last_name"):
            value = _param(key)
            if value:
                kwargs[key] = value

        tenant_id = _param("tenant_id")
        if tenant_id:
            try:
                kwargs["tenant_id"] = int(tenant_id)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id-must-be-an-integer"},
                    status=400,
                )

        if _flag("apply"):
            kwargs["apply"] = True
        if _flag("send_invite"):
            kwargs["send_invite"] = True

        out = io.StringIO()
        try:
            call_command("add_tenant_user", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("add-tenant-user cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "apply": bool(kwargs.get("apply")),
                "invited": bool(kwargs.get("send_invite")),
                "log": out.getvalue(),
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTenantCheckinView(View):
    """GET/POST `/internal/cron/setup-tenant-checkin`.

    The generic form of the per-brand check-in setup endpoints: mints the
    standing `/checkin/<code>` link for ANY tenant, pins the program(s) that
    decide which recap form a BA is handed, and backs the photo dropzones with
    real category rows.

    Keeps an existing code unless `code` forces one — `Tenant.checkin_code` is
    a single column, so re-minting silently repoints every BA already holding
    the old URL.

    `event_type` is repeatable on the command; accept newline- or
    pipe-separated here so one workflow input can carry a multi-program brand,
    first entry pinned as the default.

    Params: tenant_id (preferred) or tenant, code, code_prefix, event_type,
    photo_buckets (JSON), location_mode, training_url, timesheet_only
    (on/off, blank = leave), apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        kwargs: dict = {}
        for key in (
            "tenant", "code", "code_prefix", "photo_buckets",
            "location_mode", "training_url",
        ):
            value = _param(key)
            if value:
                kwargs[key] = value

        raw_types = _param("event_type")
        if raw_types:
            kwargs["event_types"] = [
                part.strip()
                for part in raw_types.replace("|", "\n").splitlines()
                if part.strip()
            ]

        tenant_id = _param("tenant_id")
        if tenant_id:
            try:
                kwargs["tenant_id"] = int(tenant_id)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id-must-be-an-integer"},
                    status=400,
                )
        if not kwargs.get("tenant_id") and not kwargs.get("tenant"):
            return JsonResponse(
                {"ok": False, "error": "tenant_id-or-tenant-required"}, status=400
            )

        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _param("recap_only").lower() in ("1", "true", "yes", "on"):
            kwargs["recap_only"] = True
        # Tri-state: blank leaves the tenant's time-sheet-only flag alone.
        ts = _param("timesheet_only").lower()
        if ts in ("1", "true", "yes", "on"):
            kwargs["timesheet_only"] = "on"
        elif ts in ("0", "false", "no", "off"):
            kwargs["timesheet_only"] = "off"

        out = io.StringIO()
        try:
            call_command("setup_tenant_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-tenant-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class TakedownTenantCheckinView(View):
    """GET/POST `/internal/cron/takedown-tenant-checkin`.

    Takes down public walk-up check-in link(s) for one or more tenants /
    targets / exact codes without deleting historical events, attendance, or
    recaps. Dry-run unless `apply` is truthy.

    Params: tenant_id (comma/pipe/newline-separated ints), target
    (comma/pipe/newline-separated needles), revoke_code
    (comma/pipe/newline-separated codes), before (optional ISO-8601 UTC cutoff),
    apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        def _split_list(raw: str) -> list[str]:
            if not raw:
                return []
            parts = raw.replace("|", "\n").replace(",", "\n").splitlines()
            return [p.strip() for p in parts if p.strip()]

        kwargs: dict = {}
        raw_ids = _split_list(_param("tenant_id"))
        if raw_ids:
            try:
                kwargs["tenant_ids"] = [int(x) for x in raw_ids]
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant_id-must-be-an-integer"},
                    status=400,
                )
        targets = _split_list(_param("target"))
        if targets:
            kwargs["targets"] = targets
        revoke_codes = _split_list(_param("revoke_code"))
        if revoke_codes:
            kwargs["revoke_codes"] = revoke_codes
        before = _param("before")
        if before:
            kwargs["before"] = before
        if not kwargs.get("tenant_ids") and not kwargs.get("targets") and not kwargs.get("revoke_codes"):
            return JsonResponse(
                {"ok": False, "error": "tenant_id-target-or-revoke_code-required"},
                status=400,
            )
        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("takedown_tenant_checkin", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("takedown-tenant-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTeamRecapLinkView(View):
    """GET/POST `/internal/cron/setup-team-recap-link`.

    Mints/keeps a tenant's client-team recap link (`Tenant.checkin_team_code`):
    no clock, event-type picker, recaps count in totals and carry the source
    label. Never re-mints an existing code; never touches the BA clock link or
    the agency link.

    Params: tenant (exact slug / request_url_name, default torch-thc), label,
    title, code_prefix, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        for key in ("tenant", "label", "title", "code_prefix"):
            if _str(key):
                kwargs[key] = _str(key)
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_team_recap_link", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-team-recap-link cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupJobBoardView(View):
    """GET/POST `/internal/cron/setup-job-board`.

    Mints (once) a brand's public BA job board link and lists the plan gigs
    it shows. An existing board token is kept, never re-minted.

    Params: tenant (exact slug / request_url_name, default torch-thc),
    apply (default DRY RUN), post_waiting (approve + create the event for
    waiting plans so they list; no emails).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("post_waiting").lower() in ("1", "true", "yes", "on"):
            kwargs["post_waiting"] = True

        out = io.StringIO()
        try:
            call_command("setup_job_board", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-job-board cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetCheckinResourcesView(View):
    """GET/POST `/internal/cron/set-checkin-resources`.

    Sets the BA resource buttons on a tenant's check-in page — Feel Free's
    training deck plus the photo-release QR the BA shows a consumer to scan.

    Idempotent: the desired list is normalised and diffed against what's stored,
    so a re-run with no content change writes nothing. Dry run by default and it
    prints both lists, so read that before passing apply.

    Params: tenant (exact slug preferred; default feel-free. Torch DB slug is
    torch-thc; public form slug keee-torch-thc also resolves), resources (JSON
    array, overrides the built-in preset), clear, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "resources"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        for flag in ("apply", "clear"):
            raw = (request.GET.get(flag) or request.POST.get(flag) or "").lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("set_checkin_resources", stdout=out, **kwargs)
        except CommandError as exc:
            # Unknown tenant / missing preset are caller errors, not Internal
            # Server Error. Returning 500 here paged Spark alerts
            # (CommandError:digest.cron_views:_run + django.request:log_response)
            # whenever an Action passed the Torch public-form slug keee-torch-thc
            # instead of the DB slug torch-thc. 400 still fails the GitHub
            # Action (non-200) without pretending the write ran.
            logger.info("set-checkin-resources cron rejected: %s", exc)
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set-checkin-resources cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupLdTrainingView(View):
    """GET/POST `/internal/cron/setup-ld-training`.

    Seeds the Liquid Death shareable BA training hub and returns its code —
    the `/training/<code>` link Ignite texts to BAs before their first shift.

    Idempotent: the hub is matched on (tenant, title) so re-running never
    mints a second code, and resources are matched on (hub, title) so copy
    and URL edits land in place. Safe to re-dispatch after a content change.

    Params: tenant (default "liquid death"), code (force an existing code),
    video_url (override the self-hosted MP4), apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "code", "video_url"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_ld_training", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-ld-training cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ResendBaWelcomeView(View):
    """POST `/internal/cron/resend-ba-welcome`.

    Reset an EXISTING user onto admin-created-BA rails (new temp password
    with forced change, verified + active, active Ambassador profile) and
    re-send the "Welcome to Spark by Ignite" email with the app buttons —
    for BAs whose account predated a staffing run so the bulk path skipped
    their welcome email. Dry-run (default) prints last_login/password state
    so an actively-used account isn't blindly reset. Params: email, execute.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        execute = _get("execute").lower() in ("1", "true", "yes", "on")
        email = _get("email")
        if not email:
            return JsonResponse({"ok": False, "error": "email-required"}, status=400)
        cmd_args = ["--email", email] + (["--apply"] if execute else [])

        out = io.StringIO()
        try:
            call_command("resend_ba_welcome", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("resend-ba-welcome cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "execute": execute, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ApproveFeelFreeWalkupRecapsView(View):
    """POST `/internal/cron/approve-feel-free-walkup-recaps`.

    One-shot backlog tool only. Feel Free requires Ignite admin approval
    before client send/visibility — do not treat this as ongoing auto-approve.
    Dry-run by default. Params: since (YYYY-MM-DD, required), apply, limit.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        since = _get("since")
        if not since:
            return JsonResponse({"ok": False, "error": "since-required"}, status=400)
        apply_it = _get("apply").lower() in ("1", "true", "yes", "on")
        limit = _get("limit")
        kwargs: dict = {"since": since}
        if apply_it:
            kwargs["apply"] = True
        if limit:
            kwargs["limit"] = int(limit)

        out = io.StringIO()
        try:
            call_command("approve_feel_free_walkup_recaps", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("approve-feel-free-walkup-recaps cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": apply_it, "since": since, "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ResendRecapApprovedSinceView(View):
    """POST `/internal/cron/resend-recap-approved-since`.

    Re-send client/RMM "Your activation recap is ready" for recaps
    approved on or after ``since`` (YYYY-MM-DD, America/Los_Angeles).
    Does not re-send Ignite internal review/suspect-numbers alerts.
    Girl Beer is marked sent without SMTP. Dry-run by default.
    Params: since, execute, html_only, recap_id, kind, after_id,
    through_id, exclude_id, limit, mark_girl_beer, mark_notified, force.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        since = _get("since")
        if not since:
            return JsonResponse({"ok": False, "error": "since-required"}, status=400)
        execute = _get("execute").lower() in ("1", "true", "yes", "on")
        html_only = _get("html_only").lower() in ("1", "true", "yes", "on")
        mark_girl_beer = _get("mark_girl_beer").lower() in ("1", "true", "yes", "on")
        mark_notified = _get("mark_notified").lower() in ("1", "true", "yes", "on")
        force = _get("force").lower() in ("1", "true", "yes", "on")
        recap_id = _get("recap_id")
        kind = _get("kind")
        after_id = _get("after_id")
        through_id = _get("through_id")
        exclude_id = _get("exclude_id")
        limit = _get("limit")
        cmd_args = ["--since", since]
        if not execute:
            cmd_args.append("--dry-run")
        if html_only:
            cmd_args.append("--html-only")
        if mark_girl_beer:
            cmd_args.append("--mark-girl-beer")
        if mark_notified:
            cmd_args.append("--mark-notified")
        if force:
            cmd_args.append("--force")
        if recap_id:
            cmd_args.extend(["--recap-id", recap_id])
        if kind in ("legacy", "custom"):
            cmd_args.extend(["--kind", kind])
        if after_id:
            cmd_args.extend(["--after-id", after_id])
        if through_id:
            cmd_args.extend(["--through-id", through_id])
        if limit:
            cmd_args.extend(["--limit", limit])
        for token in exclude_id.replace(" ", "").split(","):
            if token:
                cmd_args.extend(["--exclude-id", token])

        out = io.StringIO()
        try:
            call_command("resend_recap_approved_since", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("resend-recap-approved-since cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "exception": _concise_exc(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "execute": execute,
                "html_only": html_only,
                "mark_girl_beer": mark_girl_beer,
                "mark_notified": mark_notified,
                "force": force,
                "recap_id": recap_id,
                "since": since,
                "after_id": after_id,
                "through_id": through_id,
                "limit": limit,
                "log": out.getvalue(),
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class RetextTenantEventsView(View):
    """POST `/internal/cron/retext-tenant-events`.

    Literal find/replace in Event.notes + Request.notes + Job.description
    for one tenant/event-type — for facts baked into imported text that
    changed later (Feel Free 5.5h → 5h billable). Dry-run by default with
    per-model match counts. Params: tenant_name, event_type, find, replace,
    execute. See retext_tenant_events.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        execute = _get("execute").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = []
        for flag in ("tenant_name", "event_type", "find", "replace"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]
        if execute:
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("retext_tenant_events", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("retext-tenant-events cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "execute": execute, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ActivationAutopilotView(View):
    """POST `/internal/cron/activation-autopilot`.

    Emails never-signed-in BAs with a shift in the next window (once each,
    fresh welcome + temp password) and digests the stragglers to the
    Ignite team (send_activation_autopilot command). Scheduled every 6h.
    Params: window_hours, dry_run, digest.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        dry_run = _get("dry_run").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = []
        if _get("window_hours"):
            cmd_args += ["--window-hours", _get("window_hours")]
        # Opt-in: the straggler digest to the Ignite list is off unless asked
        # for. The BA welcome emails this job sends are unaffected.
        if _get("digest").lower() in ("1", "true", "yes", "on"):
            cmd_args += ["--digest"]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_activation_autopilot", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("activation-autopilot cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class RecapDataHealthView(View):
    """GET/POST `/internal/cron/recap-data-health`.

    Flags custom recaps whose parsed KPIs are implausible (conversion
    >100%, absurd consumer/unit counts) — catches bad numbers before they
    reach a client deck. Fires the `audit_recap_data_health` command;
    read-only. Params: tenant_slug, year, all_time, max_consumers,
    max_units, email, force_email (send this week's digest again).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _flag(name: str) -> bool:
            return _get(name).lower() in ("1", "true", "yes", "on")

        cmd_args: list[str] = []
        if _get("tenant_slug"):
            cmd_args += ["--tenant-slug", _get("tenant_slug")]
        if _get("year"):
            cmd_args += ["--year", _get("year")]
        if _flag("all_time"):
            cmd_args.append("--all-time")
        if _get("max_consumers"):
            cmd_args += ["--max-consumers", _get("max_consumers")]
        if _get("max_units"):
            cmd_args += ["--max-units", _get("max_units")]
        if _flag("unapproved_only"):
            cmd_args.append("--unapproved-only")
        # Default to emailing the digest unless explicitly disabled.
        if _get("email") == "" or _flag("email"):
            cmd_args.append("--email")
        if _flag("force_email"):
            cmd_args.append("--force-email")

        mails_everyone = "--email" in cmd_args and "--tenant-slug" not in cmd_args
        out = io.StringIO()
        try:
            with cron_advisory_lock("recap-data-health", needed=mails_everyone) as acquired:
                if not acquired:
                    return locked_answer()
                call_command("audit_recap_data_health", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("recap-data-health cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class StaffTenantEventsView(View):
    """POST `/internal/cron/staff-tenant-events`.

    Bulk-staff a tenant's imported events from a committed spec: ensure the
    BAs exist (NEW ones get the Welcome-to-Spark email with the app-store
    download buttons), create per-event Jobs at the spec's hourly rate, and
    book every group BA on every group event (AmbassadorJob + approved
    AmbassadorEvent — direct writes, no per-booking notification fan-out).
    Dry-run by default; pass execute=1 to write. Params: spec (default
    feel_free_staffing), owner_email, execute. See staff_tenant_events.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        execute = _get("execute").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = []
        for flag in ("spec", "owner_email"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]
        if execute:
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("staff_tenant_events", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("staff-tenant-events cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "execute": execute, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetTenantMileageTrackingView(View):
    """POST `/internal/cron/set-tenant-mileage-tracking`.

    Bulk-toggle GPS mileage tracking (Event.track_mileage + mileage_rate)
    on a tenant's events — the per-gig admin panel doesn't scale to an
    imported season. Dry-run by default; pass execute=1 to write. Params:
    tenant_name (required), event_type, since_date, rate (default 0.725;
    'none' = miles only), disable, execute. See set_tenant_mileage_tracking.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _flag(name: str) -> bool:
            return _get(name).lower() in ("1", "true", "yes", "on")

        execute = _flag("execute")
        cmd_args: list[str] = []
        for flag in ("tenant_name", "event_type", "since_date", "rate"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]
        if _flag("disable"):
            cmd_args.append("--off")
        if execute:
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("set_tenant_mileage_tracking", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("set-tenant-mileage-tracking cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "execute": execute, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


def _ld_rmm_unassigned_audit(tenant) -> dict:
    """Enumerate the demos that land in the LD Summary's 'Unassigned' RMM
    bucket and WHY. Mirrors recaps.ld_summary_export.compute_ld_program_breakdowns
    exactly (legacy Recap: assigned-RMM-then-state; custom: state-only). A demo
    is Unassigned when its event has no LD RMM assigned AND no state that maps to
    an RMM territory (routing.LIQUID_DEATH_TERRITORY). Read-only."""
    from collections import Counter

    from events.models import Event
    from recaps.ld_summary_export import (
        RMM_EMAIL_TO_NAME,
        STATE_TO_RMM,
        _event_rmm_name,
        _recap_state_code,
    )
    from recaps.models import CustomRecap, Recap

    ewr = (
        Event.objects.exclude(request__deleted_at__isnull=False)
        .filter(tenant=tenant, recaps__isnull=False)
        .distinct()
    )
    reasons: Counter = Counter()
    unmapped_states: Counter = Counter()
    nonld_emails: Counter = Counter()
    samples: list = []

    def _evd(ev) -> str:
        v = getattr(ev, "date", None)
        try:
            return v.strftime("%Y-%m-%d") if v else ""
        except Exception:
            return str(v)[:10] if v else ""

    def _email(ev) -> str:
        u = getattr(ev, "rmm_asigned", None)
        return (getattr(u, "email", "") or "").strip().lower()

    legacy_unassigned = 0
    for r in Recap.objects.filter(event__in=ewr).select_related(
        "state", "event", "event__state", "event__rmm_asigned"
    ):
        ev = getattr(r, "event", None)
        code = getattr(getattr(r, "state", None), "code", None) or getattr(
            getattr(ev, "state", None), "code", None
        )
        code = (str(code).strip().upper()[:2] or None) if code else None
        if _event_rmm_name(ev) or (STATE_TO_RMM.get(code) if code else None):
            continue
        legacy_unassigned += 1
        email = _email(ev)
        if email and email not in RMM_EMAIL_TO_NAME:
            nonld_emails[email] += 1
        if code:
            unmapped_states[code] += 1
        rkey = ("rmm_set_non_ld" if email else "no_rmm_on_event") + " + " + (
            "state_unmapped" if code else "no_state"
        )
        reasons["legacy: " + rkey] += 1
        if len(samples) < 60:
            samples.append({
                "src": "legacy", "event": (getattr(ev, "name", "") or "")[:70],
                "date": _evd(ev), "state": code or "—", "rmm_email": email or "—",
            })

    custom_unassigned = 0
    for cr in CustomRecap.objects.filter(tenant=tenant).select_related(
        "state", "event", "event__state", "event__rmm_asigned"
    ):
        state = _recap_state_code(cr)
        if state and STATE_TO_RMM.get(state):
            continue
        custom_unassigned += 1
        ev = getattr(cr, "event", None)
        email = _email(ev)
        if state:
            unmapped_states[state] += 1
        if email in RMM_EMAIL_TO_NAME:
            # would map if the custom path used the event's assigned RMM (it
            # only uses state) — a fixable attribution gap.
            reasons["custom: event_has_rmm_but_state_only_attribution"] += 1
        elif not state:
            reasons["custom: no_state"] += 1
        else:
            reasons["custom: state_unmapped"] += 1
        if len(samples) < 60:
            samples.append({
                "src": "custom", "event": (getattr(ev, "name", "") or "")[:70],
                "date": _evd(ev), "state": state or "—", "rmm_email": email or "—",
            })

    return {
        "total_unassigned": legacy_unassigned + custom_unassigned,
        "legacy_unassigned": legacy_unassigned,
        "custom_unassigned": custom_unassigned,
        "reasons": dict(reasons),
        "top_unmapped_states": unmapped_states.most_common(20),
        "non_ld_rmm_emails": nonld_emails.most_common(20),
        "samples": samples,
    }


@method_decorator(csrf_exempt, name="dispatch")
class LdDataCensusView(View):
    """GET/POST `/internal/cron/ld-data-census` — READ-ONLY, writes nothing.

    Reports the Liquid Death tenant's Spark data coverage so the Summary
    year-split + recaps export can be designed against real data: CustomRecap
    counts by event-year and month, Event counts by year, and the distinct
    recap field names (future recaps-tab columns). Secret-gated.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from collections import Counter

        from events.models import Event
        from recaps.models import CustomField, CustomRecap
        from recaps.pdf import _event_date
        from tenants.models import Tenant

        slug = (
            request.GET.get("tenant_slug") or request.POST.get("tenant_slug") or ""
        ).strip() or "ighn-liquid-death"
        tenant = Tenant.objects.filter(slug=slug).first()
        if tenant is None:
            tenant = Tenant.objects.filter(name__icontains="liquid death").first()
        if tenant is None:
            return JsonResponse({"ok": False, "error": "no-tenant", "slug": slug}, status=404)

        recap_year: Counter = Counter()
        recap_month: Counter = Counter()
        total_recaps = 0
        for r in CustomRecap.objects.filter(tenant=tenant).select_related("event"):
            total_recaps += 1
            d = _event_date(r)
            if d:
                recap_year[d.year] += 1
                recap_month[d.strftime("%Y-%m")] += 1
            else:
                recap_year["no-date"] += 1

        event_year: Counter = Counter()
        for e in Event.objects.filter(tenant=tenant).only("date"):
            event_year[e.date.year if e.date else "no-date"] += 1

        # Legacy Recap / ConsumerEngagements — the source the in-app dashboard
        # SUMS alongside CustomRecap. LD's bulk demo data lives here, not in
        # CustomRecap, which is why the CustomRecap-only counts above read tiny.
        from django.db.models import Sum

        legacy = {"error": None}
        legacy_recaps_by_year: Counter = Counter()
        ce_consumers_by_year: dict = {}
        try:
            from recaps.models import ConsumerEngagements, Recap

            for r in Recap.objects.filter(event__tenant=tenant).select_related("event"):
                ev = r.event
                legacy_recaps_by_year[ev.date.year if ev and ev.date else "no-date"] += 1
            ce_qs = ConsumerEngagements.objects.filter(recap__event__tenant=tenant)
            ce_agg = ce_qs.aggregate(
                c=Sum("total_consumer"),
                b=Sum("brand_aware_consumers"),
                w=Sum("willing_to_purchase_consumers"),
            )
            consumers_by_year: Counter = Counter()
            for ce in ce_qs.select_related("recap__event").only(
                "total_consumer", "recap__event__date"
            ):
                ev = getattr(getattr(ce, "recap", None), "event", None)
                yr = ev.date.year if ev and ev.date else "no-date"
                consumers_by_year[yr] += ce.total_consumer or 0
            ce_consumers_by_year = dict(consumers_by_year)
            legacy = {
                "error": None,
                "legacy_recap_total": Recap.objects.filter(event__tenant=tenant).count(),
                "consumer_engagements_rows": ce_qs.count(),
                "ce_total_consumers": ce_agg.get("c") or 0,
                "ce_total_brand_aware": ce_agg.get("b") or 0,
                "ce_total_willing": ce_agg.get("w") or 0,
            }
        except Exception as exc:  # noqa: BLE001
            legacy = {"error": _concise_exc(exc)}

        field_names = sorted(
            set(
                CustomField.objects.filter(
                    custom_recap_template__tenant=tenant
                ).values_list("name", flat=True)
            )
        )

        def _ord(d: dict) -> dict:
            return {str(k): v for k, v in sorted(d.items(), key=lambda kv: str(kv[0]))}

        # Audit the Summary's "Unassigned" RMM bucket (which demos don't map to
        # an RMM, and why). Always included — this is a manual, read-only endpoint.
        try:
            rmm_audit = _ld_rmm_unassigned_audit(tenant)
        except Exception as exc:  # noqa: BLE001
            rmm_audit = {"error": _concise_exc(exc)}

        return JsonResponse(
            {
                "ok": True,
                "tenant": tenant.slug,
                "rmm_audit": rmm_audit,
                "total_recaps": total_recaps,
                "recaps_by_year": _ord(recap_year),
                "recaps_by_month": _ord(recap_month),
                "events_by_year": _ord(event_year),
                "legacy_recaps_by_year": _ord(legacy_recaps_by_year),
                "ce_consumers_by_year": _ord(ce_consumers_by_year),
                "legacy": legacy,
                "recap_field_count": len(field_names),
                "recap_field_names": field_names,
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class CheckCronHealthView(View):
    """POST `/internal/cron/check-cron-health`.

    Fires `check_cron_health` — the staleness watchdog that reads the
    digest.CronRun heartbeats and emails the Ignite team when a recurring
    cron has gone overdue (older than its cadence) or is erroring. This is
    the proactive alarm on top of the passive System Health page: a job
    that silently stops firing surfaces within a cadence window instead of
    weeks later. One email a day at most, however often this is started.

    Google Cloud Scheduler starts it every morning. Note: the wrapper in
    digest.urls also records THIS endpoint's own heartbeat, so the watchdog
    is itself watched (add it to EXPECTED_MAX_HOURS to alert if it stops).

    Body / query params (all optional):
      - dry_run: "1" / "true" / "yes" — report the plan, send/stamp nothing.
      - throttle_hours: int (default 12) — don't re-alert the same cron
        within this many hours.
      - alert_never_seen: "1"/"true"/"yes" — also alert on watched crons
        with no heartbeat at all (off by default; cold-start noise).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        def _int(name: str, default: int) -> int | None:
            raw = request.GET.get(name) or request.POST.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        throttle_hours = _int("throttle_hours", 12)
        if throttle_hours is None:
            return JsonResponse(
                {"ok": False, "error": "throttle_hours must be an integer"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)
        alert_never_seen = _bool("alert_never_seen", default=False)

        cmd_args: list[str] = ["--throttle-hours", str(throttle_hours)]
        if dry_run:
            cmd_args.append("--dry-run")
        if alert_never_seen:
            cmd_args.append("--alert-never-seen")

        out = io.StringIO()
        try:
            call_command("check_cron_health", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Cron health check failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {"ok": True, "dry_run": dry_run, "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "check-cron-health"})


@method_decorator(csrf_exempt, name="dispatch")
class FixNeutonicGeoView(View):
    """POST `/internal/cron/fix-neutonic-geo` — one-off Neutonic geo data fix.

    Runs `fix_neutonic_geo`: sets the Austin Costco event's state to TX and
    deletes the leftover FL "TEST event Costco" recap. Dry-run unless
    ``apply=1``. Secret-gated; safe to re-run (idempotent + guarded).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply = raw in ("1", "true", "yes", "on")

        cmd_args: list[str] = ["--apply"] if apply else []
        out = io.StringIO()
        try:
            call_command("fix_neutonic_geo", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("fix_neutonic_geo cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "fix-neutonic-geo"})


@method_decorator(csrf_exempt, name="dispatch")
class FixTrackerMarketsView(View):
    """POST `/internal/cron/fix-tracker-markets` — re-derive request/event
    state + city Location from the address (`fix_tracker_markets`).

    Params: tenant (slug or request_url_name; blank = all tenants), apply
    (write; default dry-run). Writes via queryset update — no emails, no
    sheet mirror. Secret-gated; idempotent.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(n: str) -> str:
            return (request.GET.get(n) or request.POST.get(n) or "").strip()

        apply = _get("apply").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = ["--apply"] if apply else []
        if _get("tenant"):
            cmd_args += ["--tenant", _get("tenant")]
        out = io.StringIO()
        try:
            call_command("fix_tracker_markets", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("fix_tracker_markets cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "fix-tracker-markets"})


@method_decorator(csrf_exempt, name="dispatch")
class ApprovePendingRequestsView(View):
    """POST `/internal/cron/approve-pending-requests` — silently mark all
    pending/queued activation requests Approved for a single tenant
    (`approve_pending_requests`).

    Params: tenant (required: slug, request_url_name, name, or id), apply
    (default dry-run). Sends zero emails, preserves updated_at, and clears
    sidebar + dashboard caches. Secret-gated.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(n: str) -> str:
            return (request.GET.get(n) or request.POST.get(n) or "").strip()

        tenant = _get("tenant")
        if not tenant:
            return JsonResponse(
                {"ok": False, "error": "missing-tenant", "detail": "Pass tenant."},
                status=400,
            )
        apply = _get("apply").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = ["--tenant", tenant]
        if apply:
            cmd_args.append("--apply")
        out = io.StringIO()
        try:
            call_command("approve_pending_requests", *cmd_args, stdout=out)
        except CommandError as exc:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "bad-input",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("approve_pending_requests cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "tenant": tenant, "apply": apply, "log": out.getvalue()}
        )


@method_decorator(csrf_exempt, name="dispatch")
class SetPlanSetupDayView(View):
    """POST `/internal/cron/set-plan-setup-day` — flag a Torch plan as a
    setup / load-in day so it never counts as an event day
    (`set_plan_setup_day`).

    Params: search (lists matching plans), plan (uuid or REQ-XXXX), off=1
    (clear instead), apply=1. Dry run prints the scorecard before / after and
    rolls back. Sends nothing; never touches a recap. Secret-gated.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(n: str) -> str:
            return (request.GET.get(n) or request.POST.get(n) or "").strip()

        def _on(n: str) -> bool:
            return _get(n).lower() in ("1", "true", "yes")

        cmd_args: list[str] = []
        if _get("search"):
            cmd_args += ["--search", _get("search")]
        if _get("plan"):
            cmd_args += ["--plan", _get("plan")]
        if _on("off"):
            cmd_args.append("--off")
        if _on("apply"):
            cmd_args.append("--apply")
        out = io.StringIO()
        try:
            call_command("set_plan_setup_day", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set_plan_setup_day cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "set-plan-setup-day"})


@method_decorator(csrf_exempt, name="dispatch")
class SetRecapChoiceOptionsView(View):
    """POST `/internal/cron/set-recap-choice-options` — set a custom-recap
    choice field's allowed options (the builder only sets them at create time).

    Params (query or POST): tenant_slug (req), field_contains (req), options
    (comma-separated; omit to use the tenant's Product names), apply, overwrite.
    Dry-run unless apply=1. Secret-gated. Guarded: writes only when exactly one
    choice field matches field_contains.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _p(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str) -> bool:
            return _p(name).lower() in ("1", "true", "yes", "on")

        tenant_slug = _p("tenant_slug")
        field_contains = _p("field_contains")
        if not tenant_slug or not field_contains:
            return JsonResponse(
                {"ok": False, "error": "tenant_slug and field_contains are required"},
                status=400,
            )

        cmd_args = [
            "--tenant-slug", tenant_slug,
            "--field-contains", field_contains,
        ]
        options = _p("options")
        if options:
            cmd_args += ["--options", options]
        if _bool("apply"):
            cmd_args.append("--apply")
        if _bool("overwrite"):
            cmd_args.append("--overwrite")

        out = io.StringIO()
        try:
            call_command("set_recap_choice_options", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set_recap_choice_options cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "set-recap-choice-options"})


@method_decorator(csrf_exempt, name="dispatch")
class SendUpdateCheckPushView(View):
    """POST `/internal/cron/send-update-check-push` — broadcast a silent
    push telling every spark-mobile device to run its background OTA-update
    check right now, instead of waiting for a natural app-open.

    Dispatch-only (no schedule) — run manually right after publishing a new
    OTA via `eas update`, so a fix lands on field devices immediately.
    Dry-run unless ``apply=1``. Secret-gated. Requires spark-mobile build
    >= 37 (background-notification entitlement); older installed binaries
    silently ignore the wake, same as any unsupported push.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply = raw in ("1", "true", "yes", "on")

        cmd_args: list[str] = ["--apply"] if apply else []
        out = io.StringIO()
        try:
            call_command("send_update_check_push", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("send_update_check_push cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-update-check-push"})


@method_decorator(csrf_exempt, name="dispatch")
class AutoClockOutStaleShiftsView(View):
    """POST `/internal/cron/auto-clock-out`.

    Fires `auto_clock_out_stale_shifts` — inserts a scheduled-end clock-out
    for approved shifts whose BA clocked in but never clocked out, once the
    event ended more than `grace_minutes` ago. Idempotent (the clock-out row
    itself is the dedupe) and one run at a time. Designed for an hourly cron.

    Body / query params (all optional):
      - grace_minutes: int (default 120)
      - lookback_hours: int (default 24)
      - dry_run: "1" / "true" / "yes" — log, write nothing.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        def _int(name: str, default: int) -> int | None:
            raw = request.GET.get(name) or request.POST.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        grace_minutes = _int("grace_minutes", 120)
        lookback_hours = _int("lookback_hours", 24)
        if grace_minutes is None or lookback_hours is None:
            return JsonResponse(
                {"ok": False, "error": "grace_minutes/lookback_hours must be integers"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args = [
            "--grace-minutes", str(grace_minutes),
            "--lookback-hours", str(lookback_hours),
        ]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        # Two runs at once would both see the shift open and both close it.
        with cron_advisory_lock("auto-clock-out") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("auto_clock_out_stale_shifts", *cmd_args, stdout=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Auto clock-out cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse(
            {"ok": True, "grace_minutes": grace_minutes,
             "lookback_hours": lookback_hours, "dry_run": dry_run,
             "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "auto-clock-out"})


@method_decorator(csrf_exempt, name="dispatch")
class SendNoShowAlertsView(View):
    """POST `/internal/cron/no-show-alerts`.

    Fires `send_no_show_alerts` — nudges the BA + emails the Ignite team about
    approved shifts that started more than `threshold_minutes` ago with no
    clock-in / arrival of any kind. Deduped via
    AmbassadorEvent.no_show_alerted_at. Designed for a ~15-min GHA cron.

    Body / query params (all optional):
      - threshold_minutes: int (default 45)
      - lookback_hours: int (default 8)
      - dry_run: "1" / "true" / "yes" — log, send nothing, stamp nothing.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        def _int(name: str, default: int) -> int | None:
            raw = request.GET.get(name) or request.POST.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        threshold_minutes = _int("threshold_minutes", 45)
        lookback_hours = _int("lookback_hours", 8)
        if threshold_minutes is None or lookback_hours is None:
            return JsonResponse(
                {"ok": False,
                 "error": "threshold_minutes/lookback_hours must be integers"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args = [
            "--threshold-minutes", str(threshold_minutes),
            "--lookback-hours", str(lookback_hours),
        ]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_no_show_alerts", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001
            logger.exception("No-show alerts cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "threshold_minutes": threshold_minutes,
             "lookback_hours": lookback_hours, "dry_run": dry_run,
             "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "no-show-alerts"})


class PurgeWalkinEventView(View):
    """POST `/internal/cron/purge-walkin-event`.

    Fires `purge_walkin_event` — removes a junk Event conjured through a
    standing check-in link (a typo'd address, a test tap, an abandoned
    check-in). These are not cosmetic: `recent_checkin_locations()` feeds
    every event's address back to the next BA as a store suggestion, so one
    bad address becomes a permanent wrong answer in the field autocomplete.

    SAFE — DRY-RUN by default; only an explicit `execute=true` deletes. The
    command itself REFUSES on any event carrying a recap, a clock punch, or an
    approved booking, and requires `expect_name` to match the event's name.

    Body / query params:
      - event_uuid  (required)
      - expect_name (required) — substring that must appear in the name
      - execute: "1"/"true"/"yes" — apply (default OFF → dry-run)
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        event_uuid = _param("event_uuid")
        expect_name = _param("expect_name")
        if not event_uuid or not expect_name:
            return JsonResponse(
                {"ok": False, "error": "event_uuid and expect_name are required"},
                status=400,
            )
        execute = _param("execute").lower() in ("1", "true", "yes", "on")

        out = io.StringIO()
        try:
            call_command(
                "purge_walkin_event",
                stdout=out,
                event_uuid=event_uuid,
                expect_name=expect_name,
                apply=execute,
            )
        except Exception as exc:  # noqa: BLE001 — surface refusals to caller
            logger.exception("purge-walkin-event cron failed")
            return JsonResponse(
                {"ok": False, "error": str(exc), "output": out.getvalue()},
                status=400,
            )
        return JsonResponse(
            {"ok": True, "endpoint": "purge-walkin-event",
             "executed": execute, "output": out.getvalue()}
        )


class DailyCheckinHoursView(View):
    """POST `/internal/cron/daily-checkin-hours`.

    Fires `email_daily_checkin_hours` — the end-of-day clock-in/out summary to
    the events@ inbox (settings.CHECKIN_HOURS_NOTIFY_EMAILS). Scheduled 10pm PT.

    Sends nothing on a day with no clock activity, so a quiet day is silence
    rather than an empty email.

    Body / query params (all optional):
      - date: YYYY-MM-DD (default: today in --timezone)
      - timezone: IANA name (default America/Los_Angeles)
      - dry_run: "1"/"true" — compute and report, send nothing
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs = {}
        if _param("date"):
            kwargs["date"] = _param("date")
        if _param("timezone"):
            kwargs["timezone"] = _param("timezone")
        if _param("dry_run").lower() in ("1", "true", "yes", "on"):
            kwargs["dry_run"] = True

        out = io.StringIO()
        try:
            call_command("email_daily_checkin_hours", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("daily-checkin-hours cron failed")
            return JsonResponse(
                {"ok": False, "error": str(exc), "output": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "endpoint": "daily-checkin-hours", "output": out.getvalue()}
        )


class ListTenantsView(View):
    """POST `/internal/cron/list-tenants`.

    READ-ONLY. Lists tenants with name, slug, created date and member count —
    the facts that separate "the client was never created" from "it exists but
    you can't see it", which the UI alone can't tell you apart.

    Params: search (optional substring), verbose ("1" adds creator / request
    URL / check-in code).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs = {}
        if _param("search"):
            kwargs["search"] = _param("search")
        if _param("verbose").lower() in ("1", "true", "yes", "on"):
            kwargs["verbose"] = True

        out = io.StringIO()
        try:
            call_command("list_tenants", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.exception("list-tenants cron failed")
            return JsonResponse(
                {"ok": False, "error": str(exc), "output": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "endpoint": "list-tenants", "output": out.getvalue()}
        )


@method_decorator(csrf_exempt, name="dispatch")
class SendEventConfirmationsView(View):
    """POST `/internal/cron/send-event-confirmations`.

    Fires the `send_event_confirmations` command — the 24h-before and
    3h-before re-sends of an event confirmation an admin already sent from the
    "Send Event Confirmation" tab. The "booked" send is never swept; only an
    admin pressing Send produces it.

    There's no Redis/rqscheduler on Cloud Run, so the delayed re-sends can't be
    scheduled jobs — this is the wall-clock sweep that replaces them, same
    shape as activation-reminders / recap-nudges. Sends INLINE (no worker), and
    is fully synchronous: `asyncio.run()` on this path deadlocks.

    Idempotent per (confirmation, stage) via a unique-constrained
    EventConfirmationSend row claimed before each send, so overlapping runs
    can't double-email a BA.

    Body / query params (all optional):
      - dry_run: "1" / "true" / "yes" — report what would fire, send nothing.
        RUN THIS FIRST after any change; the sweep emails real BAs.
      - grace_hours: int (default 6) — how stale a due reminder may be before
        it's dropped, so cron downtime can't fire a "24 hours before" email an
        hour before the shift.
      - tenant_id: int — restrict to a single tenant.
      - max_sends: int (default 100) — hard cap for one run.
      - preview_to: email — send ONE sample confirmation to this address and
        do nothing else. Writes nothing, touches no real BA. This is how you
        verify staffing@igniteproductions.co is a verified Resend sender, since
        the API key only exists on Cloud Run.
      - preview_stage: booked | t24 | t3 | all (default booked).
      - preview_tenant_id: int — build the preview from a real tenant's name
        and recap/training links.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        def _int(name: str, default: int | None) -> int | None | str:
            raw = request.GET.get(name) or request.POST.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                return "invalid"

        dry_run = _bool("dry_run", default=False)
        grace_hours = _int("grace_hours", 6)
        tenant_id = _int("tenant_id", None)
        max_sends = _int("max_sends", 100)
        for name, value in (
            ("grace_hours", grace_hours),
            ("tenant_id", tenant_id),
            ("max_sends", max_sends),
        ):
            if value == "invalid":
                return JsonResponse(
                    {"ok": False, "error": f"{name} must be an integer"},
                    status=400,
                )

        # Preview short-circuits everything else: one sample email out, no
        # sweep, no writes.
        preview_to = (
            request.GET.get("preview_to") or request.POST.get("preview_to") or ""
        ).strip()
        if preview_to:
            preview_stage = (
                request.GET.get("preview_stage")
                or request.POST.get("preview_stage")
                or "booked"
            )
            if preview_stage not in ("booked", "t24", "t3", "all"):
                return JsonResponse(
                    {
                        "ok": False,
                        "error": "preview_stage must be booked, t24, t3 or all",
                    },
                    status=400,
                )
            preview_args = ["--preview-to", preview_to,
                            "--preview-stage", preview_stage]
            preview_tenant = _int("preview_tenant_id", None)
            if preview_tenant == "invalid":
                return JsonResponse(
                    {"ok": False, "error": "preview_tenant_id must be an integer"},
                    status=400,
                )
            if preview_tenant is not None:
                preview_args.extend(["--preview-tenant-id", str(preview_tenant)])

            out = io.StringIO()
            try:
                call_command("send_event_confirmations", *preview_args, stdout=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Event confirmation preview failed")
                return JsonResponse(
                    {
                        "ok": False,
                        "error": "command-failed",
                        "detail": str(exc),
                        "log": out.getvalue(),
                    },
                    status=500,
                )
            log = out.getvalue()
            return JsonResponse(
                {
                    # A rejected Resend send is reported in the log, not raised —
                    # so surface it as not-ok rather than a misleading 200 "ok".
                    "ok": "FAILED" not in log,
                    "endpoint": "send-event-confirmations",
                    "preview_to": preview_to,
                    "preview_stage": preview_stage,
                    "log": log,
                }
            )

        cmd_args: list[str] = [
            "--grace-hours", str(grace_hours),
            "--max-sends", str(max_sends),
        ]
        if dry_run:
            cmd_args.append("--dry-run")
        if tenant_id is not None:
            cmd_args.extend(["--tenant-id", str(tenant_id)])

        out = io.StringIO()
        try:
            call_command("send_event_confirmations", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Event confirmations cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "ok": True,
                "endpoint": "send-event-confirmations",
                "dry_run": dry_run,
                "grace_hours": grace_hours,
                "tenant_id": tenant_id,
                "max_sends": max_sends,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-event-confirmations"})


@method_decorator(csrf_exempt, name="dispatch")
class SetTenantJobReminderEmailsView(View):
    """POST `/internal/cron/set-tenant-job-reminder-emails`.

    Fires `set_tenant_job_reminder_emails` — turns a tenant's legacy 24h/3h
    AmbassadorJob reminder EMAILS off (or back on). A brand using the "Send
    Event Confirmation" tab sends its own 24h/3h emails, so leaving the legacy
    ones on means two differently-shaped reminders per shift.

    Email only: the 15-min-before / 15-min-after-end PUSH reminders on that same
    cron have no equivalent in the confirmation tab and keep firing.

    Dispatch-only (no schedule). Params:
      - tenant_slug or tenant_name (required)
      - on: "1"/"true" — RESTORE the legacy emails instead of suppressing
      - apply: "1"/"true" — actually write (otherwise reports only)
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (
                request.GET.get(name) or request.POST.get(name) or ""
            ).strip()

        def _bool(name: str) -> bool:
            return _param(name).lower() in ("1", "true", "yes", "on")

        slug = _param("tenant_slug")
        name = _param("tenant_name")
        if not slug and not name:
            return JsonResponse(
                {"ok": False, "error": "tenant_slug or tenant_name is required"},
                status=400,
            )

        cmd_args: list[str] = []
        if slug:
            cmd_args.extend(["--tenant-slug", slug])
        else:
            cmd_args.extend(["--tenant-name", name])
        if _bool("on"):
            cmd_args.append("--on")
        if _bool("apply"):
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("set_tenant_job_reminder_emails", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set-tenant-job-reminder-emails cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "ok": True,
                "endpoint": "set-tenant-job-reminder-emails",
                "applied": _bool("apply"),
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "set-tenant-job-reminder-emails"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class SetRequestAutoApproveView(View):
    """POST `/internal/cron/set-request-auto-approve`.

    Runs `set_request_auto_approve`: per-tenant request auto-approve on/off
    plus the CC list on the auto-approved request email. Recaps unaffected.

    Params: tenants (comma-separated slugs, required), cc (comma-separated
    emails; omit to keep the stored list), off, apply (default DRY RUN).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str) -> bool:
            return _param(name).lower() in ("1", "true", "yes", "on")

        tenants = _param("tenants")
        if not tenants:
            return JsonResponse({"ok": False, "error": "tenants is required"}, status=400)
        kwargs: dict = {"tenants": tenants}
        if _param("cc"):
            kwargs["cc"] = _param("cc")
        if _bool("off"):
            kwargs["off"] = True
        apply_it = _bool("apply")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("set_request_auto_approve", stdout=out, **kwargs)
        except CommandError as exc:
            logger.info("set-request-auto-approve cron rejected: %s", exc)
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc),
                 "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("set-request-auto-approve cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})


@method_decorator(csrf_exempt, name="dispatch")
class SendShiftSmsView(View):
    """POST `/internal/cron/shift-sms`.

    Fires `send_shift_sms` — texts ambassadors from Ignite's Quo number: a
    pre-shift reminder two hours ahead, a missing-recap reminder 30 minutes
    after the shift, and one follow-up the next morning. Each is sent at
    most once per ambassador per event (`ShiftSms`). Sends nothing unless
    SHIFT_SMS_ENABLED and the Quo settings are present. Every-10-minutes
    GHA cron.

    Params: dry_run ("1"/"true"/"yes") — list who is due, send nothing.
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        dry_run = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).lower() in ("1", "true", "yes", "on")
        out = io.StringIO()
        with cron_advisory_lock("shift-sms") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command(
                    "send_shift_sms", *(["--dry-run"] if dry_run else []), stdout=out
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Shift SMS cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = _check_secret(request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "shift-sms"})


@method_decorator(csrf_exempt, name="dispatch")
class ProposeRecapRetailersView(View):
    """POST `/internal/cron/propose-recap-retailers`.

    Fires `propose_recap_retailers` — suggests a retailer for recapped events
    that have none, for staff to accept while reviewing the recap. Changes no
    event, recap or retailer. Hourly GHA cron.

    Params: dry_run ("1"/"true"/"yes"), tenant (int), days (int), limit (int).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        dry_run = _param("dry_run").lower() in ("1", "true", "yes", "on")
        args: list[str] = ["--dry-run"] if dry_run else []
        for name in ("tenant", "days", "limit"):
            value = _param(name)
            if value.isdigit():
                args += [f"--{name}", value]
        out = io.StringIO()
        with cron_advisory_lock("propose-recap-retailers") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("propose_recap_retailers", *args, stdout=out, stderr=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Retailer proposal cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "propose-recap-retailers"})


@method_decorator(csrf_exempt, name="dispatch")
class ProposeRetailerAliasesView(View):
    """POST `/internal/cron/propose-retailer-aliases`.

    Fires `propose_retailer_aliases` — stores, as suggestions for staff, the
    store names that look like the same store written differently. Changes
    no chart, retailer, request or event; only accepted aliases are read.

    Params: dry_run ("1"/"true"/"yes"), tenant (int), limit (int, tenants),
    no_ai ("1"/"true"/"yes").
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _flag(name: str) -> bool:
            return _param(name).lower() in ("1", "true", "yes", "on")

        dry_run = _flag("dry_run")
        args: list[str] = ["--dry-run"] if dry_run else []
        if _flag("no_ai"):
            args.append("--no-ai")
        for name in ("tenant", "limit"):
            value = _param(name)
            if value.isdigit():
                args += [f"--{name}", value]
        out = io.StringIO()
        try:
            call_command("propose_retailer_aliases", *args, stdout=out, stderr=out)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Retailer alias cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "propose-retailer-aliases"})


@method_decorator(csrf_exempt, name="dispatch")
class PrebuildFeedbackThemesView(View):
    """POST `/internal/cron/prebuild-feedback-themes`.

    Fires `prebuild_feedback_themes` — builds "What consumers said" ahead of
    time for the date ranges the dashboard and report offer, so the page
    reads a stored result. Sends nothing; stores only the themes cache.

    Params: dry_run ("1"/"true"/"yes"), tenant (int), days (int),
    max_seconds (int).
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        dry_run = _param("dry_run").lower() in ("1", "true", "yes", "on")
        args: list[str] = ["--dry-run"] if dry_run else []
        for name, flag in (("tenant", "--tenant"), ("days", "--days"),
                           ("max_seconds", "--max-seconds")):
            value = _param(name)
            if value.isdigit():
                args += [flag, value]
        out = io.StringIO()
        with cron_advisory_lock("prebuild-feedback-themes") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("prebuild_feedback_themes", *args, stdout=out, stderr=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Feedback themes prebuild cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "prebuild-feedback-themes"})


class _CatchUpView(View):
    """A one-off catch-up that somebody starts by hand. Nothing schedules it.

    It only counts unless ``apply`` is exactly ``true``. A run that reads is
    small, so it ends inside Cloud Run's 900 second limit: run it again for the
    rest. A brand or limit that is not a whole number is refused, so a typing
    mistake never widens a paid run.

    Params: apply ("true"), tenant (int id, blank = every brand), limit (int).
    """

    slug = ""
    command = ""
    default_limit = 20
    max_limit = 50

    def _extra_args(self, param: Callable[[str], str]) -> list[str]:
        return []

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        apply = _param("apply") == "true"
        tenant, limit = _param("tenant"), _param("limit") or str(self.default_limit)
        for name, value in (("tenant", tenant), ("limit", limit)):
            if value and not (value.isascii() and value.isdigit() and int(value) > 0):
                return JsonResponse({"ok": False, "error": f"bad-{name}"}, status=400)
        args = ["--limit", str(min(int(limit), self.max_limit))]
        args += ["--tenant", tenant] if tenant else []
        args += ["--apply"] if apply else []
        args += self._extra_args(_param)
        out = io.StringIO()
        with cron_advisory_lock(self.slug) as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command(self.command, *args, stdout=out, stderr=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("%s failed", self.slug)
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse({"ok": True, "applied": apply, "log": out.getvalue()})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = _check_secret(request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)


@method_decorator(csrf_exempt, name="dispatch")
class ReadMissedRecapCommentsView(_CatchUpView):
    """POST `/internal/cron/read-missed-recap-comments`.

    Fires `read_missed_recap_comments`: shopper comments on approved recaps
    that Spark never read. Extra param: retry_empty ("true") also reads the
    ones that gave nothing before.
    """

    slug = "read-missed-recap-comments"
    command = "read_missed_recap_comments"

    def _extra_args(self, param: Callable[[str], str]) -> list[str]:
        args = ["--max-seconds", "600"]
        return [*args, "--retry-empty"] if param("retry_empty") == "true" else args


@method_decorator(csrf_exempt, name="dispatch")
class ReadTaggedShelfPhotosView(_CatchUpView):
    """POST `/internal/cron/read-tagged-shelf-photos`.

    Fires `read_tagged_shelf_photos`: older shelf photos filed in another
    photo section. The reader itself stops after four minutes.
    """

    slug = "read-tagged-shelf-photos"
    command = "read_tagged_shelf_photos"


@method_decorator(csrf_exempt, name="dispatch")
class GeocodeEventsView(View):
    """POST `/internal/cron/geocode-events`.

    Fires `geocode_events` — looks up a map position for upcoming events
    that have a street address and no coordinates, so the staff maps can
    draw them. Stores into `EventMapPoint`; never writes `Event.coordinates`.

    Params: dry_run ("1"/"true"/"yes") — list what would be looked up,
    store nothing; tenant (int id) — one tenant only; limit (int) — most
    events to look up this run.
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        dry_run = _param("dry_run").lower() in ("1", "true", "yes", "on")
        args: list[str] = ["--dry-run"] if dry_run else []
        for name in ("tenant", "limit"):
            raw = _param(name)
            if not raw:
                continue
            try:
                args += [f"--{name}", str(int(raw))]
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": f"invalid-{name}"}, status=400
                )
        out = io.StringIO()
        with cron_advisory_lock("geocode-events") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("geocode_events", *args, stdout=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Geocode events cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "geocode-events"})


@method_decorator(csrf_exempt, name="dispatch")
class GeocodeAccountMapView(View):
    """POST `/internal/cron/geocode-account-map`.

    Fires `geocode_account_map` — looks up a position for requests the
    Account Map cannot draw (an address, but no coordinates and no placed
    event). Stores into `RequestMapPoint`; never writes `Request.coordinates`.

    DRY RUN unless `execute=true` is passed: the command only counts.
    Params: execute ("1"/"true"/"yes"), tenant (int id), limit (int).
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        execute = _param("execute").lower() in ("1", "true", "yes", "on")
        args: list[str] = ["--apply"] if execute else []
        raw_tenant = _param("tenant")
        if raw_tenant:
            if raw_tenant.isdigit():
                args += ["--tenant", str(int(raw_tenant))]
            else:
                from tenants.models import Tenant

                t_row = (
                    Tenant.objects.filter(slug__iexact=raw_tenant).first()
                    or Tenant.objects.filter(request_url_name__iexact=raw_tenant).first()
                    or Tenant.objects.filter(name__iexact=raw_tenant).first()
                )
                if t_row is None:
                    return JsonResponse(
                        {"ok": False, "error": "invalid-tenant"}, status=400
                    )
                args += ["--tenant", str(int(t_row.id))]
        raw_limit = _param("limit")
        if raw_limit:
            try:
                args += ["--limit", str(int(raw_limit))]
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-limit"}, status=400
                )
        out = io.StringIO()
        with cron_advisory_lock("geocode-account-map") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("geocode_account_map", *args, stdout=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Geocode account map cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc),
                     "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse({"ok": True, "executed": execute, "log": out.getvalue()})

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "geocode-account-map"})


def _registered_views() -> dict[str, Any]:
    """Map URL path → view class. Lets `digest/urls.py` mount these
    without each one being re-exported explicitly.
    """
    return {
        "send-admin-digest": SendAdminDigestWithExceptionsView,
        "send-executive-summary": SendExecutiveSummaryView,
        "send-new-gig-digest": SendNewGigDigestView,
        "send-recap-reminders": SendRecapRemindersView,
        "send-open-shift-alerts": SendOpenShiftAlertsView,
        "activation-reminders": SendActivationRemindersView,
        "send-event-confirmations": SendEventConfirmationsView,
        "set-tenant-job-reminder-emails": SetTenantJobReminderEmailsView,
        "set-request-auto-approve": SetRequestAutoApproveView,
        "auto-clock-out": AutoClockOutStaleShiftsView,
        "no-show-alerts": SendNoShowAlertsView,
        "pre-shift-checklists": SendPreShiftChecklistsView,
        "ambassador-job-reminders": SendAmbassadorJobRemindersView,
        "recap-nudges": SendRecapNudgesView,
        "walkup-draft-reminders": SendWalkupDraftRemindersView,
        "shift-sms": SendShiftSmsView,
        "sync-sheet-staffing": SyncSheetStaffingView,
        "propose-recap-retailers": ProposeRecapRetailersView,
        "propose-retailer-aliases": ProposeRetailerAliasesView,
        "geocode-events": GeocodeEventsView,
        "geocode-account-map": GeocodeAccountMapView,
        "prebuild-feedback-themes": PrebuildFeedbackThemesView,
        "send-payment-notifications": SendPaymentNotificationsView,
        "send-document-expiry-reminders": SendDocumentExpiryRemindersView,
        "send-scheduled-client-reports": SendScheduledClientReportsView,
        "send-client-weekly-digest": SendClientWeeklyDigestView,
        "generate-weekly-narration": GenerateWeeklyNarrationView,
        "generate-weekly-client-summaries": GenerateWeeklyClientSummariesView,
        "generate-brand-insights": GenerateBrandInsightsView,
        "repair-approved-event-status": RepairApprovedEventStatusView,
        "repair-missing-events-for-approved-requests": (
            RepairMissingEventsForApprovedRequestsView
        ),
        "repair-event-dates": RepairEventDatesView,
        "fix-neutonic-geo": FixNeutonicGeoView,
        "fix-tracker-markets": FixTrackerMarketsView,
        "audit-request-statuses": AuditRequestStatusesView,
        "approve-pending-requests": ApprovePendingRequestsView,
        "audit-routing-state": AuditRoutingStateView,
        "audit-torch-plan-buckets": AuditTorchPlanBucketsView,
        "set-plan-setup-day": SetPlanSetupDayView,
        "set-recap-choice-options": SetRecapChoiceOptionsView,
        "send-update-check-push": SendUpdateCheckPushView,
        "backfill-event-coordinates": BackfillEventCoordinatesView,
        "backfill-ambassador-coordinates": BackfillAmbassadorCoordinatesView,
        "backfill-request-rmm-routing": BackfillRequestRmmRoutingView,
        "backfill-event-state": BackfillEventStateView,
        "build-poli-tab": BuildPoliTabView,
        "repair-request-activation-time": RepairRequestActivationTimeView,
        "backfill-girlbeer-receipts": BackfillGirlBeerReceiptsView,
        "audit-tenant-onboarding": AuditTenantOnboardingView,
        "audit-recap-product-options": AuditRecapProductOptionsView,
        "audit-tenant-consumers": AuditTenantConsumersView,
        "audit-tenant-account-spend": AuditTenantAccountSpendView,
        "dump-tenant-receipts": DumpTenantReceiptsView,
        "regenerate-recap-pdfs": RegenerateRecapPdfsView,
        "read-recap-receipts": ReadRecapReceiptsView,
        "score-recap-photos": ScoreRecapPhotosView,
        "build-recap-decks": BuildRecapDecksView,
        "read-shelf-photos": ReadShelfPhotosView,
        "read-missed-recap-comments": ReadMissedRecapCommentsView,
        "read-tagged-shelf-photos": ReadTaggedShelfPhotosView,
        "campaign-to-date": CampaignToDateView,
        "dedupe-skills": DedupeSkillsView,
        "purge-walkin-event": PurgeWalkinEventView,
        "daily-checkin-hours": DailyCheckinHoursView,
        "list-tenants": ListTenantsView,
        "apply-girl-beer-branding": ApplyGirlBeerBrandingView,
        "shift-confirmations": SendShiftConfirmationsView,
        "provision-review-ambassador": ProvisionReviewAmbassadorView,
        "import-event-schedule": ImportEventScheduleView,
        "verify-user": VerifyUserView,
        "demote-admin": DemoteAdminView,
        "audit-ignite-domain-accounts": AuditIgniteDomainAccountsView,
        "ensure-ambassador-profile": EnsureAmbassadorProfileView,
        "set-event-date": SetEventDateView,
        "book-ambassador-on-event": BookAmbassadorOnEventView,
        "set-tenant-event-types": SetTenantEventTypesView,
        "set-custom-recap-field": SetCustomRecapFieldView,
        "seed-brew-dr-recap-template": SeedBrewDrRecapTemplateView,
        "seed-drekker-recap-template": SeedDrekkerRecapTemplateView,
        "seed-daou-recap-template": SeedDaouRecapTemplateView,
        "seed-neutonic-recap-template": SeedNeutonicRecapTemplateView,
        "seed-mab-recap-template": SeedMabRecapTemplateView,
        "seed-ld-product-seeding-recap-template": SeedLdProductSeedingRecapTemplateView,
        "setup-brew-dr-checkin": SetupBrewDrCheckinView,
        "setup-drekker-checkin": SetupDrekkerCheckinView,
        "setup-daou-checkin": SetupDaouCheckinView,
        "setup-neutonic-checkin": SetupNeutonicCheckinView,
        "setup-mab-checkin": SetupMabCheckinView,
        "setup-mab-long-drink-checkin": SetupMabLongDrinkCheckinView,
        "onboard-long-drink-products": OnboardLongDrinkProductsView,
        "onboard-drekker-products": OnboardDrekkerProductsView,
        "onboard-brew-dr-products": OnboardBrewDrProductsView,
        "onboard-daou-products": OnboardDaouProductsView,
        "import-demo-recaps": ImportDemoRecapsView,
        "audit-client-submissions": AuditClientSubmissionsView,
        "dump-field-sampling": DumpFieldSamplingView,
        "dump-recap-fields": DumpRecapFieldsView,
        "audit-legacy-recaps": AuditLegacyRecapsView,
        "audit-number-fixes": AuditNumberFixesView,
        "audit-access-misuse": AuditAccessMisuseView,
        "export-recaps-to-sheet": ExportRecapsToSheetView,
        "export-ld-summary": ExportLdSummaryView,
        "export-girlbeer-summary": ExportGirlbeerSummaryView,
        "backfill-recap-retailers": BackfillRecapRetailersView,
        "normalize-recap-locations": NormalizeRecapLocationsView,
    "backfill-store-recap-names": BackfillStoreRecapNamesView,
    "offboard-client-users": OffboardClientUsersView,
    "strip-torch-suppress-recipients": StripTorchSuppressRecipientsView,
    "import-store-roster": ImportStoreRosterView,
    "audit-torch-recaps": AuditTorchRecapsView,
        "describe-sheet-tabs": DescribeSheetTabsView,
        "fix-ld-kpi-totals": FixLdKpiTotalsView,
        "add-ld-others-row": AddLdOthersRowView,
        "add-ld-type-rows": AddLdTypeRowsView,
        "audit-brand-group-sheet-config": AuditBrandGroupSheetConfigView,
        "audit-ld-tracker-sync": AuditLdTrackerSyncView,
        "explain-request-mirror": ExplainRequestMirrorView,
        "sync-tenant-to-sheet-incremental": SyncTenantToSheetIncrementalView,
        "reconcile-tracker-rows": ReconcileTrackerRowsView,
        "link-walkin-recaps-to-requests": LinkWalkinRecapsToRequestsView,
        "fix-ld-orphan-log-rows": FixLdOrphanLogRowsView,
        "setup-total-wireless-checkin": SetupTotalWirelessCheckinView,
        "setup-feel-free-checkin": SetupFeelFreeCheckinView,
        "approve-feel-free-walkup-recaps": ApproveFeelFreeWalkupRecapsView,
        "setup-krispy-krunchy-checkin": SetupKrispyKrunchyCheckinView,
        "setup-g7-entertainment-checkin": SetupG7EntertainmentCheckinView,
        "setup-grubhub-checkin": SetupGrubhubCheckinView,
        "setup-luckin-checkin": SetupLuckinCheckinView,
        "setup-brand-revolution-checkin": SetupBrandRevolutionCheckinView,
        "setup-anthropic-checkin": SetupAnthropicCheckinView,
        "setup-sipli-checkin": SetupSipliCheckinView,
        "setup-breakaway-checkin": SetupBreakawayCheckinView,
        "setup-drink-lyft-checkin": SetupDrinkLyftCheckinView,
        "setup-kalshi-checkin": SetupKalshiCheckinView,
        "setup-pivot-energy-checkin": SetupPivotEnergyCheckinView,
        "setup-dude-wipes-checkin": SetupDudeWipesCheckinView,
        "setup-strength-of-nature-checkin": SetupStrengthOfNatureCheckinView,
        "setup-bastion-buntin-checkin": SetupBastionBuntinCheckinView,
        "setup-brand-group": SetupBrandGroupView,
        "seed-brand-group-demo": SeedBrandGroupDemoView,
        "setup-real-american-beer-workspace": SetupRealAmericanBeerWorkspaceView,
        "setup-fresh-vintage-checkin": SetupFreshVintageCheckinView,
        "backfill-torch-public-form-sheet": BackfillTorchPublicFormSheetView,
        "inspect-tenants": InspectTenantsView,
        "delete-tenant": DeleteTenantView,
        "onboard-torch-products": OnboardTorchProductsView,
        "onboard-mab-products": OnboardMabProductsView,
        "migrate-torch-product-spend": MigrateTorchProductSpendView,
        "rename-torch-onshelf-bucket": RenameTorchOnshelfBucketView,
        "add-torch-competitor-feedback": AddTorchCompetitorFeedbackView,
        "add-torch-dry-demo-fields": AddTorchDryDemoFieldsView,
        "tag-torch-dry-demos": TagTorchDryDemosView,
        "resend-recent-sends": ResendRecentSendsView,
        "exclude-third-party-from-aggregates": ExcludeThirdPartyFromAggregatesView,
        "reclassify-onpremise-to-retail": ReclassifyOnpremiseToRetailView,
        "setup-torch-event-activation": SetupTorchEventActivationView,
        "setup-torch-g7-guerilla-sampling": SetupTorchG7GuerillaSamplingView,
        "setup-torch-execution-types": SetupTorchExecutionTypesView,
        "setup-feel-free-event-activation": SetupFeelFreeEventActivationView,
        "clone-recap-template": CloneRecapTemplateView,
        "attach-fpo-recap-images": AttachFpoRecapImagesView,
        "add-recap-template-fields": AddRecapTemplateFieldsView,
        "export-expense-receipts": ExportExpenseReceiptsView,
        "setup-ld-training": SetupLdTrainingView,
        "setup-ld-retail-checkin": SetupLdRetailCheckinView,
        "setup-tenant-checkin": SetupTenantCheckinView,
        "takedown-tenant-checkin": TakedownTenantCheckinView,
        "add-tenant-user": AddTenantUserView,
        "export-recap-pdf": ExportRecapPdfView,
        "list-checkin-links": ListCheckinLinksView,
        "count-user-events": CountUserEventsView,
        "list-tenant-requests": ListTenantRequestsView,
        "recategorize-recap-files": RecategorizeRecapFilesView,
        "diagnose-torch-sheet": DiagnoseTorchSheetView,
        "reflow-torch-sheet": ReflowTorchSheetView,
        "flatten-torch-sheet": FlattenTorchSheetView,
        "build-torch-combined-tab": BuildTorchCombinedTabView,
        "set-checkin-resources": SetCheckinResourcesView,
        "setup-team-recap-link": SetupTeamRecapLinkView,
        "setup-job-board": SetupJobBoardView,
        "set-tenant-mileage-tracking": SetTenantMileageTrackingView,
        "staff-tenant-events": StaffTenantEventsView,
        "weekly-mileage-report": WeeklyMileageReportView,
        "activation-autopilot": ActivationAutopilotView,
        "recap-data-health": RecapDataHealthView,
        "audit-ba-accounts": AuditBaAccountsView,
        "resend-ba-welcome": ResendBaWelcomeView,
        "resend-recap-approved-since": ResendRecapApprovedSinceView,
        "retext-tenant-events": RetextTenantEventsView,
        "backfill-ld-master-tracker": BackfillLdMasterTrackerView,
        "ld-data-census": LdDataCensusView,
        "export-ld-recaps": ExportLdRecapsView,
        "check-cron-health": CheckCronHealthView,
        "shift-ops-tick": ShiftOpsTickView,
        "inventory-ops-alerts": InventoryOpsAlertsCronView,
        "send-overdue-invoice-reminders": SendOverdueInvoiceRemindersView,
        "generate-faq-proposals": GenerateFaqProposalsView,
        "check-pilot-lifecycle": CheckPilotLifecycleView,
        "sync-event-calendar-schedule": SyncEventCalendarScheduleView,
        "seed-workspace-preview": SeedWorkspacePreviewView,
        "tag-recap-photos-batch": TagRecapPhotosBatchView,
        "ai-batch-overnight": AiBatchOvernightView,
        "reconcile-wingspan-payroll": ReconcileWingspanPayrollView,
    }


@method_decorator(csrf_exempt, name="dispatch")
class InventoryOpsAlertsCronView(View):
    """POST `/internal/cron/inventory-ops-alerts`."""

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        dry_run = (request.GET.get("dry_run") or request.POST.get("dry_run") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        days_ahead = (request.GET.get("days_ahead") or request.POST.get("days_ahead") or "0").strip()
        max_weeks = (request.GET.get("max_weeks") or request.POST.get("max_weeks") or "2.0").strip()
        cmd_args = ["--days-ahead", days_ahead, "--max-weeks", max_weeks]
        if dry_run:
            cmd_args.append("--dry-run")
        out = io.StringIO()
        try:
            with cron_advisory_lock("inventory-ops-alerts", needed=not dry_run) as acquired:
                if not acquired:
                    return locked_answer()
                call_command("send_inventory_ops_alerts", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001
            logger.exception("inventory-ops-alerts cron failed")
            return JsonResponse(
                {"ok": False, "error": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "inventory-ops-alerts"})


# What each step's command prints about the messages it sent.
_SENT_IN_LOG = {
    "ambassador-job-reminders": re.compile(r"total_sent=(\d+)"),
    "send-open-shift-alerts": re.compile(r"open-shift alerts: alerted (\d+)"),
    "shift-sms": re.compile(r"shift sms: sent (\d+)"),
    "send-event-confirmations": re.compile(r"event confirmations: sent (\d+)"),
}


# Google waits 540 seconds for the ten-minute job. A step this far in would run
# past that, so it is left for the next tick, which starts within minutes.
TICK_LAST_START_SECONDS = 480
# Offers to a long list take the longest, and stop after 240 seconds themselves.
TICK_LAST_START_OFFERS_SECONDS = 290


def messages_sent(step: str, answer: dict[str, Any]) -> int:
    """How many messages a shift-ops step says it sent. A number, never a name."""
    if step == "noshow-cascade":
        return int(answer.get("messages_sent") or 0)
    pattern = _SENT_IN_LOG.get(step)
    found = pattern.search(str(answer.get("log") or "")) if pattern else None
    return int(found.group(1)) if found else 0


@method_decorator(csrf_exempt, name="dispatch")
class ShiftOpsTickView(View):
    """POST `/internal/cron/shift-ops-tick`.

    Consolidated 10-minute shift-operations tick that runs the lightweight,
    idempotent shift reminder / alert / clock-sync checks sequentially on a
    single warm Cloud Run worker instead of firing a GitHub Actions workflow
    for each every 10-15 minutes. One tick works at a time.

    Records an individual ``digest.CronRun`` heartbeat for every sub-step so
    System Health and ``check-cron-health`` continue monitoring each job by
    its canonical name, and isolates errors per step so one failure never
    skips subsequent reminders. ``sent`` in the answer counts the messages of
    each step, or null for a step that failed. ``not_started`` names the steps
    there was no time for: they are not recorded as run, so the health check
    tells staff when that keeps happening.
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        raw_dry = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).strip().lower()
        dry_run = raw_dry in ("1", "true", "yes", "on")
        with cron_advisory_lock("shift-ops-tick", needed=not dry_run) as acquired:
            if not acquired:
                return locked_answer()
            return self._run_steps(dry_run)

    def _run_steps(self, dry_run: bool) -> HttpResponse:
        import inspect

        from asgiref.sync import async_to_sync
        from django.db import connections
        from django.http import QueryDict
        from digest.models import record_cron_run
        from staffing.cron import NoShowCascadeCronView
        from timeclock.cron import ClockLinksCronView

        steps: list[tuple[str, type[View], dict[str, str]]] = [
            # Messages about a set hour come before the offers, which can be many.
            ("ambassador-job-reminders", SendAmbassadorJobRemindersView, {}),
            ("shift-sms", SendShiftSmsView, {}),
            ("send-event-confirmations", SendEventConfirmationsView, {}),
            ("noshow-cascade", NoShowCascadeCronView, {}),
            # Sends nothing while the phone app is off. It marks who has not
            # checked in 45 minutes after the start; without the mark a missed
            # shift counts as worked (recaps.tenant_ba_leaderboard).
            ("no-show-alerts", SendNoShowAlertsView, {}),
            ("send-open-shift-alerts", SendOpenShiftAlertsView, {}),
            (
                "clock-links",
                ClockLinksCronView,
                {"action": "sync", "apply": "false" if dry_run else "true"},
            ),
        ]

        def _drop_broken_connections() -> None:
            for conn in connections.all(initialized_only=True):
                if not conn.in_atomic_block:
                    try:
                        if conn.connection is not None and not conn.is_usable():
                            conn.close()
                    except Exception:  # noqa: BLE001
                        conn.close()

        results: dict[str, dict[str, Any]] = {}
        sent: dict[str, int | None] = {}
        failed: list[str] = []
        not_started: list[str] = []
        began = time.monotonic()

        for step_name, view_cls, extra_params in steps:
            last_start = (
                TICK_LAST_START_OFFERS_SECONDS
                if step_name == "send-open-shift-alerts"
                else TICK_LAST_START_SECONDS
            )
            if time.monotonic() - began > last_start:
                logger.warning("shift-ops-tick: no time left for %s", step_name)
                not_started.append(step_name)
                continue
            sub = HttpRequest()
            sub.method = "POST"
            sub.path = f"/internal/cron/{step_name}"
            # The caller's key or signature stays here; the step needs neither.
            mark_checked(sub)
            q = QueryDict(mutable=True)
            if dry_run:
                q["dry_run"] = "true"
            for k, v in extra_params.items():
                q[k] = v
            sub.GET = q
            sub._body = b""  # noqa: SLF001

            # The public answer keeps only plain names, so no hyphens here.
            sent_key = step_name.replace("-", "_")
            sent[sent_key] = None
            ran = not dry_run
            _drop_broken_connections()
            try:
                view_fn: Any = view_cls.as_view()
                if inspect.iscoroutinefunction(view_fn) or getattr(
                    view_fn, "view_is_async", False
                ):
                    resp: Any = async_to_sync(view_fn)(sub)
                else:
                    resp = view_fn(sub)
                status_code = int(getattr(resp, "status_code", 500) or 500)
                if 200 <= status_code < 300:
                    sent[sent_key] = (
                        0 if dry_run else messages_sent(step_name, json.loads(resp.content))
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("shift-ops-tick step %s crashed", step_name)
                status_code = 500
                results[step_name] = {
                    "status": 500,
                    "ok": False,
                    "error": _concise_exc(exc),
                }
                failed.append(step_name)
            else:
                ok = 200 <= status_code < 300
                ran = job_ran(sub, resp)
                results[step_name] = {"status": status_code, "ok": ok}
                if not ok:
                    failed.append(step_name)

            _drop_broken_connections()
            if ran:
                record_cron_run(step_name, status=status_code)

        return JsonResponse(
            {
                "ok": len(failed) == 0,
                "dry_run": dry_run,
                "sent": sent,
                "failed": failed,
                "not_started": not_started,
                "steps": results,
            },
            status=200 if not failed else 500,
        )

    async def post(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "shift-ops-tick"})


@method_decorator(csrf_exempt, name="dispatch")
class SendOverdueInvoiceRemindersView(View):
    """POST `/internal/cron/send-overdue-invoice-reminders`."""

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        import inspect

        raw_dry = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).strip().lower()
        dry_run = raw_dry in ("1", "true", "yes", "on")

        raw_tenant = (
            request.GET.get("tenant_id")
            or request.POST.get("tenant_id")
            or request.GET.get("tenant")
            or request.POST.get("tenant")
            or ""
        ).strip()
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-tenant_id"}, status=400
                )

        raw_limit = (
            request.GET.get("limit") or request.POST.get("limit") or ""
        ).strip()
        limit: int | None = None
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-limit"}, status=400
                )

        with cron_advisory_lock("send-overdue-invoice-reminders") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                from billing.email_service import send_overdue_invoice_reminders

                sig = inspect.signature(send_overdue_invoice_reminders)
                has_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
                kwargs: dict[str, Any] = {}
                if has_var_kw or "dry_run" in sig.parameters:
                    kwargs["dry_run"] = dry_run
                if tenant_id is not None and (has_var_kw or "tenant_id" in sig.parameters):
                    kwargs["tenant_id"] = tenant_id
                if limit is not None and (has_var_kw or "limit" in sig.parameters):
                    kwargs["limit"] = limit
                result = send_overdue_invoice_reminders(**kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.exception("send-overdue-invoice-reminders cron failed")
                return JsonResponse(
                    {"ok": False, "error": _concise_exc(exc)},
                    status=500,
                )

        if isinstance(result, dict):
            return JsonResponse({"ok": True, "dry_run": dry_run, **result})
        return JsonResponse({"ok": True, "dry_run": dry_run, "result": result})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "send-overdue-invoice-reminders"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class GenerateFaqProposalsView(View):
    """POST `/internal/cron/generate-faq-proposals`."""

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw_dry = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).strip().lower()
        dry_run = raw_dry in ("1", "true", "yes", "on")

        raw_tenant = (
            request.GET.get("tenant_id")
            or request.POST.get("tenant_id")
            or request.GET.get("tenant")
            or request.POST.get("tenant")
            or ""
        ).strip()
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-tenant_id"}, status=400
                )

        raw_days = (
            request.GET.get("lookback_days")
            or request.POST.get("lookback_days")
            or ""
        ).strip()
        lookback_days = 14
        if raw_days:
            try:
                lookback_days = int(raw_days)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-lookback_days"}, status=400
                )

        with cron_advisory_lock("generate-faq-proposals") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                from tenants.faq_proposals import generate_faq_proposals_from_ba_questions

                result = generate_faq_proposals_from_ba_questions(
                    dry_run=dry_run,
                    tenant_id=tenant_id,
                    lookback_days=lookback_days,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("generate-faq-proposals cron failed")
                return JsonResponse(
                    {"ok": False, "error": _concise_exc(exc)},
                    status=500,
                )
        return JsonResponse({"ok": True, **result})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "generate-faq-proposals"})


@method_decorator(csrf_exempt, name="dispatch")
class CheckPilotLifecycleView(View):
    """POST `/internal/cron/check-pilot-lifecycle`."""

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw_dry = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).strip().lower()
        dry_run = raw_dry in ("1", "true", "yes", "on")

        raw_tenant = (
            request.GET.get("tenant_id")
            or request.POST.get("tenant_id")
            or request.GET.get("tenant")
            or request.POST.get("tenant")
            or ""
        ).strip()
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-tenant_id"}, status=400
                )

        with cron_advisory_lock("check-pilot-lifecycle") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                from pilot.lifecycle import check_pilot_and_onboarding_lifecycle

                result = check_pilot_and_onboarding_lifecycle(
                    dry_run=dry_run,
                    tenant_id=tenant_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("check-pilot-lifecycle cron failed")
                return JsonResponse(
                    {"ok": False, "error": _concise_exc(exc)},
                    status=500,
                )
        return JsonResponse({"ok": True, **result})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "check-pilot-lifecycle"})


def _collect_admin_digest_exceptions(
    *,
    tenant_id: int | None = None,
    as_of: Any = None,
) -> dict[str, Any]:
    """Fail-open morning digest exception rollup (hours check, receipts, AR, POS)."""
    from datetime import timedelta
    from decimal import Decimal

    from django.conf import settings
    from django.db import connection
    from django.db.models import Count, Sum
    from django.utils import timezone

    today = as_of or timezone.localdate()
    yesterday = today - timedelta(days=1)
    summary: dict[str, Any] = {
        "as_of": today.isoformat(),
        "yesterday": yesterday.isoformat(),
        "hours_check_high": 0,
        "receipt_flags": {
            "enabled": bool(getattr(settings, "RECEIPT_FLAGS_ENABLED", False)),
            "open_total": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
        },
        "overdue_ar": {
            "over_15d_count": 0,
            "over_15d_total": "0.00",
            "over_30d_count": 0,
            "over_30d_total": "0.00",
            "over_60d_count": 0,
            "over_60d_total": "0.00",
        },
        "pos_missing_baseline": 0,
    }

    ensure = getattr(connection, "ensure_connection", None)
    if getattr(ensure, "__name__", "") == "_blocking_wrapper":
        return summary

    # 1. Unreviewed HIGH hours_check flags for yesterday.
    try:
        from hours_check.rules import HIGH as HC_HIGH
        from hours_check.service import run_check_many
        from tenants.models import Tenant

        tids = (
            [int(tenant_id)]
            if tenant_id is not None
            else list(Tenant.active().values_list("id", flat=True)[:50])
        )
        reports = run_check_many(tids, yesterday, yesterday)
        high_count = 0
        for report in reports.values():
            for shift in report.shifts:
                high_count += sum(
                    1
                    for cf in shift.flags
                    if not cf.reviewed and cf.flag.severity == HC_HIGH
                )
        summary["hours_check_high"] = high_count
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("admin digest hours_check rollup skipped", exc_info=True)

    # 2. Open receipt/recap flags (only when RECEIPT_FLAGS_ENABLED is True).
    if summary["receipt_flags"]["enabled"]:
        try:
            from recaps.models import RecapFlag

            rf_qs = RecapFlag.objects.filter(resolved_at__isnull=True)
            if tenant_id is not None:
                rf_qs = rf_qs.filter(tenant_id=int(tenant_id))
            counts = {
                str(row["severity"]): int(row["cnt"] or 0)
                for row in rf_qs.values("severity").annotate(cnt=Count("id"))
            }
            summary["receipt_flags"]["high"] = counts.get(RecapFlag.SEVERITY_HIGH, 0)
            summary["receipt_flags"]["medium"] = counts.get(RecapFlag.SEVERITY_MEDIUM, 0)
            summary["receipt_flags"]["low"] = counts.get(RecapFlag.SEVERITY_LOW, 0)
            summary["receipt_flags"]["open_total"] = sum(counts.values())
        except Exception:  # noqa: BLE001 — fail open
            logger.debug("admin digest receipt_flags rollup skipped", exc_info=True)

    # 3. Overdue AR invoices (>15d / >30d / >60d past due_date).
    try:
        from billing.models import Invoice

        inv_base = Invoice.objects.filter(
            deleted_at__isnull=True,
            status=Invoice.STATUS_SENT,
            due_date__isnull=False,
        )
        if tenant_id is not None:
            inv_base = inv_base.filter(tenant_id=int(tenant_id))
        for days in (15, 30, 60):
            cutoff = today - timedelta(days=days)
            agg = inv_base.filter(due_date__lt=cutoff).aggregate(
                cnt=Count("id"),
                total=Sum("total"),
            )
            summary["overdue_ar"][f"over_{days}d_count"] = int(agg.get("cnt") or 0)
            total_val = Decimal(agg.get("total") or 0).quantize(Decimal("0.01"))
            summary["overdue_ar"][f"over_{days}d_total"] = str(total_val)
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("admin digest overdue AR rollup skipped", exc_info=True)

    # 4. Active POS rows missing baseline_units.
    try:
        from pilot.models import RetailerSalesRow

        pos_qs = RetailerSalesRow.objects.filter(
            sales_import__is_active_version=True,
            baseline_units__isnull=True,
        )
        if tenant_id is not None:
            pos_qs = pos_qs.filter(tenant_id=int(tenant_id))
        summary["pos_missing_baseline"] = int(pos_qs.count())
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("admin digest POS baseline rollup skipped", exc_info=True)

    return summary


def _format_exceptions_block(exceptions: dict[str, Any]) -> str:
    """Format a concise plain-text 'Yesterday's exceptions' summary block."""
    if not isinstance(exceptions, dict):
        return ""
    lines: list[str] = []
    hc = int(exceptions.get("hours_check_high") or 0)
    if hc:
        lines.append(f"- Hours check HIGH flags (unreviewed): {hc}")
    rf = exceptions.get("receipt_flags") or {}
    if rf.get("enabled") and int(rf.get("open_total") or 0):
        lines.append(
            f"- Open receipt flags: {int(rf['open_total'])} "
            f"(high={int(rf.get('high') or 0)}, medium={int(rf.get('medium') or 0)}, low={int(rf.get('low') or 0)})"
        )
    ar = exceptions.get("overdue_ar") or {}
    if int(ar.get("over_15d_count") or 0):
        lines.append(
            f"- Overdue AR: >15d={int(ar.get('over_15d_count') or 0)} (${ar.get('over_15d_total', '0.00')}), "
            f">30d={int(ar.get('over_30d_count') or 0)} (${ar.get('over_30d_total', '0.00')}), "
            f">60d={int(ar.get('over_60d_count') or 0)} (${ar.get('over_60d_total', '0.00')})"
        )
    pos_missing = int(exceptions.get("pos_missing_baseline") or 0)
    if pos_missing:
        lines.append(f"- Active POS rows missing baseline_units: {pos_missing}")
    if not lines:
        return ""
    return "Yesterday's exceptions:\n" + "\n".join(lines)


@method_decorator(csrf_exempt, name="dispatch")
class SendAdminDigestWithExceptionsView(SendAdminDigestView):
    """Wrap ``SendAdminDigestView`` with a fail-open 'Yesterday's exceptions' rollup."""

    def post(self, request: HttpRequest) -> HttpResponse:
        resp = super().post(request)
        if getattr(resp, "status_code", 0) != 200:
            return resp
        try:
            body = json.loads(resp.content.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return resp
        if not isinstance(body, dict) or not body.get("ok"):
            return resp

        raw_tenant = (
            request.GET.get("tenant_id") or request.POST.get("tenant_id") or ""
        ).strip()
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                tenant_id = None
        try:
            exceptions = _collect_admin_digest_exceptions(tenant_id=tenant_id)
            block = _format_exceptions_block(exceptions)
            body["exceptions"] = exceptions
            body["exceptions_summary"] = block
            if block:
                existing_log = str(body.get("log") or "")
                body["log"] = f"{existing_log}\n{block}".strip()
            return JsonResponse(body)
        except Exception:  # noqa: BLE001 — fail open
            logger.debug("admin digest exceptions attachment skipped", exc_info=True)
            return resp


def _parse_cron_bool(request: HttpRequest, name: str, default: bool = False) -> bool:
    raw = (request.GET.get(name) or request.POST.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@method_decorator(csrf_exempt, name="dispatch")
class TagRecapPhotosBatchView(View):
    """POST `/internal/cron/tag-recap-photos-batch` (`submit` & `collect` modes).

    Dry-run by default unless ``apply=true``; persists the active OpenAI
    ``batch_id`` in Django cache via :mod:`utils.batch_jobs`.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        mode = (
            request.GET.get("mode") or request.POST.get("mode") or "submit"
        ).strip().lower()
        if mode not in ("submit", "collect"):
            return JsonResponse(
                {"ok": False, "error": "mode must be 'submit' or 'collect'"},
                status=400,
            )
        apply = _parse_cron_bool(request, "apply", default=False)

        raw_tenant = (
            request.GET.get("tenant_id")
            or request.POST.get("tenant_id")
            or request.GET.get("tenant")
            or request.POST.get("tenant")
            or ""
        ).strip()
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-tenant_id"}, status=400
                )

        def _parse_int(param: str, default: int) -> int | None:
            raw = (request.GET.get(param) or request.POST.get(param) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        max_calls = _parse_int("max_calls", 200)
        max_files = _parse_int("max_files", 200)
        if max_calls is None or max_files is None:
            return JsonResponse(
                {"ok": False, "error": "max_calls/max_files must be integers"},
                status=400,
            )

        explicit_batch_id = (
            request.GET.get("batch_id") or request.POST.get("batch_id") or ""
        ).strip()

        from photo_library import batch_tag
        from utils.batch_jobs import (
            TERMINAL_BATCH_STATUSES,
            clear_active_batch_id,
            get_active_batch_id,
            set_active_batch_id,
        )

        with cron_advisory_lock("tag-recap-photos-batch") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                if mode == "submit":
                    result = batch_tag.submit_photo_tag_batch(
                        tenant_id=tenant_id,
                        max_calls=max_calls,
                        max_files=max_files,
                        apply=apply,
                    )
                    batch_id = str(result.get("batch_id") or "").strip()
                    if apply and batch_id:
                        set_active_batch_id(
                            batch_tag.PHOTO_TAG_BATCH_JOB,
                            batch_id,
                            tenant_id=tenant_id,
                        )
                    return JsonResponse(
                        {"ok": True, "mode": "submit", "apply": apply, **result}
                    )

                batch_id = explicit_batch_id or get_active_batch_id(
                    batch_tag.PHOTO_TAG_BATCH_JOB, tenant_id=tenant_id
                )
                if not batch_id:
                    return JsonResponse(
                        {
                            "ok": True,
                            "mode": "collect",
                            "apply": apply,
                            "dry_run": not apply,
                            "batch_id": "",
                            "status": "no_active_batch",
                        }
                    )
                result = batch_tag.collect_photo_tag_batch(batch_id, apply=apply)
                if apply and str(result.get("status") or "") in TERMINAL_BATCH_STATUSES:
                    clear_active_batch_id(
                        batch_tag.PHOTO_TAG_BATCH_JOB, tenant_id=tenant_id
                    )
                return JsonResponse(
                    {"ok": True, "mode": "collect", "apply": apply, **result}
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("tag-recap-photos-batch cron failed")
                return JsonResponse(
                    {"ok": False, "error": _concise_exc(exc)}, status=500
                )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        from photo_library.batch_tag import PHOTO_TAG_BATCH_JOB
        from utils.batch_jobs import get_active_batch_id

        return JsonResponse(
            {
                "ok": True,
                "endpoint": "tag-recap-photos-batch",
                "active_batch_id": get_active_batch_id(PHOTO_TAG_BATCH_JOB),
            }
        )


def _send_wingspan_reconcile_ops_alert(
    *,
    start_date: str,
    end_date: str,
    result: dict[str, Any],
    drift_rows: list[dict[str, Any]],
) -> bool:
    """Send ops email ONLY when apply=true detects unmatched or amount-drift rows."""
    from html import escape

    from django.conf import settings

    from utils.mailer import Envelope, Mailer

    recipients = list(getattr(settings, "BACKEND_ERROR_ALERT_EMAILS", None) or [])
    if not recipients:
        return False

    unmatched = int(result.get("unmatched_approvals") or 0)
    drift_items = "".join(
        f"<li>{escape(str(r.get('ambassador_email') or ''))} "
        f"({escape(str(r.get('tenant_name') or ''))}): "
        f"expected ${float(r.get('expected_amount') or 0):.2f} vs "
        f"paid ${float(r.get('amount') or 0):.2f} "
        f"(payment {escape(str(r.get('payment_id') or ''))})</li>"
        for r in drift_rows[:25]
    )
    drift_section = (
        f"<p><b>Amount drift rows ({len(drift_rows)}):</b></p><ul>{drift_items}</ul>"
        if drift_rows
        else ""
    )
    html = (
        '<div style="font-family:Helvetica,Arial,sans-serif;color:#111;line-height:1.45">'
        f"<h3>Wingspan payroll reconciliation exceptions ({escape(start_date)} → {escape(end_date)})</h3>"
        f"<p>Checked approvals: <b>{int(result.get('checked_approvals') or 0)}</b> · "
        f"Matched: <b>{int(result.get('matched_count') or 0)}</b> · "
        f"Updated: <b>{int(result.get('updated_count') or 0)}</b> · "
        f"Unmatched: <b>{unmatched}</b></p>"
        f"{drift_section}"
        "</div>"
    )

    class _ReconcileAlertMailer(Mailer):
        def envelope(self) -> Envelope:
            return Envelope(
                subject=(
                    f"Wingspan reconciliation exceptions ({start_date}–{end_date}): "
                    f"{unmatched} unmatched, {len(drift_rows)} amount drift"
                ),
                html=html,
                to_emails=recipients,
            )

    return _ReconcileAlertMailer().send_now() is True


@method_decorator(csrf_exempt, name="dispatch")
class ReconcileWingspanPayrollView(View):
    """POST `/internal/cron/reconcile-wingspan-payroll`.

    Dry-run by default unless ``apply=true``. Emails ops only when
    ``apply=true`` and Wingspan reports unmatched approvals or amount drift.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from datetime import date as _date, timedelta

        from asgiref.sync import async_to_sync
        from django.utils import timezone

        apply = _parse_cron_bool(request, "apply", default=False)
        today = timezone.localdate()

        raw_days = (request.GET.get("days") or request.POST.get("days") or "").strip()
        lookback_days = 30
        if raw_days:
            try:
                lookback_days = max(1, min(180, int(raw_days)))
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-days"}, status=400
                )

        raw_start = (
            request.GET.get("start_date") or request.POST.get("start_date") or ""
        ).strip()
        raw_end = (
            request.GET.get("end_date") or request.POST.get("end_date") or ""
        ).strip()
        try:
            end_d = _date.fromisoformat(raw_end) if raw_end else today
            start_d = (
                _date.fromisoformat(raw_start)
                if raw_start
                else (end_d - timedelta(days=lookback_days))
            )
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "invalid-date-format"}, status=400
            )
        if end_d < start_d:
            return JsonResponse(
                {"ok": False, "error": "end_date-before-start_date"}, status=400
            )

        with cron_advisory_lock("reconcile-wingspan-payroll") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                from events.payroll import reconcile_wingspan_payroll_approvals

                result = async_to_sync(reconcile_wingspan_payroll_approvals)(
                    start_d, end_d, dry_run=not apply
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("reconcile-wingspan-payroll cron failed")
                return JsonResponse(
                    {"ok": False, "error": _concise_exc(exc)}, status=500
                )

        matches = result.get("matches") or []
        drift_rows = [
            m
            for m in matches
            if isinstance(m, dict)
            and abs(float(m.get("amount") or 0) - float(m.get("expected_amount") or 0))
            > 0.01
        ]
        unmatched = int(result.get("unmatched_approvals") or 0)
        alert_sent = False
        if (
            apply
            and result.get("connected")
            and (unmatched > 0 or len(drift_rows) > 0)
        ):
            try:
                alert_sent = _send_wingspan_reconcile_ops_alert(
                    start_date=start_d.isoformat(),
                    end_date=end_d.isoformat(),
                    result=result,
                    drift_rows=drift_rows,
                )
            except Exception:  # noqa: BLE001 — never crash reconciliation cron
                logger.warning(
                    "reconcile-wingspan-payroll ops alert failed", exc_info=True
                )

        return JsonResponse(
            {
                "ok": bool(result.get("success", True)),
                "apply": apply,
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "amount_drift_count": len(drift_rows),
                "ops_alert_sent": alert_sent,
                **result,
            },
            status=200 if result.get("success", True) else 502,
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "reconcile-wingspan-payroll"})


@method_decorator(csrf_exempt, name="dispatch")
class AiBatchOvernightView(View):
    """POST `/internal/cron/ai-batch-overnight` (dry-run by default).

    Delegates to ``recaps.management.commands.run_ai_batch_jobs`` to coordinate
    the four Wave 47 ``utils.batch_jobs`` helpers (``receipts``, ``mentions``,
    ``comments``, ``feedback``). Defaults to ``dry_run=true`` so zero paid
    OpenAI Batch API uploads happen unless callers explicitly pass
    ``dry_run=false``.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from recaps.management.commands.run_ai_batch_jobs import (
            JOB_CHOICES,
            MODE_CHOICES,
            run_ai_batch_jobs,
        )

        def _param(name: str, default: str = "") -> str:
            return (request.GET.get(name) or request.POST.get(name) or default).strip()

        job = _param("job", "all").lower()
        if job not in JOB_CHOICES:
            return JsonResponse(
                {"ok": False, "error": f"job must be one of {list(JOB_CHOICES)}"},
                status=400,
            )
        mode = _param("mode", "submit").lower()
        if mode not in MODE_CHOICES:
            return JsonResponse(
                {"ok": False, "error": f"mode must be one of {list(MODE_CHOICES)}"},
                status=400,
            )
        dry_run = _parse_cron_bool(request, "dry_run", default=True)

        raw_tenant = _param("tenant_id") or _param("tenant")
        tenant_id: int | None = None
        if raw_tenant:
            try:
                tenant_id = int(raw_tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "invalid-tenant_id"}, status=400
                )

        def _parse_int(name: str, default: int) -> int | None:
            raw = _param(name)
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        limit = _parse_int("limit", 100)
        since_days = _parse_int("since_days", 45)
        if limit is None or since_days is None:
            return JsonResponse(
                {"ok": False, "error": "limit/since_days must be integers"},
                status=400,
            )

        with cron_advisory_lock("ai-batch-overnight") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                summary = run_ai_batch_jobs(
                    job=job,
                    mode=mode,
                    apply=not dry_run,
                    limit=limit,
                    tenant_id=tenant_id,
                    since_days=since_days,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("ai-batch-overnight cron failed")
                return JsonResponse(
                    {"ok": False, "error": _concise_exc(exc)}, status=500
                )
        return JsonResponse({"ok": True, **summary})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        from utils.batch_jobs import get_active_batch_id

        jobs = (
            "receipt_reader",
            "consumer_mentions",
            "comment_insights",
            "feedback_themes",
        )
        return JsonResponse(
            {
                "ok": True,
                "endpoint": "ai-batch-overnight",
                "active_batches": {name: get_active_batch_id(name) for name in jobs},
            }
        )



