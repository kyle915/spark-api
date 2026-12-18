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

from contextlib import contextmanager
import io
import json
import logging
import traceback
from typing import Any, Iterator

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections
from django.db.utils import InterfaceError, OperationalError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)


def _concise_exc(exc: BaseException) -> dict[str, str]:
    """Concise, log-safe error detail for a cron command that itself crashed:
    exception type + message + the LAST traceback frame (file:line in func).
    Returned in the JSON response so a re-run surfaces the real cause in the
    GitHub Actions log even without Cloud Run / GCP access. Deliberately does
    NOT include the full traceback or any env/secret."""
    message = " ".join(str(exc).split())
    if len(message) > 500:
        message = message[:497] + "..."
    frame = ""
    tb = exc.__traceback__
    if tb is not None:
        last = traceback.extract_tb(tb)[-1]
        frame = f"{last.filename.split('/')[-1]}:{last.lineno} in {last.name}"
    return {
        "type": type(exc).__name__,
        "message": message,
        "frame": frame,
    }


def _check_secret(request: HttpRequest) -> JsonResponse | None:
    """Return a JsonResponse (401/503) if the request fails secret
    validation; None when the caller may proceed.
    """
    expected = getattr(settings, "INTERNAL_CRON_SECRET", None)
    if not expected:
        # Fail closed if the env var isn't set: better to alert via a
        # 503 than to ship an endpoint that runs jobs for anyone.
        logger.error(
            "INTERNAL_CRON_SECRET is not configured — refusing cron call."
        )
        return JsonResponse(
            {"ok": False, "error": "internal-cron-secret-not-configured"},
            status=503,
        )
    provided = request.headers.get("X-Cron-Secret", "")
    # Constant-time compare to dodge timing-side-channel attacks.
    import hmac as _hmac
    if not _hmac.compare_digest(str(provided), str(expected)):
        return JsonResponse(
            {"ok": False, "error": "unauthorized"}, status=401
        )
    return None


@contextmanager
def cron_advisory_lock(lock_name: str) -> Iterator[bool]:
    """Acquire a non-blocking PostgreSQL session advisory lock for a cron job.

    Uses ``SELECT pg_try_advisory_lock(hashtext(%s))`` and releases via
    ``SELECT pg_advisory_unlock(hashtext(%s))`` in ``finally``. Yields ``True``
    when this worker holds the lock (or when running on non-PostgreSQL backends
    such as local SQLite unit tests, failing open cleanly) and ``False`` when
    another worker already holds it.
    """
    from django.db import connection

    clean_name = f"spark:cron:{(lock_name or '').strip()}"
    if getattr(connection, "vendor", "") != "postgresql":
        yield True
        return

    ensure = getattr(connection, "ensure_connection", None)
    if getattr(ensure, "__name__", "") == "_blocking_wrapper":
        yield True
        return

    acquired = False
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(hashtext(%s))", [clean_name])
            row = cursor.fetchone()
            acquired = bool(row and row[0])
    except Exception:  # noqa: BLE001 — fail open on transient DB errors
        logger.warning(
            "cron_advisory_lock(%s) acquire failed — failing open",
            clean_name,
            exc_info=True,
        )
        yield True
        return

    if not acquired:
        logger.info("cron_advisory_lock(%s) already held — skipping run", clean_name)
        yield False
        return

    try:
        yield True
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", [clean_name])
        except Exception:  # noqa: BLE001 — session drop releases advisory lock anyway
            logger.debug(
                "cron_advisory_lock(%s) unlock failed (session likely closed)",
                clean_name,
                exc_info=True,
            )


@method_decorator(csrf_exempt, name="dispatch")
class SendAdminDigestView(View):
    """POST `/internal/cron/send-admin-digest`.

    Body / query params (all optional):
      - window: "daily" (default) or "weekly"
      - skip_empty: "1" / "true" / "yes" (default ON) — don't email
        "all clear" digests
      - dry_run: "1" / "true" / "yes" — log the plan but don't send
      - tenant_id: int — restrict to a single tenant

    Mirrors the `send_admin_digest` management command's flags so the
    same logic powers both surfaces.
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

        window = (
            request.GET.get("window")
            or request.POST.get("window")
            or "daily"
        )
        if window not in ("daily", "weekly"):
            return JsonResponse(
                {"ok": False, "error": "window must be 'daily' or 'weekly'"},
                status=400,
            )
        # skip_empty defaults ON — scheduled runs that produce nothing
        # interesting shouldn't spam admins with "all clear" emails.
        skip_empty = _bool("skip_empty", default=True)
        dry_run = _bool("dry_run", default=False)
        tenant_id = request.GET.get("tenant_id") or request.POST.get("tenant_id")

        cmd_args: list[str] = ["--window", window]
        if skip_empty:
            cmd_args.append("--skip-empty")
        if dry_run:
            cmd_args.append("--dry-run")
        if tenant_id:
            cmd_args.extend(["--tenant-id", str(tenant_id)])

        # Capture stdout so the response body shows the per-tenant
        # summary the cron caller can pipe into logs.
        out = io.StringIO()
        try:
            call_command("send_admin_digest", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Admin digest cron failed")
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
                "window": window,
                "dry_run": dry_run,
                "skip_empty": skip_empty,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        # GET responds with a benign liveness check (still secret-gated).
        # Useful for confirming the URL is mounted without running the
        # command.
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-admin-digest"})


@method_decorator(csrf_exempt, name="dispatch")
class SendExecutiveSummaryView(View):
    """POST `/internal/cron/send-executive-summary`.

    Same secret-gating + dry_run / skip_empty flags as the daily
    digest endpoint; fires the `send_executive_summary` management
    command. Designed for the weekly GHA cron (Monday morning).

    Body / query params (all optional):
      - days: int (default 7)
      - skip_empty: "1" / "true" / "yes" (default ON)
      - dry_run: "1" / "true" / "yes"
      - tenant_id: int — restrict to a single tenant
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

        try:
            days = int(
                request.GET.get("days") or request.POST.get("days") or 7
            )
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "days must be an integer"}, status=400
            )

        skip_empty = _bool("skip_empty", default=True)
        dry_run = _bool("dry_run", default=False)
        tenant_id = request.GET.get("tenant_id") or request.POST.get(
            "tenant_id"
        )

        cmd_args: list[str] = ["--days", str(days)]
        if skip_empty:
            cmd_args.append("--skip-empty")
        if dry_run:
            cmd_args.append("--dry-run")
        if tenant_id:
            cmd_args.extend(["--tenant-id", str(tenant_id)])

        out = io.StringIO()
        try:
            call_command("send_executive_summary", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Executive summary cron failed")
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
                "days": days,
                "dry_run": dry_run,
                "skip_empty": skip_empty,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-executive-summary"})


@method_decorator(csrf_exempt, name="dispatch")
class SendNewGigDigestView(View):
    """POST `/internal/cron/send-new-gig-digest`.

    Fires the `send_new_gig_digest` command — one digest push per BA of
    the gigs posted in the last N hours that match their preferences.

    Body / query params (all optional):
      - hours: int (default 24) — look-back window
      - dry_run: "1" / "true" / "yes"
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

        try:
            hours = int(
                request.GET.get("hours") or request.POST.get("hours") or 24
            )
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "hours must be an integer"}, status=400
            )

        dry_run = _bool("dry_run", default=False)
        cmd_args: list[str] = ["--hours", str(hours)]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_new_gig_digest", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("New-gig digest cron failed")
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
            {"ok": True, "hours": hours, "dry_run": dry_run, "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-new-gig-digest"})


@method_decorator(csrf_exempt, name="dispatch")
class SendRecapRemindersView(View):
    """POST `/internal/cron/send-recap-reminders`.

    Fires the `send_recap_reminders` command — the aggressive daily sweep
    that re-nudges BAs with outstanding recaps for recently-ended shifts.

    Body / query params (all optional):
      - max_age_days: int (default 7)
      - grace_hours: int (default 2)
      - dry_run: "1" / "true" / "yes"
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

        max_age_days = _int("max_age_days", 7)
        grace_hours = _int("grace_hours", 2)
        if max_age_days is None or grace_hours is None:
            return JsonResponse(
                {"ok": False, "error": "max_age_days/grace_hours must be integers"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = [
            "--max-age-days", str(max_age_days),
            "--grace-hours", str(grace_hours),
        ]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_recap_reminders", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Recap reminders cron failed")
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
                "max_age_days": max_age_days,
                "grace_hours": grace_hours,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-recap-reminders"})


@method_decorator(csrf_exempt, name="dispatch")
class SendPaymentNotificationsView(View):
    """POST `/internal/cron/send-payment-notifications`.

    Fires `notify_payments_sent` — polls Wingspan for newly-sent payments
    and pushes the BA a "you've been paid" notification (deduped).

    Body / query params (all optional):
      - limit: int (default 100) — max payments to pull
      - since_days: int (default 10) — suppress pushes for older dated payments
      - dry_run: "1" / "true" / "yes"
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

        limit = _int("limit", 100)
        since_days = _int("since_days", 10)
        if limit is None or since_days is None:
            return JsonResponse(
                {"ok": False, "error": "limit/since_days must be integers"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = [
            "--limit", str(limit),
            "--since-days", str(since_days),
        ]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("notify_payments_sent", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Payment notifications cron failed")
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
                "limit": limit,
                "since_days": since_days,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "send-payment-notifications"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class SendDocumentExpiryRemindersView(View):
    """POST `/internal/cron/send-document-expiry-reminders`.

    Fires `send_document_expiry_reminders` — pushes each BA a reminder for
    documents expiring within N days, and marks already-expired docs.

    Body / query params (all optional):
      - days: int (default 14) — look-ahead window
      - dry_run: "1" / "true" / "yes"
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

        try:
            days = int(request.GET.get("days") or request.POST.get("days") or 14)
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "days must be an integer"}, status=400
            )
        raw_readiness = (
            request.GET.get("readiness_hours") or request.POST.get("readiness_hours")
        )
        readiness_hours = None
        if raw_readiness not in (None, ""):
            try:
                readiness_hours = int(raw_readiness)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "readiness_hours must be an integer"},
                    status=400,
                )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = ["--days", str(days)]
        if readiness_hours is not None:
            cmd_args.extend(["--readiness-hours", str(readiness_hours)])
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_document_expiry_reminders", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Document expiry reminders cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )

        return JsonResponse(
            {"ok": True, "days": days, "dry_run": dry_run, "log": out.getvalue()}
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-document-expiry-reminders"})


@method_decorator(csrf_exempt, name="dispatch")
class SendScheduledClientReportsView(View):
    """POST `/internal/cron/send-scheduled-client-reports`.

    Fires `send_scheduled_client_reports` — generates each opted-in tenant's
    monthly client performance-report PDF and emails it to that tenant's
    client contacts. Designed for the MONTHLY GHA cron (1st of the month):
    with no args the command reports the prior COMPLETE calendar month, so a
    1st-of-month run covers the month that just ended.

    SAFE — OPT-IN OFF by default. The command only touches tenants with
    `scheduled_report_enabled=True` AND a non-empty recipient list; that flag
    defaults to False, so until Ignite flips a client on, a scheduled run
    emails NOBODY.

    Body / query params (all optional):
      - dry_run: "1" / "true" / "yes" — generate the PDF + log recipients,
        but send NO email.
      - tenant: int — restrict to a single tenant id (does NOT bypass the
        opt-in gate).
      - month: "YYYY-MM" — override the reporting month (default: prior
        complete month).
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

        dry_run = _bool("dry_run", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            try:
                int(tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant must be an integer"},
                    status=400,
                )

        month = request.GET.get("month") or request.POST.get("month")

        # No args -> command defaults to the prior complete month, which is
        # exactly what a 1st-of-month run wants.
        cmd_args: list[str] = []
        if dry_run:
            cmd_args.append("--dry-run")
        if tenant:
            cmd_args.extend(["--tenant", str(tenant)])
        if month:
            cmd_args.extend(["--month", str(month)])

        out = io.StringIO()
        try:
            call_command("send_scheduled_client_reports", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Scheduled client reports cron failed")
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
                "dry_run": dry_run,
                "tenant": tenant,
                "month": month,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "send-scheduled-client-reports"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class RepairApprovedEventStatusView(View):
    """POST `/internal/cron/repair-approved-event-status`.

    Fires the `repair_approved_event_status` backfill — sets internally-
    materialized Events to their tenant's approved EventStatus when the parent
    Request is approved/scheduled but the Event is still stuck on "pending"
    (see events/management/commands/repair_approved_event_status.py). Idempotent
    and transaction-wrapped per tenant.

    This is a MANUAL one-off (triggered from the GitHub Actions UI), not a
    recurring cron — but it reuses the same `X-Cron-Secret` gating as its
    siblings so the trigger needs no command line.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes: the backfill
    runs with `dry_run=True` unless `execute=true` is explicitly passed, so the
    operator always sees the report first and opts in to writes deliberately.

    Body / query params (all optional):
      - execute: "1" / "true" / "yes" — perform the writes. Default OFF →
        the command runs in DRY-RUN with NO DB writes.
      - tenant: tenant slug or numeric id — restrict to a single tenant.
        Default: all tenants.

    The command's full stdout report (incl. the Liquid Death breakdown) is
    captured and returned verbatim in the response under `report`, so the
    caller reads exactly what changed / would change.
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

        # DRY-RUN is the default: only an explicit execute=true writes.
        execute = _bool("execute", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        # tenant may be a slug OR a numeric id (the command resolves either),
        # so we don't reject non-numeric values here — only normalise empty to
        # None so the command falls through to "all tenants".
        tenant = tenant or None

        # Capture the command's stdout so the full report (incl. the Liquid
        # Death breakdown) comes back in the HTTP response.
        out = io.StringIO()
        try:
            call_command(
                "repair_approved_event_status",
                dry_run=(not execute),
                tenant=tenant,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Repair approved event status backfill failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "executed": execute,
                    "tenant": tenant,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "tenant": tenant,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "repair-approved-event-status"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class RepairMissingEventsForApprovedRequestsView(View):
    """POST `/internal/cron/repair-missing-events-for-approved-requests`.

    Fires the `repair_missing_events_for_approved_requests` backfill — CREATES
    the approved Event (+ pending Job) for Requests that are approved/scheduled
    but have NO Event at all (the client auto-approve gap, where the client
    self-serve create-request path approved the request but never materialized
    an Event — so it was invisible to the Missing Recaps query and the recap
    event picker, and no recap could ever be filed). See
    events/management/commands/repair_missing_events_for_approved_requests.py.
    Idempotent and transaction-wrapped per tenant.

    IMPORTANT: run this AFTER the code fix is deployed — it repairs the
    existing backlog; the deployed fix stops new requests from drifting.

    This is a MANUAL one-off (triggered from the GitHub Actions UI), not a
    recurring cron — but it reuses the same `X-Cron-Secret` gating as its
    siblings so the trigger needs no command line.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes: the backfill
    runs with `dry_run=True` unless `execute=true` is explicitly passed, so the
    operator always sees the report first and opts in to writes deliberately.

    Body / query params (all optional):
      - execute: "1" / "true" / "yes" — perform the writes. Default OFF →
        the command runs in DRY-RUN with NO DB writes.
      - tenant: tenant slug or numeric id — restrict to a single tenant.
        Default: all tenants.

    The command's full stdout report (incl. the Liquid Death breakdown) is
    captured and returned verbatim in the response under `report`.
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

        # DRY-RUN is the default: only an explicit execute=true writes. The
        # command opts in to writes via --execute, so we pass execute=<bool>.
        execute = _bool("execute", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        # tenant may be a slug OR a numeric id (the command resolves either),
        # so we don't reject non-numeric values here — only normalise empty to
        # None so the command falls through to "all tenants".
        tenant = tenant or None

        # Capture the command's stdout so the full report (incl. the Liquid
        # Death breakdown) comes back in the HTTP response.
        out = io.StringIO()
        try:
            call_command(
                "repair_missing_events_for_approved_requests",
                execute=execute,
                tenant=tenant,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception(
                "Repair missing events for approved requests backfill failed"
            )
            # Include the exception type + message + last frame so the real
            # cause shows in the trigger's JSON response (and the GitHub
            # Actions log) without needing Cloud Run log access. Per-request
            # failures don't reach here — the command catches those and writes
            # them into `report`; this branch is for the command crashing
            # outright.
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "exception": _concise_exc(exc),
                    "executed": execute,
                    "tenant": tenant,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "tenant": tenant,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {
                "ok": True,
                "endpoint": "repair-missing-events-for-approved-requests",
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class RepairEventDatesView(View):
    """POST `/internal/cron/repair-event-dates`.

    Fires the `repair_event_dates` backfill — copies a derived date
    (start_time → request.date → request.start_time) into ``Event.date`` for
    events created before the date-copy fix (#718) that have ``date IS NULL``
    but ``start_time`` set, so "Event Date" reads correctly off the stored row
    (sheets sync, raw exports, admin). See
    events/management/commands/repair_event_dates.py.

    NOTE: the accompanying code fix already makes the read side fall back, so
    the recap "Event Date" display is fixed on deploy WITHOUT this backfill —
    this endpoint is DATA HYGIENE. Idempotent and transaction-wrapped per
    tenant.

    This is a MANUAL one-off (triggered from the GitHub Actions UI), not a
    recurring cron — but it reuses the same `X-Cron-Secret` gating as its
    siblings so the trigger needs no command line.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes: the backfill
    runs with `dry_run=True` unless `execute=true` is explicitly passed, so the
    operator always sees the report first and opts in to writes deliberately.

    Body / query params (all optional):
      - execute: "1" / "true" / "yes" — perform the writes. Default OFF →
        the command runs in DRY-RUN with NO DB writes.
      - tenant: tenant slug or numeric id — restrict to a single tenant.
        Default: all tenants.

    The command's full stdout report (incl. the per-tenant breakdown) is
    captured and returned verbatim in the response under `report`.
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

        # DRY-RUN is the default: only an explicit execute=true writes.
        execute = _bool("execute", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        tenant = tenant or None

        out = io.StringIO()
        try:
            call_command(
                "repair_event_dates",
                execute=execute,
                tenant=tenant,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Repair event dates backfill failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "exception": _concise_exc(exc),
                    "executed": execute,
                    "tenant": tenant,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "tenant": tenant,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {
                "ok": True,
                "endpoint": "repair-event-dates",
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class BackfillEventCoordinatesView(View):
    """POST `/internal/cron/backfill-event-coordinates`.

    Fires the `backfill_event_coordinates` command — populates
    ``Event.coordinates`` for events with missing coordinates
    (null/empty/[0,0]) by COPYING from the parent ``Request.coordinates`` when
    valid (free, no network) and otherwise GEOCODING ``Event.address`` via the
    keyless Photon API. Needed so the "new gig nearby" distance push (and the
    map pins) work for the existing backlog of coordinate-less events. See
    events/management/commands/backfill_event_coordinates.py. Idempotent and
    per-row savepointed.

    This is a MANUAL one-off (triggered from the GitHub Actions UI), not a
    recurring cron — but it reuses the same `X-Cron-Secret` gating as its
    siblings so the trigger needs no command line.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes: the backfill
    runs with `dry_run=True` unless `execute=true` is explicitly passed, so the
    operator always sees the report (incl. the geocode plan) first and opts in
    to writes deliberately.

    Body / query params (all optional):
      - execute: "1" / "true" / "yes" — perform the writes (and the real
        Photon geocoding). Default OFF → DRY-RUN, no DB writes, no sleeps.
      - tenant: tenant slug or numeric id — restrict to a single tenant.
        Default: all tenants.

    The command's full stdout report (per-tenant breakdown + which rows came
    from the request copy vs geocoding) is captured and returned verbatim
    under `report`.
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

        # DRY-RUN is the default: only an explicit execute=true writes.
        execute = _bool("execute", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        tenant = tenant or None

        out = io.StringIO()
        try:
            call_command(
                "backfill_event_coordinates",
                execute=execute,
                tenant=tenant,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Backfill event coordinates failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "exception": _concise_exc(exc),
                    "executed": execute,
                    "tenant": tenant,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "tenant": tenant,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "backfill-event-coordinates"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class BackfillAmbassadorCoordinatesView(View):
    """POST `/internal/cron/backfill-ambassador-coordinates`.

    Fires the `backfill_ambassador_coordinates` command — geocodes
    ``Ambassador.address`` via the keyless Photon API to populate
    ``Ambassador.coordinates`` for BAs with empty coordinates and an address,
    so the "new gig nearby" distance push can measure how far each BA is. See
    ambassadors/management/commands/backfill_ambassador_coordinates.py.
    Idempotent and per-row savepointed.

    This is a MANUAL one-off (triggered from the GitHub Actions UI), not a
    recurring cron — but it reuses the same `X-Cron-Secret` gating.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes: the backfill
    runs with `dry_run=True` unless `execute=true` is explicitly passed.

    Body / query params (all optional):
      - execute: "1" / "true" / "yes" — perform the writes (and the real
        Photon geocoding). Default OFF → DRY-RUN, no DB writes, no sleeps.
      - tenant: tenant slug or numeric id — restrict to BAs linked to that
        tenant. Default: all ambassadors.

    The command's full stdout report is captured and returned verbatim under
    `report`.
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

        # DRY-RUN is the default: only an explicit execute=true writes.
        execute = _bool("execute", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        tenant = tenant or None

        out = io.StringIO()
        try:
            call_command(
                "backfill_ambassador_coordinates",
                execute=execute,
                tenant=tenant,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Backfill ambassador coordinates failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "exception": _concise_exc(exc),
                    "executed": execute,
                    "tenant": tenant,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "tenant": tenant,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "backfill-ambassador-coordinates"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class BackfillRequestRmmRoutingView(View):
    """POST `/internal/cron/backfill-request-rmm-routing`.

    Fires the `backfill_request_rmm_routing` command — assigns the territory
    RMM (and stamps ``request.state``) for requests created WITHOUT routing
    (the internally-created / "SCHEDULED" rows), so they show a Market in the
    Master Tracker and land in the right RMM's linked-sheet view. Assignment
    only — no territory email. See
    events/management/commands/backfill_request_rmm_routing.py. Idempotent +
    per-row savepointed.

    Manual one-off (triggered from the GitHub Actions UI), reusing the same
    `X-Cron-Secret` gating as the other backfills.

    SAFE — DRY-RUN IS THE DEFAULT. A plain trigger NEVER writes and makes NO
    Sheets calls; it runs with `dry_run=True` unless `execute=true` is passed.

    Query/body params (all optional):
      - execute: "1"/"true"/"yes" — perform the assignments + sheet re-syncs.
        Default OFF → DRY-RUN (counts only).
      - tenant: tenant slug or numeric id — restrict to one tenant. Default:
        all routable tenants (territory-mapped or with a default RMM).
      - limit: max requests to repair per invocation (default 100). Re-run
        until the report says remaining=0.

    The command's full stdout report is returned verbatim under `report`.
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
        tenant = request.GET.get("tenant") or request.POST.get("tenant") or None
        limit_raw = request.GET.get("limit") or request.POST.get("limit")
        limit = None
        if limit_raw:
            try:
                limit = int(limit_raw)
            except (TypeError, ValueError):
                limit = None

        geocode_state = _bool("geocode_state", default=False)
        cmd_kwargs: dict = {
            "execute": execute,
            "tenant": tenant,
            "geocode_state": geocode_state,
        }
        if limit is not None:
            cmd_kwargs["limit"] = limit

        # Manual force path: set an explicit state on a known ID list (for the
        # incomplete rows the parser/geocode can't resolve but a human knows,
        # e.g. "Madison Square Garden" → NY). Both must be present together.
        ids = request.GET.get("ids") or request.POST.get("ids") or None
        force_state = (
            request.GET.get("force_state") or request.POST.get("force_state") or None
        )
        if ids:
            cmd_kwargs["ids"] = ids
        if force_state:
            cmd_kwargs["force_state"] = force_state

        out = io.StringIO()
        try:
            call_command("backfill_request_rmm_routing", stdout=out, **cmd_kwargs)
        except Exception as exc:  # noqa: BLE001 — surface any error to caller
            logger.exception("Backfill request RMM routing failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "exception": _concise_exc(exc),
                    "executed": execute,
                    "tenant": tenant,
                    "report": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse(
            {
                "executed": execute,
                "tenant": tenant,
                "report": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse(
            {"ok": True, "endpoint": "backfill-request-rmm-routing"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class RepairRequestActivationTimeView(View):
    """POST `/internal/cron/repair-request-activation-time`.

    Fixes ONE request's mis-captured activation time (e.g. an AM/PM mix-up
    stored as 3:00 AM instead of 3:00 PM) by setting its LOCAL start/end and
    storing the correct UTC. See
    events/management/commands/repair_request_activation_time.py.

    DRY-RUN IS THE DEFAULT — a plain trigger writes nothing. Required query
    params: `request` (id), `start_local` + `end_local` (24h HH:MM). Pass
    `execute=true` to apply. X-Cron-Secret gated like the other ops endpoints.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _q(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name) or None

        execute = (_q("execute") or "").lower() in ("1", "true", "yes", "on")
        req_id = _q("request")
        start_local = _q("start_local")
        end_local = _q("end_local")
        if not (req_id and start_local and end_local):
            return JsonResponse(
                {"ok": False, "error": "request, start_local and end_local are required."},
                status=400,
            )

        out = io.StringIO()
        try:
            call_command(
                "repair_request_activation_time",
                request=int(req_id),
                start_local=start_local,
                end_local=end_local,
                execute=execute,
                stdout=out,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Repair request activation time failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "exception": _concise_exc(exc),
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
        return JsonResponse(
            {"ok": True, "endpoint": "repair-request-activation-time"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class SendActivationRemindersView(View):
    """POST `/internal/cron/activation-reminders`.

    Fires the `send_activation_reminders` command — pushes the per-shift
    "your shift starts soon" activation reminder to every BA with an
    approved shift starting in the next N minutes (once per shift, deduped
    via AmbassadorEvent.activation_reminder_sent_at).

    Replaces the dead django-rq scheduled reminder (no rqscheduler in prod).
    Designed for a frequent GHA cron (every ~10 min). The push is sent
    INLINE in the web process — no worker needed.

    Body / query params (all optional):
      - lead_minutes: int (default 25) — remind shifts starting within this
        many minutes. Wider than the old 15-min lead so a */10 cron + GHA
        jitter still catches every shift exactly once.
      - dry_run: "1" / "true" / "yes" — log who would be reminded, send
        nothing, stamp nothing.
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

        lead_minutes = _int("lead_minutes", 25)
        if lead_minutes is None:
            return JsonResponse(
                {"ok": False, "error": "lead_minutes must be an integer"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = ["--lead-minutes", str(lead_minutes)]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_activation_reminders", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Activation reminders cron failed")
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
                "lead_minutes": lead_minutes,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "activation-reminders"})


@method_decorator(csrf_exempt, name="dispatch")
class SendPreShiftChecklistsView(View):
    """POST `/internal/cron/pre-shift-checklists`.

    Fires the `send_pre_shift_checklists` command — pushes the per-shift
    "pre-shift checklist" reminder (~2h before start) to every BA with an
    approved shift starting in the next N minutes (once per shift, deduped
    via AmbassadorEvent.pre_shift_checklist_sent_at).

    Replaces the dead django-rq scheduled checklist (no rqscheduler in prod).
    Designed for a frequent GHA cron (every ~10 min). The push is sent
    INLINE in the web process — no worker needed.

    Body / query params (all optional):
      - lead_minutes: int (default 120) — send the checklist for shifts
        starting within this many minutes (the ~2h pre-shift lead). The
        dedup stamp keeps it to one send per shift.
      - dry_run: "1" / "true" / "yes" — log who would get a checklist, send
        nothing, stamp nothing.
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

        lead_minutes = _int("lead_minutes", 120)
        if lead_minutes is None:
            return JsonResponse(
                {"ok": False, "error": "lead_minutes must be an integer"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = ["--lead-minutes", str(lead_minutes)]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_pre_shift_checklists", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Pre-shift checklists cron failed")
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
                "lead_minutes": lead_minutes,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "pre-shift-checklists"})


@method_decorator(csrf_exempt, name="dispatch")
class SendAmbassadorJobRemindersView(View):
    """POST `/internal/cron/ambassador-job-reminders`.

    Fires `send_ambassador_job_reminders` — the four per-shift BA reminders
    (24h / 3h / 15-min-before / 15-min-after-end), deduped via the
    AmbassadorJob.reminder_*_sent_at columns. Replaces the dead django-rq
    scheduled reminders (no rqscheduler in prod); sends INLINE, no worker
    needed. Meant for a frequent GHA cron (~every 10 min).

    Params (optional):
      - dry_run: "1"/"true"/"yes" — report per-reminder counts, send nothing.
      - end_lookback_minutes: int (default 120) — the after-end reminder only
        fires for shifts that ended within this window (first-run/gap safety).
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

        dry_run = _bool("dry_run", default=False)
        end_lookback = _int("end_lookback_minutes", 120)
        if end_lookback is None:
            return JsonResponse(
                {"ok": False, "error": "end_lookback_minutes must be an integer"},
                status=400,
            )

        cmd_args: list[str] = ["--end-lookback-minutes", str(end_lookback)]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_ambassador_job_reminders", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Ambassador job reminders cron failed")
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
        return JsonResponse(
            {"ok": True, "endpoint": "ambassador-job-reminders"}
        )


@method_decorator(csrf_exempt, name="dispatch")
class SendRecapNudgesView(View):
    """POST `/internal/cron/recap-nudges`.

    Fires the `send_recap_nudges` command — the single, timely per-shift
    "don't forget your recap" nudge for every BA whose approved shift ended
    a few hours ago with no recap on file (once per shift, deduped via
    AmbassadorEvent.recap_nudge_sent_at).

    Replaces the dead django-rq scheduled nudge (no rqscheduler in prod).
    COMPLEMENTS the daily recap-reminders sweep — this is the timely
    once-per-shift ping, the sweep is the escalating daily hammer; the
    dedup stamp guarantees this fires at most once per shift. The push is
    sent INLINE in the web process — no worker needed. Designed for an
    hourly GHA cron.

    Body / query params (all optional):
      - grace_hours: int (default 1) — don't nudge until this many hours
        after the shift ends.
      - max_age_hours: int (default 24) — stop the timely nudge once a shift
        is older than this (the daily sweep takes over).
      - dry_run: "1" / "true" / "yes" — log who would be nudged, send
        nothing, stamp nothing.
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

        grace_hours = _int("grace_hours", 1)
        max_age_hours = _int("max_age_hours", 24)
        if grace_hours is None or max_age_hours is None:
            return JsonResponse(
                {"ok": False, "error": "grace_hours/max_age_hours must be integers"},
                status=400,
            )
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = [
            "--grace-hours", str(grace_hours),
            "--max-age-hours", str(max_age_hours),
        ]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("send_recap_nudges", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Recap nudges cron failed")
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
                "grace_hours": grace_hours,
                "max_age_hours": max_age_hours,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "recap-nudges"})


@method_decorator(csrf_exempt, name="dispatch")
class SendWalkupDraftRemindersView(View):
    """POST `/internal/cron/walkup-draft-reminders`.

    Fires `send_walkup_draft_reminders` — one email per unsubmitted
    walk-up recap draft from a finished shift, deduped via
    `WalkupRecapDraft.reminder_sent_at`. Hourly GHA cron.

    Params: grace_hours (default 3), max_age_hours (default 168),
    dry_run ("1"/"true"/"yes").
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        def _int(name: str, default: int) -> int | None:
            raw = request.GET.get(name) or request.POST.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                return None

        grace_hours = _int("grace_hours", 3)
        max_age_hours = _int("max_age_hours", 168)
        if grace_hours is None or max_age_hours is None:
            return JsonResponse(
                {"ok": False, "error": "grace_hours/max_age_hours must be integers"},
                status=400,
            )
        dry_run = (request.GET.get("dry_run") or request.POST.get("dry_run") or "").lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        cmd_args: list[str] = [
            "--grace-hours",
            str(grace_hours),
            "--max-age-hours",
            str(max_age_hours),
        ]
        if dry_run:
            cmd_args.append("--dry-run")
        out = io.StringIO()
        with cron_advisory_lock("walkup-draft-reminders") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("send_walkup_draft_reminders", *cmd_args, stdout=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Walk-up draft reminders cron failed")
                return JsonResponse(
                    {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                    status=500,
                )
        return JsonResponse(
            {
                "ok": True,
                "grace_hours": grace_hours,
                "max_age_hours": max_age_hours,
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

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
        return JsonResponse({"ok": True, "endpoint": "walkup-draft-reminders"})


@method_decorator(csrf_exempt, name="dispatch")
class SendOpenShiftAlertsView(View):
    """POST `/internal/cron/send-open-shift-alerts`.

    Fires `send_open_shift_alerts` — pushes eligible BAs when a shift is
    dropped (an OpenShift opens up). Runs off-request because there's no RQ
    worker in prod and the fan-out shouldn't block the drop mutation; each
    OpenShift is alerted exactly once (deduped via `notified_at`).

    Body / query params (all optional):
      - radius_miles: float (proximity gate when the event has coordinates)
      - max_per_shift: int (cap the per-shift fan-out)
      - dry_run: "1" / "true" / "yes" — log who'd be alerted, send nothing
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        cmd_args: list[str] = []
        radius = request.GET.get("radius_miles") or request.POST.get("radius_miles")
        if radius:
            cmd_args += ["--radius-miles", str(radius)]
        max_per = request.GET.get("max_per_shift") or request.POST.get(
            "max_per_shift"
        )
        if max_per:
            cmd_args += ["--max-per-shift", str(max_per)]
        dry_run = _bool("dry_run", default=False)
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            close_old_connections()
            try:
                call_command("send_open_shift_alerts", *cmd_args, stdout=out)
            except (OperationalError, InterfaceError) as db_exc:
                # Transient Cloud SQL / Auth Proxy drop during connect or an
                # idle recycled connection. One reconnect is enough; the GHA
                # workflow also retries the HTTP call for longer outages.
                logger.warning(
                    "Open-shift alerts hit DB disconnect (%s); retrying once",
                    db_exc,
                )
                close_old_connections()
                out = io.StringIO()
                call_command("send_open_shift_alerts", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Open-shift alerts cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )

        return JsonResponse({"ok": True, "dry_run": dry_run, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-open-shift-alerts"})


@method_decorator(csrf_exempt, name="dispatch")
class SendClientWeeklyDigestView(View):
    """POST `/internal/cron/send-client-weekly-digest`.

    Fires `send_client_weekly_digest` — builds each opted-in tenant's weekly
    rollup (this week at a glance / coming up / needs your approval) and emails
    it to that tenant's client contacts. Designed for a WEEKLY GHA cron
    (Monday AM): the command's trailing window is the last 7 days and the
    look-ahead is the next 7 days.

    SAFE — OPT-IN OFF by default. Reuses the SAME gate as the monthly report:
    only tenants with `scheduled_report_enabled=True` AND recipients get email,
    and that flag defaults to False — so a scheduled run emails NOBODY until
    Ignite flips a client on. Quiet weeks are skipped unless `force`.

    Body / query params (all optional):
      - dry_run: "1" / "true" / "yes" — build the digest + log recipients,
        but send NO email.
      - tenant: int — restrict to a single tenant id (does NOT bypass opt-in).
      - force: "1" / "true" / "yes" — send even if the week is quiet.
      - only_email: catch-up resend to ONE address already on the tenant's
        digest list. Requires tenant. Dry-run unless dry_run=false is passed.
      - as_of: ISO datetime the digest window ends at (match a past Monday).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        only_email = (request.GET.get("only_email") or request.POST.get("only_email") or "").strip()
        as_of = (request.GET.get("as_of") or request.POST.get("as_of") or "").strip()
        dry_run = _bool("dry_run", default=bool(only_email))
        force = _bool("force", default=False)

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            try:
                int(tenant)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "tenant must be an integer"},
                    status=400,
                )

        cmd_args: list[str] = []
        if dry_run:
            cmd_args.append("--dry-run")
        if force:
            cmd_args.append("--force")
        if tenant:
            cmd_args.extend(["--tenant", str(tenant)])
        if only_email:
            if not tenant:
                return JsonResponse(
                    {"ok": False, "error": "only_email requires tenant"},
                    status=400,
                )
            cmd_args.extend(["--only-email", only_email])
        if as_of:
            cmd_args.extend(["--as-of", as_of])

        out = io.StringIO()
        try:
            call_command("send_client_weekly_digest", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Client weekly digest cron failed")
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
                "dry_run": dry_run,
                "force": force,
                "tenant": tenant,
                "only_email": only_email or None,
                "as_of": as_of or None,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "send-client-weekly-digest"})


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

        try:
            if period == "week" and not week_start and lookback_weeks > 1:
                summary = catch_up_week_drafts(
                    lookback_weeks=lookback_weeks,
                    tenant_id=tenant_id,
                    apply=not dry_run,
                )
            else:
                summary = generate_week_drafts(
                    bounds[0],
                    bounds[1],
                    tenant_id=tenant_id,
                    apply=not dry_run,
                    period=period,
                )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Weekly client summaries cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc)},
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "endpoint": "generate-weekly-client-summaries",
                "dry_run": dry_run,
                **summary,
            }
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
        try:
            summary = generate_all(tenant_id=tenant_id, apply=not dry_run)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Brand insights cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc)},
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "endpoint": "generate-brand-insights",
                "dry_run": dry_run,
                **summary,
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class BackfillGirlBeerReceiptsView(View):
    """POST `/internal/cron/backfill-girlbeer-receipts`.

    Fires `backfill_girlbeer_receipts`. Girl Beer was onboarded WITHOUT its
    own FileRecapCategory rows, so receipt uploads (positional sentinel "2")
    fell through to a foreign/global PK-2 "Table setup" — a cross-tenant leak
    (the #765 bug ran deeper than a keyword match could fix). This command
    does the real fix in two safe steps: (1) SEED Girl Beer's own default
    categories ("Sampling photos", "Table setup", "Receipts") so NEW uploads
    resolve correctly, and (2) BACKFILL the existing mis-filed receipts —
    Girl Beer recap files (scoped by the file's RECAP tenant, to catch the
    foreign-category leak) currently in a `source`-named category are moved to
    the tenant's `target` ("Receipts"). RECATEGORIZE + SEED only: never
    deletes a file or moves a blob. Idempotent. One-off manual backfill.

    SAFE — DRY-RUN by default. Only an explicit `execute=true` writes (seeds +
    moves). Without it, the endpoint reports what it WOULD seed and move.

    Body / query params (all optional):
      - execute: "1"/"true"/"yes" — perform the writes (default OFF → dry-run).
      - tenant_slug: default "girl-beer".
      - source: source category name to drain, default "Table setup".
      - target: target category name, default "Receipts".
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        def _str(name: str):
            return request.GET.get(name) or request.POST.get(name) or None

        execute = _bool("execute", default=False)
        tenant_slug = _str("tenant_slug") or "girl-beer"
        source = _str("source") or "Table setup"
        target = _str("target")

        kwargs = {
            "execute": execute,
            "tenant_slug": tenant_slug,
            "source": source,
        }
        if target is not None:
            kwargs["target"] = target

        out = io.StringIO()
        try:
            call_command("backfill_girlbeer_receipts", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Girl Beer receipt backfill cron failed")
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
                "executed": execute,
                "tenant_slug": tenant_slug,
                "source": source,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "backfill-girlbeer-receipts"})


@method_decorator(csrf_exempt, name="dispatch")
class AuditTenantOnboardingView(View):
    """POST `/internal/cron/audit-tenant-onboarding`.

    Fires `audit_tenant_onboarding` — reports, for every tenant: missing
    onboarding seeds (file categories, event/request types + statuses, rate
    types, types of good), recap files sitting in ANOTHER tenant's category
    (the Girl Beer cross-tenant leak), and duplicate global skills.

    READ-ONLY by default. Optional writes (each ALSO requires `execute=true`):
      - seed_file_categories: seed default file categories for tenants with
        NONE (additive only).
      - seed_defaults: same, plus rate types / types of good for tenants with
        zero of those (additive only).
      - rehome_foreign_files: move each cross-tenant recap file to the OWNER
        tenant's same-NAME category (created if missing) — the category name
        the UI groups by is preserved exactly; never deletes anything.

    Body / query params (all optional):
      - seed_file_categories / seed_defaults / rehome_foreign_files /
        execute: "1"/"true"/"yes" (all default OFF).
      - notify: "1"/"true"/"yes" — email the Ignite team when the audit finds
        a regression (seed gaps or cross-tenant files). Quiet runs send
        nothing. Used by the weekly scheduled run.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        execute = _bool("execute", default=False)
        seed_file_categories = _bool("seed_file_categories", default=False)
        seed_defaults = _bool("seed_defaults", default=False)
        rehome_foreign_files = _bool("rehome_foreign_files", default=False)
        notify = _bool("notify", default=False)

        out = io.StringIO()
        try:
            call_command(
                "audit_tenant_onboarding",
                stdout=out,
                execute=execute,
                seed_file_categories=seed_file_categories,
                seed_defaults=seed_defaults,
                rehome_foreign_files=rehome_foreign_files,
                notify=notify,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Tenant onboarding audit cron failed")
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
                "executed": execute,
                "seed_file_categories": seed_file_categories,
                "seed_defaults": seed_defaults,
                "rehome_foreign_files": rehome_foreign_files,
                "notify": notify,
                "log": out.getvalue(),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "audit-tenant-onboarding"})


@method_decorator(csrf_exempt, name="dispatch")
class AuditRecapProductOptionsView(View):
    """POST `/internal/cron/audit-recap-product-options`.

    READ-ONLY. For every tenant, compares each recap template's
    product-choice fields (Products Sampled & aliases, or any choice field
    whose options are catalog products) against the tenant's own Product
    names and lists mismatches — especially options that are ANOTHER
    tenant's products (the CoHo Imports clone that kept Mark Anthony's Long
    Drink SKUs). Never writes; there is no execute flag.

    Query / body params (all optional):
      - tenant_slug: exact slug to audit one tenant.
      - include_ok: "1"/"true" — also list product fields with no issues.
      - include_archived: "1"/"true" — include [ARCHIVED] tenants.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str) -> bool:
            return _param(name).lower() in ("1", "true", "yes", "on")

        from recaps.product_options_audit import (
            audit_product_choice_options,
            format_report,
        )

        include_ok = _bool("include_ok")
        try:
            result = audit_product_choice_options(
                tenant_slug=_param("tenant_slug") or None,
                include_archived=_bool("include_archived"),
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Recap product-options audit failed")
            return JsonResponse(
                {"ok": False, "error": "audit-failed", "detail": str(exc)}, status=500
            )
        fields = [r for r in result["fields"] if include_ok or r["issues"]]
        return JsonResponse(
            {
                "ok": True,
                "read_only": True,
                "summary": result["summary"],
                "fields": fields,
                "log": format_report(result, include_ok=include_ok),
            }
        )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "audit-recap-product-options"})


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
class AuditIgniteDomainAccountsView(View):
    """POST/GET `/internal/cron/audit-ignite-domain-accounts`.

    READ-ONLY report (``audit_ignite_domain_accounts``): every Ignite-domain
    account with role / verified / created / last login / memberships and
    whether it had admin before vs after the domain-trust fix; spark-admin or
    staff accounts on other domains (email domain only); every spark_mcp
    connection with its tool-call count. Writes nothing.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        from tenants.ignite_domain_audit import build_ignite_domain_audit

        try:
            cap = int(request.GET.get("cap") or request.POST.get("cap") or 500)
        except ValueError:
            cap = 500
        cap = max(1, min(cap, 5000))
        try:
            payload = build_ignite_domain_audit(cap=cap)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_ignite_domain_accounts failed")
            return JsonResponse(
                {"ok": False, "error": "audit-failed", "detail": str(exc)}, status=500
            )
        return JsonResponse({"ok": True, "read_only": True, **payload})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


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
class AuditTenantConsumersView(View):
    """GET/POST `/internal/cron/audit-tenant-consumers`.

    READ-ONLY per-recap "consumers sampled" breakdown for ONE tenant — explains
    the dashboard's "Consumers reached" total: which recaps contribute, and
    whether any event has BOTH a legacy + custom recap (double-counting). Fires
    the `audit_tenant_consumers` command; the response `log` is the table.

    Query params:
      - tenant: id / request-url-name / name (required)
      - year: int (optional; default current calendar year)
      - all_time: "1"/"true"/"yes" — ignore the year window
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if not tenant:
            return JsonResponse(
                {"ok": False, "error": "tenant-required (id / name / url-name)"},
                status=400,
            )
        raw = (
            request.GET.get("all_time") or request.POST.get("all_time") or ""
        ).lower()
        kwargs: dict = {
            "tenant": str(tenant),
            "all_time": raw in ("1", "true", "yes", "on"),
        }
        year = request.GET.get("year") or request.POST.get("year")
        if year:
            try:
                kwargs["year"] = int(year)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "year-must-be-int"}, status=400
                )

        out = io.StringIO()
        try:
            call_command("audit_tenant_consumers", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Tenant consumers audit cron failed")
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
            {"ok": True, "tenant": str(tenant), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AuditTenantAccountSpendView(View):
    """GET/POST `/internal/cron/audit-tenant-account-spend`.

    READ-ONLY per-recap account / product-spend breakdown for ONE tenant —
    sums the dollar amount logged on each recap as account/corporate-card spend
    (custom "Account/Amount/Product Spend" fields + legacy
    ``Recap.account_spend_amount``) and prints a money-ish field census so the
    true "product spend" field is visible before anyone trusts the total. Fires
    the `audit_tenant_account_spend` command; the response `log` is the table.

    Query params:
      - tenant: id / request-url-name / name (required)
      - year: int (optional; default = all-time / every recap ever)
      - all_time: "1"/"true"/"yes" — explicit all-time (also the default)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if not tenant:
            return JsonResponse(
                {"ok": False, "error": "tenant-required (id / name / url-name)"},
                status=400,
            )
        raw = (
            request.GET.get("all_time") or request.POST.get("all_time") or ""
        ).lower()
        kwargs: dict = {
            "tenant": str(tenant),
            "all_time": raw in ("1", "true", "yes", "on"),
        }
        year = request.GET.get("year") or request.POST.get("year")
        if year:
            try:
                kwargs["year"] = int(year)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "year-must-be-int"}, status=400
                )

        out = io.StringIO()
        try:
            call_command("audit_tenant_account_spend", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Tenant account-spend audit cron failed")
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
            {"ok": True, "tenant": str(tenant), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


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
            return JsonResponse(
                {"ok": True, "report": report, "reconciled": reconciled_summary, "flags": flag_report}
            )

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
            return JsonResponse({"ok": True, "report": report})

    async def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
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
class DumpTenantReceiptsView(View):
    """GET/POST `/internal/cron/dump-tenant-receipts`.

    READ-ONLY companion to `audit-tenant-account-spend`: for ONE tenant, dumps
    each recap's product-spend amount PLUS every attached file with a SIGNED GCS
    download URL, so the receipt images backing the spend can actually be pulled
    down and handed to a client. HEIC receipts resolve to their converted JPG.
    Fires the `dump_tenant_receipts` command; the parsed `JSON_RESULT` line is
    returned as `report` (the human table stays in `log`).

    The signed URLs are time-boxed (`expire_minutes`, default 720 = 12h) and the
    body carries one URL per file — treat the response as sensitive and
    short-lived.

    Query params:
      - tenant: id / request-url-name / name (required)
      - expire_minutes: int (optional, default 720)
      - spend_only: "1"/"true"/"yes" — only recaps carrying a spend amount
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if not tenant:
            return JsonResponse(
                {"ok": False, "error": "tenant-required (id / name / url-name)"},
                status=400,
            )
        kwargs: dict = {"tenant": str(tenant)}
        raw = (
            request.GET.get("spend_only") or request.POST.get("spend_only") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["spend_only"] = True
        exp = request.GET.get("expire_minutes") or request.POST.get("expire_minutes")
        if exp:
            try:
                kwargs["expire_minutes"] = int(exp)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "expire_minutes-must-be-int"}, status=400
                )

        out = io.StringIO()
        try:
            call_command("dump_tenant_receipts", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("Tenant receipts dump cron failed")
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
                except Exception:  # noqa: BLE001 — keep the log even if parse fails
                    report = None
                break
        return JsonResponse(
            {"ok": True, "tenant": str(tenant), "report": report, "log": log}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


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


@method_decorator(csrf_exempt, name="dispatch")
class SeedBrewDrRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-brew-dr-recap-template`.

    Builds/reconciles Brew Dr. Kombucha's LD-mirrored **Retail Sampling** and
    **Event Activation** recap templates (brand-swapped LD questions; Products
    Sampled from the Product catalog; feedback placeholders). Archives a
    franken retail form when needed. Fires ``seed_brew_dr_recap_template``.
    DRY-RUN unless apply=true; the response ``report`` is the command's full
    stdout.

    Params (query or POST, all optional):
      - tenant: exact slug preferred (default "brew-dr-kombucha";
        never rely on loose "brew" — it also matches drekker-brewing)
      - template_name: only seed programs whose template name matches
      - event_type: only seed programs whose event type matches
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
            "tenant": _param("tenant") or "brew-dr-kombucha",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            call_command("seed_brew_dr_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_brew_dr_recap_template cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupBrewDrCheckinView(View):
    """GET/POST `/internal/cron/setup-brew-dr-checkin`.

    Makes Brew Dr. Kombucha's standing ``BD-`` link serve **Retail Sampling**
    and **Event Activation** (same picker as Liquid Death): selectable event
    types + per-program photo buckets. Recap templates are seeded separately
    by ``seed-brew-dr-recap-template``. Retail is the pinned default. Mints a
    ``BD-`` code only when the tenant has none yet.

    Idempotent: an existing checkin_code is left alone (rotating it breaks
    every copy already shared, e.g. BD-AQRACD).

    Params: tenant (default "brew"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_brew_dr_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-brew-dr-checkin cron failed")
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
class SeedDrekkerRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-drekker-recap-template`.

    Builds/reconciles Drekker Brewing's LD-mirrored **Retail Sampling** recap
    template (Drekker brand copy; Products Sampled from the live Product
    catalog). Fires ``seed_drekker_recap_template``. DRY-RUN unless apply=true.

    Params: tenant (default "drekker"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "drekker",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            call_command("seed_drekker_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_drekker_recap_template cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupDrekkerCheckinView(View):
    """GET/POST `/internal/cron/setup-drekker-checkin`.

    Makes Drekker Brewing's standing ``DR-`` link serve **Retail Sampling**
    (LD retail photo buckets). Recap template is seeded separately by
    ``seed-drekker-recap-template``. Mints a ``DR-`` code only when the tenant
    has none yet (never remints).

    Params: tenant (default "drekker"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_drekker_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-drekker-checkin cron failed")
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
class OnboardDrekkerProductsView(View):
    """GET/POST `/internal/cron/onboard-drekker-products`.

    Seeds Drekker Brewing's Product catalog (Beer / Seltzer + 8 SKUs).
    Idempotent. DRY-RUN unless apply=true.

    Params: owner_email (required), tenant, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        owner = (_param("owner_email") or _param("owner-email") or "").strip()
        if not owner:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "missing-owner-email",
                    "detail": "Pass owner_email=kyle@igniteproductions.co",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "owner_email": owner,
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))

        out = io.StringIO()
        try:
            call_command("onboard_drekker_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-drekker-products cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardBrewDrProductsView(View):
    """GET/POST `/internal/cron/onboard-brew-dr-products`.

    Seeds Brew Dr. Kombucha's Product catalog (Brew Dr Kombucha Iced Tea +
    6 SKUs), renames a leftover Kombucha type, retires the old can names,
    refreshes Products Sampled options, and relabels stored SKU prefixes.
    DRY-RUN unless apply=true.

    Params: owner_email (required), tenant, apply, skip_migrate.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        owner = (_param("owner_email") or _param("owner-email") or "").strip()
        if not owner:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "missing-owner-email",
                    "detail": "Pass owner_email=kyle@igniteproductions.co",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        skip_raw = (_param("skip_migrate") or "").lower()
        kwargs: dict = {
            "owner_email": owner,
            "apply": apply_raw in ("1", "true", "yes", "on"),
            "skip_migrate": skip_raw in ("1", "true", "yes", "on"),
        }
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))

        out = io.StringIO()
        try:
            call_command("onboard_brew_dr_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-brew-dr-products cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedDaouRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-daou-recap-template`.

    Builds/reconciles Treasury Wine Estates / DAOU **Event Activation** recap
    template (LD Event Activation questions with DAOU brand copy; Products
    Sampled from the live Product catalog). Fires ``seed_daou_recap_template``.
    DRY-RUN unless apply=true.

    Params: tenant (default "treasury"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "treasury",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            call_command("seed_daou_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_daou_recap_template cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupDaouCheckinView(View):
    """GET/POST `/internal/cron/setup-daou-checkin`.

    Makes Treasury Wine Estates / DAOU standing ``DAOU-`` link serve **Event
    Activation** (LD activation photo buckets). Recap template is seeded
    separately by ``seed-daou-recap-template``. Mints a ``DAOU-`` code only
    when the tenant has none yet (never remints).

    Params: tenant (default "treasury"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_daou_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-daou-checkin cron failed")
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
class OnboardDaouProductsView(View):
    """GET/POST `/internal/cron/onboard-daou-products`.

    Seeds Treasury Wine Estates / DAOU Discovery Product catalog (4 SKUs).
    Optionally creates the tenant when create_tenant=true. Idempotent.
    DRY-RUN unless apply=true.

    Params: owner_email (required), tenant, create_tenant, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        owner = (_param("owner_email") or _param("owner-email") or "").strip()
        if not owner:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "missing-owner-email",
                    "detail": "Pass owner_email=kyle@igniteproductions.co",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        create_raw = (_param("create_tenant") or _param("create-tenant") or "").lower()
        kwargs: dict = {
            "owner_email": owner,
            "apply": apply_raw in ("1", "true", "yes", "on"),
            "create_tenant": create_raw in ("1", "true", "yes", "on"),
        }
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))

        out = io.StringIO()
        try:
            call_command("onboard_daou_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-daou-products cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedNeutonicRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-neutonic-recap-template`.

    Builds/reconciles Neutonic's **Event Activation** recap template (MAB/LD
    Event Activation questions with Neutonic brand copy; Products Sampled from
    the live Neutonic Product catalog). Does NOT touch Retail / Event /
    On-Premise forms. Fires ``seed_neutonic_recap_template``. DRY-RUN unless
    apply=true.

    Params: tenant (default "neutonic"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "neutonic",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            call_command("seed_neutonic_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_neutonic_recap_template cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupNeutonicCheckinView(View):
    """GET/POST `/internal/cron/setup-neutonic-checkin`.

    Sets Neutonic's standing check-in to **Retail Sampling** + **Event
    Activation** only (drops Event / On-Premise Sampling from the picker;
    does not delete those EventType rows). Keeps the existing code +
    LD-style activation photo buckets. Recap template is seeded separately by
    ``seed-neutonic-recap-template``.

    Idempotent: an existing checkin_code is left alone.

    Params: tenant (default "neutonic"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_neutonic_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-neutonic-checkin cron failed")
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
class SeedMabRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-mab-recap-template`.

    Builds/reconciles Mark Anthony Brands' **Retail Sampling**, **Event
    Activation**, and **On-Premise** recap templates (LD-mirrored retail/event
    plus White Claw bar On-Premise fields; full MAB SKU catalog on Products
    Sampled). Fires ``seed_mab_recap_template``. DRY-RUN unless apply=true.

    Params: tenant (default "mark anthony"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "mark anthony",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            call_command("seed_mab_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_mab_recap_template cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupMabLongDrinkCheckinView(View):
    """GET/POST `/internal/cron/setup-mab-long-drink-checkin`.

    Total Wine Long Drink retail on Mark Anthony Brands: Torch-style recap
    wording, Long Drink SKUs + can art, standing ``MAB-V696HM`` (never reminted).

    Params: tenant, owner_email, code, skip_images, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "owner_email", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        for flag in ("apply", "skip_images"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("setup_mab_long_drink_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-mab-long-drink-checkin cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        apply_it = bool(kwargs.get("apply"))
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardLongDrinkProductsView(View):
    """GET/POST `/internal/cron/onboard-long-drink-products`.

    Seeds The Finnish Long Drink ProductType + SKUs (+ can artwork) on
    Mark Anthony Brands. DRY-RUN unless apply is truthy.

    Params: owner_email (required), tenant, skip_images, force_images, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        owner_email = (
            request.GET.get("owner_email")
            or request.POST.get("owner_email")
            or ""
        ).strip()
        if not owner_email:
            return JsonResponse(
                {"ok": False, "error": "owner-email-required"}, status=400
            )

        kwargs: dict = {"owner_email": owner_email}
        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            kwargs["tenant"] = str(tenant)
        for flag in ("apply", "skip_images", "force_images"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("onboard_long_drink_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-long-drink-products cron failed")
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

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupMabCheckinView(View):
    """GET/POST `/internal/cron/setup-mab-checkin`.

    Makes Mark Anthony Brands' standing ``MAB-`` link serve **Retail Sampling**,
    **On-Premise**, and **Event Activation**: selectable event types +
    per-program photo buckets (LD-style for Retail/Event; White Claw bar
    buckets for On-Premise). Recap templates are seeded separately by
    ``seed-mab-recap-template``. Retail is the pinned default.

    Params: tenant (default "mark anthony"), prefix, code, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("setup_mab_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-mab-checkin cron failed")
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
class OnboardMabProductsView(View):
    """GET/POST `/internal/cron/onboard-mab-products`.

    Seeds Mark Anthony Brands ProductTypes + Products from the shared SKU
    list (no artwork downloads). DRY-RUN unless apply is truthy.

    Params: owner_email (required), tenant, create_tenant, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        owner_email = (
            request.GET.get("owner_email")
            or request.POST.get("owner_email")
            or ""
        ).strip()
        if not owner_email:
            return JsonResponse(
                {"ok": False, "error": "owner-email-required"}, status=400
            )

        kwargs: dict = {"owner_email": owner_email}
        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            kwargs["tenant"] = str(tenant)
        for flag in ("apply", "create_tenant"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("onboard_mab_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-mab-products cron failed")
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
class AuditClientSubmissionsView(View):
    """GET/POST `/internal/cron/audit-client-submissions`.

    READ-ONLY: lists a tenant's recent Requests by submitter (client-login vs
    Ignite/admin) so we can confirm whether the client is actually submitting
    through their portal login — and, since a client submission auto-approves +
    CCs the whole Ignite team on the approval email, which submissions routed to
    the team. Fires `audit_client_submissions`; the parsed `summary` is returned.

    Params (query or POST, all optional):
      - tenant: slug or name (default "girl-beer")
      - days: lookback window (default 45)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        kwargs: dict = {"tenant_slug": _param("tenant") or "girl-beer"}
        if _param("days"):
            try:
                kwargs["days"] = int(str(_param("days")))
            except ValueError:
                pass

        out = io.StringIO()
        try:
            call_command("audit_client_submissions", stdout=out, **kwargs)
            raw = out.getvalue()
            summary = None
            for line in raw.splitlines():
                if line.startswith("JSON_RESULT: "):
                    summary = json.loads(line[len("JSON_RESULT: ") :])
                    break
        except CommandError as exc:
            logger.info("audit_client_submissions cron rejected: %s", exc)
            return JsonResponse(
                {
                    "ok": False,
                    "error": "bad-input",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_client_submissions cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "report": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "summary": summary, "report": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class DumpFieldSamplingView(View):
    """GET/POST `/internal/cron/dump-field-sampling`.

    READ-ONLY: dumps a tenant's field-sampling results (per-market YTD SKU
    breakdowns + call-outs + weekly buckets) as JSON — the data feed for the
    Feel Free routes site refresh. Fires `dump_field_sampling`; the parsed
    JSON is returned under `data` so a GH Actions run log carries it cleanly.

    Params (query or POST, all optional):
      - tenant: slug or numeric id (default "feel-free")
      - markets: comma-separated market labels (default the five FF metros)
      - anchor: YYYY-MM-DD weekly-bucket anchor (default 2026-06-25)
      - start: YYYY-MM-DD inclusive window start (adds a `window` SKU
        breakdown for [start, end], unfiltered by market)
      - end: YYYY-MM-DD inclusive window end (defaults to today)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        kwargs: dict = {}
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))
        if _param("markets"):
            kwargs["markets"] = str(_param("markets"))
        if _param("anchor"):
            kwargs["anchor"] = str(_param("anchor"))
        if _param("start"):
            kwargs["start"] = str(_param("start"))
        if _param("end"):
            kwargs["end"] = str(_param("end"))

        out = io.StringIO()
        try:
            call_command("dump_field_sampling", stdout=out, **kwargs)
            raw = out.getvalue()
            blob = raw.split("FFDUMP_JSON_START", 1)[1].split(
                "FFDUMP_JSON_END", 1
            )[0]
            data = json.loads(blob)
        except CommandError as exc:
            logger.info("dump_field_sampling cron rejected: %s", exc)
            return JsonResponse(
                {
                    "ok": False,
                    "error": "bad-input",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("dump_field_sampling cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "data": data})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class DumpRecapFieldsView(View):
    """GET/POST `/internal/cron/dump-recap-fields`.

    READ-ONLY: the FIELD-LEVEL recap export for one tenant — one row per recap,
    every captured custom field as its own column, plus a public URL for every
    attached photo and receipt grouped by `FileRecapCategory`.

    The counterpart to `campaign-to-date`, which returns per-Request KPI
    *aggregates* and carries no `CustomFieldValue` rows, so it can't be widened
    into "every answer a BA typed". Tenant-generic: columns come from whatever
    `CustomRecapTemplate`(s) the tenant owns.

    Fires `export_recap_fields --json`; the payload between the
    RECAPFIELDS_JSON markers is returned under `data`. The response is LARGE
    (one row per recap × every field, plus every file URL) — the paired GitHub
    Action uploads it as an artifact and renders the XLSX from it rather than
    printing it to the log.

    Params (query or POST):
      - tenant: id / slug / request-url-name / name (required)
      - start / end: YYYY-MM-DD inclusive, scoped by EVENT date (optional)
      - dry_run: "1"/"true"/"yes" — return the report log only, no payload
      - no_heic_resolve: "1"/"true"/"yes" — skip HEIC→JPG sibling lookups
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _flag(name: str) -> bool:
            return _param(name).lower() in ("1", "true", "yes", "on")

        tenant = _param("tenant")
        if not tenant:
            return JsonResponse(
                {"ok": False, "error": "tenant-required (id / slug / name / url-name)"},
                status=400,
            )

        kwargs: dict = {"tenant": tenant}
        for name in ("start", "end"):
            if _param(name):
                kwargs[name] = _param(name)
        dry_run = _flag("dry_run")
        if dry_run:
            kwargs["dry_run"] = True
        else:
            kwargs["as_json"] = True
        if _flag("no_heic_resolve"):
            kwargs["no_heic_resolve"] = True

        out = io.StringIO()
        try:
            call_command("export_recap_fields", stdout=out, **kwargs)
            raw = out.getvalue()
            data = None
            if not dry_run:
                blob = raw.split("RECAPFIELDS_JSON_START", 1)[1].split(
                    "RECAPFIELDS_JSON_END", 1
                )[0]
                data = json.loads(blob)
        except CommandError as exc:
            # Unknown tenant / bad dates are caller errors, not Internal
            # Server Error. Returning 500 here is what made Spark alert
            # `django.request:log_response` for this path with an empty
            # traceback. 400 still fails the GitHub Action (non-200) without
            # pretending the export ran.
            logger.info("export_recap_fields cron rejected: %s", exc)
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("export_recap_fields cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "report": out.getvalue(),
                },
                status=500,
            )

        # The human summary (row/column counts, category-sanity warnings) is
        # small enough to keep in the response so a log carries it even when
        # the payload itself goes to an artifact.
        report = raw.split("RECAPFIELDS_JSON_START", 1)[0].strip()
        return JsonResponse({"ok": True, "report": report, "data": data})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AuditLegacyRecapsView(View):
    """GET/POST `/internal/cron/audit-legacy-recaps` — READ-ONLY.

    One row per LEGACY ``Recap`` for a tenant: request link + ``deleted_at``,
    event date, retailer/store/state, approval/archive state, KPI children,
    feedback text and file links. Closes the gaps ``campaign-to-date`` leaves
    (no per-recap approval; nothing outside live requests). Ambassadors are
    opaque ids only. Fires ``audit_legacy_recaps --json``.

    Params: tenant_id (required), start / end (YYYY-MM-DD, EVENT date, optional).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        raw_tid = _param("tenant_id")
        try:
            tenant_id = int(raw_tid)
        except ValueError:
            return JsonResponse({"ok": False, "error": "tenant_id must be an integer"}, status=400)

        kwargs: dict = {"tenant_id": tenant_id, "as_json": True}
        for name in ("start", "end"):
            if _param(name):
                kwargs[name] = _param(name)

        out = io.StringIO()
        try:
            call_command("audit_legacy_recaps", stdout=out, **kwargs)
            raw = out.getvalue()
            blob = raw.split("LEGACYRECAPS_JSON_START", 1)[1].split("LEGACYRECAPS_JSON_END", 1)[0]
            data = json.loads(blob)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "report": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_legacy_recaps cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": f"{type(exc).__name__}: {exc}"},
                status=500,
            )
        report = raw.split("LEGACYRECAPS_JSON_START", 1)[0].strip()
        return JsonResponse({"ok": True, "report": report, "data": data})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AuditAccessMisuseView(View):
    """GET/POST `/internal/cron/audit-access-misuse` — READ-ONLY.

    What the database still shows about use of the access holes closed in
    #1424/#1426/#1427, for the window before each fix. Fires
    ``audit_access_misuse --json``. Ambassadors and clients are ids only;
    emails appear only for accounts carrying an admin marker.

    Params: start / end (YYYY-MM-DD or ISO, optional), cap (rows per list).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {"as_json": True}
        for name in ("start", "end"):
            if _param(name):
                kwargs[name] = _param(name)
        if _param("cap"):
            try:
                kwargs["cap"] = int(_param("cap"))
            except ValueError:
                return JsonResponse({"ok": False, "error": "cap must be an integer"}, status=400)

        out = io.StringIO()
        try:
            call_command("audit_access_misuse", stdout=out, **kwargs)
            raw = out.getvalue()
            blob = raw.split("MISUSEAUDIT_JSON_START", 1)[1].split("MISUSEAUDIT_JSON_END", 1)[0]
            data = json.loads(blob)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "report": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_access_misuse cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": f"{type(exc).__name__}: {exc}"},
                status=500,
            )
        report = raw.split("MISUSEAUDIT_JSON_START", 1)[0].strip()
        return JsonResponse({"ok": True, "report": report, "data": data})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AuditNumberFixesView(View):
    """GET/POST `/internal/cron/audit-number-fixes` — READ-ONLY.

    Per brand, what the recap number fixes move: approved-only campaign
    reports and client Home tiles, give-away wording no longer counted as
    sold, and answers the one number reader reads differently. Field names,
    counts and short numeric answers only. Fires ``audit_number_fixes --json``.

    Params: tenant_id (optional; every tenant when blank), no_reports
    ("1"/"true" skips the per-request campaign report rebuild).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {"as_json": True}
        raw_tid = _param("tenant_id")
        if raw_tid:
            try:
                kwargs["tenant_id"] = int(raw_tid)
            except ValueError:
                return JsonResponse({"ok": False, "error": "tenant_id must be an integer"}, status=400)
        if _param("no_reports").lower() in ("1", "true", "yes", "on"):
            kwargs["no_reports"] = True

        out = io.StringIO()
        try:
            call_command("audit_number_fixes", stdout=out, **kwargs)
            raw = out.getvalue()
            blob = raw.split("NUMBERFIXES_JSON_START", 1)[1].split("NUMBERFIXES_JSON_END", 1)[0]
            data = json.loads(blob)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "report": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_number_fixes cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": f"{type(exc).__name__}: {exc}"},
                status=500,
            )
        report = raw.split("NUMBERFIXES_JSON_START", 1)[0].strip()
        return JsonResponse({"ok": True, "report": report, "data": data})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ExportRecapsToSheetView(View):
    """POST `/internal/cron/export-recaps-to-sheet`.

    Full-refreshes a tenant's recap data ("demo info" — every custom-template
    field value per recap, including the demographic breakdowns) into their
    `recap_export_sheet_url`. Fired daily by GitHub Actions.

    Params (query or POST, all optional):
      - tenant_slug: restrict to one tenant (default: every tenant that has a
        recap_export_sheet_url set — i.e. --all-linked)
      - sheet_url: with tenant_slug, persist this URL onto the tenant first,
        so the scheduled workflow can seed the sheet without DB access
      - tab: worksheet name (default "Recap Data")
      - dry_run: "1"/"true"/"yes" — report row/column counts, write nothing
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str, default: bool = False) -> bool:
            raw = _get(name).lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        tenant_slug = _get("tenant_slug")
        sheet_url = _get("sheet_url")
        tab = _get("tab")
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = []
        if tenant_slug:
            cmd_args += ["--tenant-slug", tenant_slug]
            if sheet_url:
                cmd_args += ["--sheet-url", sheet_url]
        else:
            cmd_args += ["--all-linked"]
        if tab:
            cmd_args += ["--tab", tab]
        if not dry_run:
            cmd_args += ["--apply"]

        out = io.StringIO()
        try:
            call_command("export_recaps_to_sheet", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("export-recaps-to-sheet cron failed")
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
                "tenant_slug": tenant_slug or "(all-linked)",
                "dry_run": dry_run,
                "log": out.getvalue(),
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ExportLdSummaryView(View):
    """POST `/internal/cron/export-ld-summary`.

    Rebuilds the Liquid Death "Summary" tab from Spark recaps (branded LD).
    Params (query or POST): tenant_slug, sheet_url, tab (default "Summary"),
    target_tab (stage to a scratch tab), dry_run.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str, default: bool = False) -> bool:
            raw = _get(name).lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        cmd_args: list[str] = []
        for flag in ("tenant_slug", "sheet_url", "tab", "target_tab"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]
        if not _bool("dry_run", default=False):
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("export_ld_summary_to_sheet", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("export-ld-summary cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ExportGirlbeerSummaryView(View):
    """POST `/internal/cron/export-girlbeer-summary`.

    Rebuilds the Girl Beer "Summary" dashboard tab from Spark recaps as plain
    VALUES (KPIs + per-ambassador / date / store / flavor / age), so it never
    #REF!s and stays current. On apply, also persists
    `tenant.recap_summary_tab_name` so the daily recap export keeps it fresh.

    Params (query or POST): tenant_slug (default "girl-beer"),
    tab (default "Summary"), sheet_url, dry_run.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from recaps.girlbeer_summary_export import write_girlbeer_summary
        from tenants.models import Tenant

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str, default: bool = False) -> bool:
            raw = _get(name).lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        slug = _get("tenant_slug") or "girl-beer"
        tab = _get("tab") or "Summary"
        sheet_url = _get("sheet_url")
        dry_run = _bool("dry_run", default=False)

        tenant = Tenant.objects.filter(slug=slug).first()
        if tenant is None:
            return JsonResponse({"ok": False, "error": "tenant-not-found", "slug": slug}, status=404)

        # On a real run, persist the opt-in so the daily export keeps the
        # Summary fresh going forward.
        if not dry_run and (getattr(tenant, "recap_summary_tab_name", "") or "") != tab:
            tenant.recap_summary_tab_name = tab
            tenant.save(update_fields=["recap_summary_tab_name"])

        try:
            result = write_girlbeer_summary(
                tenant, tab=tab, sheet_url=sheet_url or None, dry_run=dry_run
            )
        except Exception as exc:
            logger.exception("export-girlbeer-summary cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "exception": _concise_exc(exc)},
                status=500,
            )
        return JsonResponse({"ok": result.get("ok", False), "tenant_slug": slug,
                             "dry_run": dry_run, "result": result})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class BackfillRecapRetailersView(View):
    """POST `/internal/cron/backfill-recap-retailers`.

    Fires `backfill_recap_retailers` — sets `CustomRecap.retailer` on specific
    recaps whose Retailer was blank (so they grouped by city in the summary) or
    wrong, so the "PERFORMANCE BY RETAILER" table folds them into the right
    store. Per-recap + idempotent; the shared Event is untouched.

    SAFE — DRY-RUN by default; only `apply=true` (alias execute=true) writes.

    Params (query or POST, all optional): apply/execute, tenant_slug
    (default girl-beer), targets_json (override the built-in 4 Girl Beer fixes).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str, default: bool = False) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        def _str(name: str):
            return request.GET.get(name) or request.POST.get(name) or None

        apply = _bool("apply", default=False) or _bool("execute", default=False)
        kwargs = {"apply": apply, "tenant_slug": _str("tenant_slug") or "girl-beer"}
        targets_json = _str("targets_json")
        if targets_json:
            kwargs["targets_json"] = targets_json

        out = io.StringIO()
        try:
            call_command("backfill_recap_retailers", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("backfill-recap-retailers cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": apply, "tenant_slug": kwargs["tenant_slug"],
             "log": out.getvalue()}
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
    300).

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
class BackfillStoreRecapNamesView(View):
    """POST `/internal/cron/backfill-store-recap-names`.

    Fires `backfill_store_recap_names` — retitles filed recaps to
    "Store Name #1234". DRY-RUN by default; only `apply=true` writes.

    Params (query or POST, all optional): apply/execute, tenant_slug
    (default keee-torch-thc), directory (store list keys in
    recaps/management/commands/data), numbers_json ({"<store or address>": "<#>"}).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _bool(name: str) -> bool:
            raw = (request.GET.get(name) or request.POST.get(name) or "").lower()
            return raw in ("1", "true", "yes", "on")

        def _str(name: str):
            return request.GET.get(name) or request.POST.get(name) or None

        apply = _bool("apply") or _bool("execute")
        kwargs = {"apply": apply, "tenant_slug": _str("tenant_slug") or "keee-torch-thc"}
        numbers_json = _str("numbers_json")
        if numbers_json:
            kwargs["numbers_json"] = numbers_json
        directory = _str("directory")
        if directory:
            kwargs["directory"] = directory

        out = io.StringIO()
        try:
            call_command("backfill_store_recap_names", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("backfill-store-recap-names cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": apply, "tenant_slug": kwargs["tenant_slug"],
             "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AuditTorchRecapsView(View):
    """GET/POST `/internal/cron/audit-torch-recaps`.

    Fires `audit_torch_recaps` — READ-ONLY per-recap audit of Torch THC
    conversion math + data quality. Never writes.

    Params (query or POST, all optional): tenant (default keee-torch-thc),
    since / until (YYYY-MM-DD inclusive; default all-time → today),
    focus_since (default 2026-09-30), no_csv.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs = {"tenant": _str("tenant") or "keee-torch-thc"}
        for key in ("since", "until", "focus_since"):
            if _str(key):
                kwargs[key] = _str(key)
        if _str("no_csv").lower() in ("1", "true", "yes", "on"):
            kwargs["no_csv"] = True

        out = io.StringIO()
        try:
            call_command("audit_torch_recaps", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit-torch-recaps cron failed")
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
class DescribeSheetTabsView(View):
    """GET/POST `/internal/cron/describe-sheet-tabs` — read-only.

    Lists a sheet's tab titles + row/col counts + row 1 of tracker/summary
    tabs, so we can confirm exact tab names in prod before any write. Params:
    sheet_url or tenant_slug.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        cmd_args: list[str] = []
        for flag in ("sheet_url", "tenant_slug", "peek_tab", "peek_rows",
                     "peek_render", "peek_start"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]

        out = io.StringIO()
        try:
            call_command("describe_sheet_tabs", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("describe-sheet-tabs cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AddLdOthersRowView(View):
    """GET/POST `/internal/cron/add-ld-others-row`.

    Inserts the "Others" flavor row under Energy on the LD KPI scorecard tabs
    and clones Energy's formula shapes onto column AJ, so the flavor breakdown
    finally accounts for the catch-all SKU column (11,386 cans workbook-wide
    were invisible to it). Fires the `add_ld_others_row` command.

    STRUCTURAL: the insert shifts the event log — header, the labeled FORMULA
    ROW protecting the spill anchors, and all data — down one row on every tab.
    Sheets re-points the KPI ranges and MASTER's cross-tab refs automatically,
    and MASTER stays consistent because all tabs are inserted in one batch.
    Follow with `fix-ld-kpi-totals` (dry-run) to confirm alignment.

    Query params:
      - sheet_url: workbook URL (optional; defaults to the LD KPI workbook)
      - tabs: comma-separated scorecard tabs (optional)
      - apply: "1"/"true"/"yes" — actually write (default DRY RUN)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("sheet_url", "tabs"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("add_ld_others_row", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("add-ld-others-row cron failed")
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
            {"ok": True, "apply": apply_it, "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AuditBrandGroupSheetConfigView(View):
    """GET/POST `/internal/cron/audit-brand-group-sheet-config`.

    READ-ONLY. Compares brand-group tenant check-in codes and retail sheet
    ids against standing constants. Never remints checkin_code.

    Query params: alert (1/true to email on mismatches).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (request.GET.get("alert") or request.POST.get("alert") or "").lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["alert"] = True

        out = io.StringIO()
        try:
            call_command("audit_brand_group_sheet_config", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit-brand-group-sheet-config cron failed")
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
class AuditLdTrackerSyncView(View):
    """GET/POST `/internal/cron/audit-ld-tracker-sync`.

    READ-ONLY. Answers two questions about a tenant's LD MASTER_Tracker mirror:
    which upcoming requests never reached the sheet, and whether the Start/End
    times that did land match what was submitted. Dumps raw stored datetimes
    with tzinfo so a naive-vs-aware mixup is visible. Writes nothing.

    Query params:
      - tenant_slug (default "liquid-death")
      - since: ISO date (default today)
      - limit: max requests (default 400)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant_slug", "since"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        limit = request.GET.get("limit") or request.POST.get("limit")
        if limit:
            try:
                kwargs["limit"] = int(limit)
            except (TypeError, ValueError):
                pass

        out = io.StringIO()
        try:
            call_command("audit_ld_tracker_sync", stdout=out, **kwargs)
        except CommandError as exc:
            logger.info("audit-ld-tracker-sync cron rejected: %s", exc)
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc),
                 "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit-ld-tracker-sync cron failed")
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
class ExplainRequestMirrorView(View):
    """GET/POST `/internal/cron/explain-request-mirror`.

    Explains, step by step, why one Request did or didn't reach its tracker
    sheet. The mirror is best-effort and swallows every error (HttpError AND
    bare Exception, inside a signal that also swallows), so a request that fails
    to mirror leaves no trace the app surfaces. Reads only unless apply=true;
    with apply it writes exactly that request's row and lets the real API error
    raise so the cause is visible.

    Params: request_id (pk or comma list, required), apply (default off).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        rid = request.GET.get("request_id") or request.POST.get("request_id")
        if not rid:
            return JsonResponse(
                {"ok": False, "error": "request_id is required"}, status=400
            )
        kwargs: dict = {"request_id": str(rid)}
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("explain_request_mirror", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("explain-request-mirror cron failed")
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
class SyncTenantToSheetIncrementalView(View):
    """GET/POST `/internal/cron/sync-tenant-to-sheet-incremental`.

    Runs ``sync_tenant_to_sheet --all-linked --incremental --apply`` so
    recurring sheet mirrors only touch rows updated since the tenant
    watermark (or the last 7 days). Cuts 429s vs full backfill.

    Params (query or POST, all optional):
      - tenant_slug: restrict to one tenant (default: every linked tenant)
      - dry_run / apply: dry_run=1 skips writes; otherwise apply=true
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str, default: bool = False) -> bool:
            raw = _get(name).lower()
            if not raw:
                return default
            return raw in ("1", "true", "yes", "on")

        tenant_slug = _get("tenant_slug")
        dry_run = _bool("dry_run", default=False)

        cmd_args: list[str] = ["--incremental"]
        if tenant_slug:
            cmd_args += ["--tenant-slug", tenant_slug]
        else:
            cmd_args += ["--all-linked"]
        if not dry_run:
            cmd_args += ["--apply"]

        out = io.StringIO()
        try:
            call_command("sync_tenant_to_sheet", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("sync-tenant-to-sheet-incremental cron failed")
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
                "tenant_slug": tenant_slug or "(all-linked)",
                "dry_run": dry_run,
                "incremental": True,
                "log": out.getvalue(),
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ReconcileTrackerRowsView(View):
    """GET/POST `/internal/cron/reconcile-tracker-rows`.

    Self-healing sweep for tracker rows that never landed. Mirroring is
    best-effort and fails silently (upsert_request_row swallows, the post_save
    signal swallows, and the explicit re-syncs in events/mutations.py are gated
    on `if _routed:` so unrouted requests get no second attempt). This finds
    requests the sheet has no key for and mirrors them, so the tracker converges
    regardless of which path dropped the row.

    ADDITIVE ONLY — never rewrites an existing keyed row (some are correct while
    the request's current timezone would render them wrong), and skips any
    request the client already hand-typed so live activations aren't duplicated.

    Params: tenant_slug, days_back, days_ahead, limit, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        val = request.GET.get("tenant_slug") or request.POST.get("tenant_slug")
        if val:
            kwargs["tenant_slug"] = str(val)
        for key in ("days_back", "days_ahead", "limit"):
            raw_n = request.GET.get(key) or request.POST.get(key)
            if raw_n:
                try:
                    kwargs[key] = int(raw_n)
                except (TypeError, ValueError):
                    pass
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("reconcile_tracker_rows", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("reconcile-tracker-rows cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        log = out.getvalue()
        report = None
        for line in log.splitlines():
            if line.startswith("JSON_RESULT:"):
                try:
                    report = json.loads(line[len("JSON_RESULT:"):])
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
class FixLdOrphanLogRowsView(View):
    """GET/POST `/internal/cron/fix-ld-orphan-log-rows`.

    Reports activity rows stranded ABOVE the LD log header, where no KPI
    formula can see them. The sheet's own "Liquid Death Tools" Apps Script
    appends at a hardcoded row, and that row is now above the header because
    the KPI block grew (the Others flavor row + the two activity-type rows), so
    cans entered through the tool count toward nothing. With apply=true, moves
    them into the top of the real log. Locates header/FORMULA ROW by LABEL.

    Params: sheet_url, tabs, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("sheet_url", "tabs", "delete_rows"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("fix_ld_orphan_log_rows", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("fix-ld-orphan-log-rows cron failed")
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
class BackfillTorchPublicFormSheetView(View):
    """GET/POST `/internal/cron/backfill-torch-public-form-sheet`.

    Append specific Torch public spark-form requests to the retail-schedule
    Google Sheet. Requires ``ids`` (e.g. 1980,1981) so the Binny bulk import
    cannot flood the workbook. Dry-run unless apply=1.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        ids = (request.GET.get("ids") or request.POST.get("ids") or "").strip()
        if not ids:
            return JsonResponse(
                {"ok": False, "error": "ids-required"}, status=400
            )
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        kwargs: dict = {"ids": ids}
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("backfill_torch_public_form_sheet", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("backfill-torch-public-form-sheet cron failed")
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
class ExportExpenseReceiptsView(View):
    """GET/POST `/internal/cron/export-expense-receipts`.

    Builds the BA expense-receipt CSV + PDF bundle for a tenant and date range
    — the same `recaps.receipts_export` code the /recaps/list button calls, so
    the two can't drift. Exists because that button is a logged-in GraphQL
    mutation and prod isn't reachable locally.

    DRY-RUN unless `apply` is truthy: the summary (recap count, image count,
    total spend) comes back without fetching images or uploading anything.
    With apply, the response log carries a `PDF_URL:` line.

    Params: tenant_id, start, end (all required), apply, amounts,
    adjust_note.

    `amounts` is a JSON map of recap id -> corrected amount, for billing what
    the receipts total rather than what the BA typed. It never writes to the
    recap; the PDF prints both figures. An id outside the window is an error,
    not a silent skip.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        raw_id, start, end = _param("tenant_id"), _param("start"), _param("end")
        if not raw_id or not start or not end:
            return JsonResponse(
                {"ok": False, "error": "tenant-id-start-and-end-required"},
                status=400,
            )
        try:
            kwargs: dict = {"tenant_id": int(raw_id), "start": start, "end": end}
        except ValueError:
            return JsonResponse(
                {"ok": False, "error": "tenant-id-must-be-an-integer"}, status=400
            )
        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        amounts = _param("amounts")
        if amounts:
            kwargs["amounts"] = amounts
        adjust_note = _param("adjust_note")
        if adjust_note:
            kwargs["adjust_note"] = adjust_note

        out = io.StringIO()
        try:
            call_command("export_expense_receipts", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("export-expense-receipts cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        log = out.getvalue()
        pdf_url = None
        for line in log.splitlines():
            if line.startswith("PDF_URL:"):
                pdf_url = line.split("PDF_URL:", 1)[1].strip()
        return JsonResponse({"ok": True, "pdf_url": pdf_url, "log": log})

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
class OnboardTorchProductsView(View):
    """GET/POST `/internal/cron/onboard-torch-products`.

    Seeds the Torch THC catalog (product lines + SKUs), pulling each can's
    artwork from torchdrinks.com at run time when a URL is configured, and
    refreshes every template's Products Sampled multiselect options from that
    same catalog list (bottom pills stay frozen otherwise).

    Idempotent, and DRY-RUN unless `apply` is truthy — so hitting this by
    accident inventories the work instead of doing it. Artwork downloads run
    inline; drink SKUs are small images and finish well inside the request
    timeout, but `skip_images` exists if the brand site is ever down.

    Params: owner_email (required), apply, skip_images, force_images.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        owner_email = (
            request.GET.get("owner_email")
            or request.POST.get("owner_email")
            or ""
        ).strip()
        if not owner_email:
            return JsonResponse(
                {"ok": False, "error": "owner-email-required"}, status=400
            )

        kwargs: dict = {"owner_email": owner_email}
        for flag in ("apply", "skip_images", "force_images", "report"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("onboard_torch_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-torch-products cron failed")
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
class MigrateTorchProductSpendView(View):
    """GET/POST `/internal/cron/migrate-torch-product-spend`.

    Torch THC: ensure Product Spend category, reassign files off Receipts,
    scrub checkin_photo_buckets, delete empty Receipts row.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (slug, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (
            request.GET.get("apply") or request.POST.get("apply") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        tenant = (
            request.GET.get("tenant") or request.POST.get("tenant") or ""
        ).strip()
        if tenant:
            kwargs["tenant"] = tenant

        out = io.StringIO()
        try:
            call_command("migrate_torch_product_spend", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("migrate-torch-product-spend cron failed")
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

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class RenameTorchOnshelfBucketView(View):
    """GET/POST `/internal/cron/rename-torch-onshelf-bucket`.

    Torch THC: rename FileRecapCategory + checkin_photo_buckets from
    "On-Shelf Product" to "Before & After Shelf / Stock" in place so
    historical recaps stay mapped. Does not remint TH-2HRV3D.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (slug, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (
            request.GET.get("apply") or request.POST.get("apply") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        tenant = (
            request.GET.get("tenant") or request.POST.get("tenant") or ""
        ).strip()
        if tenant:
            kwargs["tenant"] = tenant

        out = io.StringIO()
        try:
            call_command("rename_torch_onshelf_bucket", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("rename-torch-onshelf-bucket cron failed")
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

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTorchExecutionTypesView(View):
    """GET/POST `/internal/cron/setup-torch-execution-types`.

    Torch THC: Retail / Event / Guerilla / Seeding on the TH-2HRV3D walk-up
    (never reminted), the Guerilla + Product Seeding recap templates, and
    Sample format + Email Data Collection on the sampling forms.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            call_command("setup_torch_execution_types", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-torch-execution-types cron failed")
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
class SetupTorchEventActivationView(View):
    """GET/POST `/internal/cron/setup-torch-event-activation`.

    Torch THC: add Event Activation to the TH-2HRV3D walk-up (never
    reminted) and seed the sampling-only ``Torch THC-Event Activation``
    recap template. Retail Sampling and TH-AGENCY are left alone.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            call_command("setup_torch_event_activation", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-torch-event-activation cron failed")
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
class SetupTorchG7GuerillaSamplingView(View):
    """GET/POST `/internal/cron/setup-torch-g7-guerilla-sampling`.

    Torch THC: add G7 Guerilla Sampling to the TH-2HRV3D walk-up (never
    reminted) and seed the recap of the same name. Other programs and
    TH-AGENCY are left alone.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            call_command("setup_torch_g7_guerilla_sampling", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-torch-g7-guerilla-sampling cron failed")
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
class SetupFeelFreeEventActivationView(View):
    """GET/POST `/internal/cron/setup-feel-free-event-activation`.

    Feel Free: add Event Activation to the FF-YMMK3Q walk-up (never
    reminted) and seed the sampling-only ``Feel Free · Event Activation
    Recap`` template. The field-sampling program and its form are left alone.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default feel-free).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            call_command("setup_feel_free_event_activation", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-feel-free-event-activation cron failed")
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
class AddTorchCompetitorFeedbackView(View):
    """GET/POST `/internal/cron/add-torch-competitor-feedback`.

    Torch THC: ensure the competitor-products Feedback & Account Notes
    question on live CustomRecapTemplate(s). Does not remint TH-2HRV3D.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (slug, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (
            request.GET.get("apply") or request.POST.get("apply") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        tenant = (
            request.GET.get("tenant") or request.POST.get("tenant") or ""
        ).strip()
        if tenant:
            kwargs["tenant"] = tenant

        out = io.StringIO()
        try:
            call_command("add_torch_competitor_feedback", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("add-torch-competitor-feedback cron failed")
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

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


def _run_dry_run_command(
    request: HttpRequest, command: str, params: tuple[str, ...]
) -> HttpResponse:
    deny = _check_secret(request)
    if deny is not None:
        return deny

    kwargs: dict = {}
    raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
    if raw in ("1", "true", "yes", "on"):
        kwargs["apply"] = True
    for name in params:
        value = (request.GET.get(name) or request.POST.get(name) or "").strip()
        if value:
            kwargs[name] = value

    out = io.StringIO()
    try:
        call_command(command, stdout=out, **kwargs)
    except CommandError as exc:
        return JsonResponse(
            {"ok": False, "error": "bad-request", "detail": str(exc), "log": out.getvalue()},
            status=400,
        )
    except Exception as exc:  # noqa: BLE001 — surface to caller
        logger.exception("%s cron failed", command)
        return JsonResponse(
            {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
            status=500,
        )
    return JsonResponse({"ok": True, "log": out.getvalue()})


@method_decorator(csrf_exempt, name="dispatch")
class AddTorchDryDemoFieldsView(View):
    """GET/POST `/internal/cron/add-torch-dry-demo-fields`.

    Torch THC: ensure "Dry demo?" + "People engaged" on the retail recap
    template. Does not remint TH-2HRV3D / TH-AGENCY.

    Idempotent. DRY-RUN unless `apply` is truthy. Params: apply, tenant.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "add_torch_dry_demo_fields", ("tenant",))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class ResendRecentSendsView(View):
    """GET/POST `/internal/cron/resend-recent-sends`.

    READ-ONLY: recent Resend emails to one recipient with their last delivery
    event (delivered / bounced / suppressed ...). Params: recipient (required),
    pages (100 emails each, default 3).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "resend_recent_sends", ("recipient", "pages"))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class TagTorchDryDemosView(View):
    """GET/POST `/internal/cron/tag-torch-dry-demos`.

    Torch THC: tag reviewed recap ids as dry demos (Dry demo? = Yes, People
    engaged = consumers sampled) when each recap's own notes say no product
    was tasted. Logs before/after per recap.

    DRY-RUN unless `apply` is truthy. Params: ids (required), apply, tenant.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "tag_torch_dry_demos", ("ids", "tenant"))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class ExcludeThirdPartyFromAggregatesView(View):
    """GET/POST `/internal/cron/exclude-third-party-from-aggregates`.

    Turns on the tenant's checkin_recap_excludes_aggregates and stamps its
    existing 3rd-party (agency link) recaps exclude_from_aggregates, so they
    stay in Recaps but never roll into Insights / dashboards / totals.
    Logs before/after per recap.

    DRY-RUN unless `apply` is truthy. Params: tenant, apply.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "exclude_third_party_from_aggregates", ("tenant",))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class ReclassifyOnpremiseToRetailView(View):
    """GET/POST `/internal/cron/reclassify-onpremise-to-retail`.

    Moves one tenant's On-Premise requests / events / templates onto its own
    Retail Sampling RequestType / EventType and retires the tenant's
    now-unreferenced on-prem types so they leave its pickers. Never touches
    recap metrics, approval, or other tenants. Logs before/after per row.

    DRY-RUN unless `apply` is truthy. Params: tenant, apply.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "reclassify_onpremise_to_retail", ("tenant",))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class DeleteTenantView(View):
    """GET/POST `/internal/cron/delete-tenant`.

    DESTRUCTIVE. Removes an EMPTY duplicate tenant row and its scaffolding.

    Takes `tenant_id` only — never a name. The failure this cleans up is that a
    name can match two rows, so a name-resolved delete could hit the one with
    the client's recaps on it.

    Refuses if the tenant holds client work, and refuses if any user's only
    membership is this tenant. Dry-run unless `apply` is truthy.

    Params: tenant_id (required), apply, allow_orphan_users.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw_id = (
            request.GET.get("tenant_id") or request.POST.get("tenant_id") or ""
        ).strip()
        if not raw_id.isdigit():
            return JsonResponse(
                {"ok": False, "error": "tenant-id-required",
                 "detail": "tenant_id must be an integer id, not a name."},
                status=400,
            )

        kwargs: dict = {"tenant_id": int(raw_id)}
        ap = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = ap in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True
        ao = (
            request.GET.get("allow_orphan_users")
            or request.POST.get("allow_orphan_users")
            or ""
        ).lower()
        if ao in ("1", "true", "yes", "on"):
            kwargs["allow_orphan_users"] = True

        out = io.StringIO()
        try:
            call_command("delete_tenant", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("delete-tenant cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": apply_it, "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedLdProductSeedingRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-ld-product-seeding-recap-template`.

    Builds/reconciles Liquid Death's **Product Seeding** event type +
    ``Liquid Death-Product Seeding`` recap template (Drop-off Locations JSON
    repeater + Total mileage). Fires
    ``seed_ld_product_seeding_recap_template``. DRY-RUN unless apply=true.

    After apply, re-run ``setup-ld-retail-checkin`` so the standing LD- link
    photo buckets are Drop-off Placement only.

    Params: tenant (default "liquid death"), apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "liquid death",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }

        out = io.StringIO()
        try:
            call_command(
                "seed_ld_product_seeding_recap_template", stdout=out, **kwargs
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_ld_product_seeding_recap_template cron failed")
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
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupLdRetailCheckinView(View):
    """GET/POST `/internal/cron/setup-ld-retail-checkin`.

    Makes Liquid Death's ONE standing check-in link serve Retail Sampling,
    Event Activation, and Product Seeding: mints/keeps the code, makes those
    event types selectable (keeping the retail pin as the fallback for a
    request that names no program), adds Products Sampled to sampling
    templates, refreshes Cases-by-SKU options on Product Seeding, and seeds
    each program's own photo buckets.

    Creates no template — Retail/Event already exist; Product Seeding is
    seeded by ``seed-ld-product-seeding-recap-template``. Idempotent.

    Params: tenant, code, training_url, skip_products, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "code", "training_url"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        for flag in ("apply", "skip_products"):
            raw = (request.GET.get(flag) or request.POST.get(flag) or "").lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            call_command("setup_ld_retail_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-ld-retail-checkin cron failed")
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
class BuildTorchCombinedTabView(View):
    """GET/POST `/internal/cron/build-torch-combined-tab`.

    Combines and de-dupes the Torch schedule tabs, FLAGGING every field the
    tabs disagree on rather than silently picking a winner.

    Default is read-only: inventory, dedupe counts, conflicts, and a CSV of
    every conflict uploaded to GCS. `apply` creates the combined tab — an
    additive write only; existing tabs are read, never edited or deleted, and
    it refuses to overwrite a tab that already exists.

    Params: apply, tabs, target.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        kwargs: dict = {}
        for key in ("tabs", "target"):
            v = _param(key)
            if v:
                kwargs[key] = v
        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _param("overwrite").lower() in ("1", "true", "yes", "on"):
            kwargs["overwrite"] = True

        out = io.StringIO()
        try:
            call_command("build_torch_combined_tab", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("build-torch-combined-tab cron failed")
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
class FlattenTorchSheetView(View):
    """GET/POST `/internal/cron/flatten-torch-sheet`.

    Backs the Torch workbook up to GCS (values AND formulas, both tabs) and
    reports how many cells are formulas.

    `apply` replaces the formulas with their currently displayed values, making
    the tab plain editable data. That is ONE-WAY: nothing can recompute the tab
    from the source afterwards, and whatever is on screen at that moment is
    frozen. Read the backup + report first.

    Params: apply, source_tab.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        kwargs: dict = {}
        src = _param("source_tab")
        if src:
            kwargs["source_tab"] = src
        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("flatten_torch_sheet", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("flatten-torch-sheet cron failed")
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
class ReflowTorchSheetView(View):
    """GET/POST `/internal/cron/reflow-torch-sheet`.

    Moves Spark-written rows on the Torch sheet into date order.

    Only rows carrying a Spark Request UUID are touched — the client's own
    ~2,100 rows have no UUID and are never moved, rewritten or deleted.

    DRY-RUN unless apply is truthy. Params: apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").strip()
        if raw.lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("reflow_torch_sheet", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("reflow-torch-sheet cron failed")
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
class DiagnoseTorchSheetView(View):
    """GET/POST `/internal/cron/diagnose-torch-sheet`.

    Says whether the Torch public-form Sheet is actually reachable, and whether
    specific requests landed on it.

    Exists because `append_torch_public_form_row` returns False both when a row
    is already present and when the write soft-failed, and the backfill prints
    the same "skipped" for each. That hides the one failure that matters — the
    workbook not shared with the service account — which is silent by design so
    a Sheets error can never 500 the public form.

    READ-ONLY. Params: ids (optional).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        ids = (request.GET.get("ids") or request.POST.get("ids") or "").strip()
        if ids:
            kwargs["ids"] = ids

        out = io.StringIO()
        try:
            call_command("diagnose_torch_sheet", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("diagnose-torch-sheet cron failed")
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
class ExportRecapPdfView(View):
    """GET/POST `/internal/cron/export-recap-pdf`.

    Renders ONE recap to PDF, uploads it, and attaches the Spark PDF file
    row — the same document Download PDF / generate*Pdf produce.

    DRY-RUN unless `apply` is truthy: without it you get the image inventory and
    field count, which is enough to confirm you have the right recap before
    paying for the downloads.

    Params: uuid OR recap_id (one required), apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(key: str) -> str:
            return (request.GET.get(key) or request.POST.get(key) or "").strip()

        recap_uuid = _param("uuid")
        raw_id = _param("recap_id")
        if not recap_uuid and not raw_id:
            return JsonResponse(
                {"ok": False, "error": "uuid-or-recap_id-required"}, status=400
            )

        kwargs: dict = {}
        if recap_uuid:
            kwargs["recap_uuid"] = recap_uuid
        else:
            try:
                kwargs["recap_id"] = int(raw_id)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "recap_id-must-be-an-integer"}, status=400
                )

        if _param("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("export_recap_pdf", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("export-recap-pdf cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )

        log = out.getvalue()
        url = None
        blob = None
        for line in log.splitlines():
            if line.startswith("PDF_URL:"):
                url = line.split("PDF_URL:", 1)[1].strip()
            elif line.startswith("PDF_BLOB:"):
                blob = line.split("PDF_BLOB:", 1)[1].strip()
        return JsonResponse({"ok": True, "url": url, "blob": blob, "log": log})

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
class AddLdTypeRowsView(View):
    """GET/POST `/internal/cron/add-ld-type-rows`.

    Inserts the two missing activity-type rows ("Event" and "Sales (Venues /
    Events / Accounts)") under Seeding on the LD KPI scorecard tabs, cloning
    Seeding's formula shapes with only the activity-type literal swapped. The
    Direct/Indirect/Seeding breakdown matched three exact strings while Total
    Cans Sampled sums unconditionally, so 51,592 cans (West 42,828, Central
    5,688, South 2,688, Northeast 388) counted toward the total but appeared in
    no type row. Fires the `add_ld_type_rows` command. Nothing in the event log
    is rewritten.

    STRUCTURAL: the insert shifts the rest of the KPI block and the event log —
    header, the labeled FORMULA ROW protecting the spill anchors, and all data —
    down TWO rows on every tab. Sheets re-points the KPI ranges and MASTER's
    cross-tab refs automatically, and MASTER stays consistent because all tabs
    are inserted in one batch. Follow with `fix-ld-kpi-totals` (dry-run) to
    confirm alignment.

    Query params:
      - sheet_url: workbook URL (optional; defaults to the LD KPI workbook)
      - tabs: comma-separated scorecard tabs (optional)
      - apply: "1"/"true"/"yes" — actually write (default DRY RUN)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("sheet_url", "tabs"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            call_command("add_ld_type_rows", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("add-ld-type-rows cron failed")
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
            {"ok": True, "apply": apply_it, "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class FixLdKpiTotalsView(View):
    """POST `/internal/cron/fix-ld-kpi-totals`.

    Formula repairs for the LD RMM KPI workbook: annual + monthly totals
    missing the "Others" column, missing SAMPLES/SALES BYROW row-total
    anchors (wiped from Poli's tab by the build-poli-tab data clear), and
    MASTER YTD cells missing their December term. Dry-run by default;
    pass apply=1 to write. Params: sheet_url, tabs (comma-separated),
    master_tab, apply. See fix_ld_kpi_totals for details.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        apply = _get("apply").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = []
        for flag in ("sheet_url", "tabs", "master_tab"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]
        if apply:
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("fix_ld_kpi_totals", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("fix-ld-kpi-totals cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed",
                 "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply, "log": out.getvalue()})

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
class WeeklyMileageReportView(View):
    """POST `/internal/cron/weekly-mileage-report`.

    Emails the prior Mon-Sun week's mileage reimbursement summary + CSV
    (weekly_mileage_report command). Scheduled Mondays 13:00 UTC; params:
    week_ending (Sunday YYYY-MM-DD, for reruns), dry_run.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        dry_run = _get("dry_run").lower() in ("1", "true", "yes", "on")
        cmd_args: list[str] = []
        week_ending = _get("week_ending")
        if week_ending:
            cmd_args += ["--week-ending", week_ending]
        if dry_run:
            cmd_args.append("--dry-run")

        out = io.StringIO()
        try:
            call_command("weekly_mileage_report", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("weekly-mileage-report cron failed")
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
class AuditBaAccountsView(View):
    """POST `/internal/cron/audit-ba-accounts`.

    BA account health dump (audit_ba_accounts command): relay duplicates,
    per-name account sets, tenant recap/clock-in vitals, tenant-less
    census, recent backend errors. Params: names, tenant_slug,
    deactivate_empty_relay_dups, apply. Read-only unless apply=true.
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
        if _get("names"):
            cmd_args += ["--names", _get("names")]
        if _get("tenant_slug"):
            cmd_args += ["--tenant-slug", _get("tenant_slug")]
        if _flag("deactivate_empty_relay_dups"):
            cmd_args.append("--deactivate-empty-relay-dups")
        if _flag("backfill_memberships"):
            cmd_args.append("--backfill-memberships")
        if _flag("apply"):
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("audit_ba_accounts", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("audit-ba-accounts cron failed")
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
    max_units, email.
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

        out = io.StringIO()
        try:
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


@method_decorator(csrf_exempt, name="dispatch")
class BackfillLdMasterTrackerView(View):
    """POST `/internal/cron/backfill-ld-master-tracker`.

    One-time/maintenance: pin the Liquid Death tenant's Master-Tracker tab name
    (so the request mirror targets the live tab, not the first worksheet) and
    backfill all of the tenant's requests into it. Writes only columns A-O —
    manual columns past "Spark Link" are preserved. dry_run by default; pass
    execute=1 to write. Params: tenant_slug, sheet_url (sets linked_sheet_url),
    tab_name (default "MASTER_Tracker"), insert_by_date (default 1 — new rows
    land at their date-sorted slot, descending, instead of appended), execute.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str, default: bool = False) -> bool:
            raw = _get(name).lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        from tenants.models import Tenant

        slug = _get("tenant_slug") or "ighn-liquid-death"
        sheet_url = _get("sheet_url")
        tab_name = _get("tab_name") or "MASTER_Tracker"
        insert_by_date = _bool("insert_by_date", default=True)
        # Column layout: "ld_retail" = write only A–I in LD's client format
        # (the fix). The flag is persisted ONLY on execute, so a dry-run preview
        # never flips the live per-row mirror onto the LD path before review.
        layout = (_get("layout") or "ld_retail").strip()
        execute = _bool("execute", default=False)
        # Whether to ALSO write all existing requests now. Default off so
        # execute=1 just enables the layout going forward (the per-row mirror
        # picks it up on the next save/edit) without a historical bulk dump.
        backfill = _bool("backfill", default=False)
        # Optional scope for that backfill — e.g. only requests dated today
        # forward, or only a specific status (pending = submitted but not
        # yet approved), instead of the tenant's full history.
        since_date = _get("since_date")
        status_slug = _get("status_slug")
        # One-off pruning of a client's hand-entered duplicate rows (comma-
        # separated 1-based row numbers). Guarded in delete_ld_rows: never a
        # row carrying a Spark key, rows 2-40 only, ld_retail layout only.
        delete_rows = _get("delete_rows")

        tenant = Tenant.objects.filter(slug=slug).first()
        if tenant is None:
            tenant = Tenant.objects.filter(name__icontains="liquid death").first()
        if tenant is None:
            return JsonResponse({"ok": False, "error": "no-tenant", "slug": slug}, status=404)

        changes: dict[str, str] = {}
        if tab_name and (tenant.master_tracker_tab_name or "") != tab_name:
            tenant.master_tracker_tab_name = tab_name
            changes["master_tracker_tab_name"] = tab_name
        if sheet_url and (tenant.linked_sheet_url or "") != sheet_url:
            tenant.linked_sheet_url = sheet_url
            changes["linked_sheet_url"] = sheet_url
        if bool(tenant.master_tracker_insert_by_date) != insert_by_date:
            tenant.master_tracker_insert_by_date = insert_by_date
            changes["master_tracker_insert_by_date"] = str(insert_by_date)
        # Persist the layout flag ONLY on execute — flipping it changes how the
        # live per-row mirror writes, so a dry-run stays a true no-op preview.
        if execute and layout and (tenant.master_tracker_layout or "") != layout:
            tenant.master_tracker_layout = layout
            changes["master_tracker_layout"] = layout
        if changes:
            tenant.save(update_fields=list(changes.keys()))

        # Going-forward only (execute, no backfill): the layout flag is now set,
        # so the live per-row mirror writes LD's A–I format on the next request
        # save/edit. Stop here — no historical bulk write.
        if execute and not backfill:
            return JsonResponse(
                {
                    "ok": True,
                    "tenant": tenant.slug,
                    "changes": changes,
                    "execute": True,
                    "backfill": False,
                    "master_tracker_layout": tenant.master_tracker_layout,
                    "master_tracker_tab_name": tenant.master_tracker_tab_name,
                    "note": (
                        "Layout enabled; new/edited requests now sync into "
                        "columns A–I. No historical backfill performed."
                    ),
                }
            )

        # Dry-run: build a read-only PREVIEW of the LD A–I rows for a sample of
        # this tenant's requests (no write, no flag change) so the mapping can
        # be eyeballed before going live.
        preview: list = []
        if not execute:
            try:
                from utils import sheets_mirror as _sm
                from events import models as _em

                sample = (
                    _em.Request.objects.filter(
                        tenant=tenant, deleted_at__isnull=True
                    )
                    .select_related("state", "retailer", "timezone")
                    .prefetch_related("request_product__product")
                    .order_by("-date")[:12]
                )
                header = [
                    "State", "Date(wkday)", "Date", "Store Name", "Start",
                    "End", "Address", "Notes", "SKUs to sample",
                ]
                preview.append(header)
                for r in sample:
                    row = _sm._ld_retail_row(r)
                    if row:
                        preview.append(row)
            except Exception as exc:
                preview = [["preview-failed", _concise_exc(exc)]]

        out = io.StringIO()
        cmd_args = ["--tenant-slug", tenant.slug]
        if execute and backfill:
            cmd_args.append("--apply")
            if since_date:
                cmd_args += ["--since-date", since_date]
            if status_slug:
                cmd_args += ["--status-slug", status_slug]
            if delete_rows:
                cmd_args += ["--delete-rows", delete_rows]
        try:
            call_command("sync_tenant_to_sheet", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("backfill-ld-master-tracker cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "exception": _concise_exc(exc), "changes": changes, "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {
                "ok": True,
                "tenant": tenant.slug,
                "changes": changes,
                "execute": execute,
                "backfill": backfill,
                "since_date": since_date or None,
                "status_slug": status_slug or None,
                "delete_rows": delete_rows or None,
                "master_tracker_tab_name": tenant.master_tracker_tab_name,
                "master_tracker_insert_by_date": tenant.master_tracker_insert_by_date,
                "master_tracker_layout": tenant.master_tracker_layout,
                "preview": preview,
                "log": out.getvalue(),
            }
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class ExportLdRecapsView(View):
    """POST `/internal/cron/export-ld-recaps`.

    Writes Liquid Death's raw recap data into a branded "Spark Recaps" tab and
    (on a write) pins the tenant's recap-export config so the on-save signal +
    daily cron target that tab. Params: tenant_slug, sheet_url, tab (default
    "Spark Recaps"), year (optional), no_on_submit, dry_run.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        def _bool(name: str, default: bool = False) -> bool:
            raw = _get(name).lower()
            return raw in ("1", "true", "yes", "on") if raw else default

        cmd_args: list[str] = []
        for flag in ("tenant_slug", "sheet_url", "tab", "year"):
            val = _get(flag)
            if val:
                cmd_args += [f"--{flag.replace('_', '-')}", val]
        if _bool("no_on_submit", default=False):
            cmd_args.append("--no-on-submit")
        if not _bool("dry_run", default=False):
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("export_ld_recaps_to_sheet", *cmd_args, stdout=out)
        except Exception as exc:
            logger.exception("export-ld-recaps cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "exception": _concise_exc(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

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
class BackfillEventStateView(View):
    """POST `/internal/cron/backfill-event-state`.

    Stamp `event.state` for a tenant's events that have a NULL state FK, parsed
    from the event's address (then its name) via events.routing.extract_state_code,
    with an optional Photon geocode fallback for addresses with no parseable
    code. Fixes demos that can't map to an RMM territory (the Summary's
    'Unassigned' bucket) because they have no state.

    Params: tenant_slug (default liquid-death), apply (write; default dry-run),
    geocode (add the slower geocode fallback), limit (cap events processed —
    use to batch geocode runs and avoid timeouts).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from collections import Counter

        from events.models import Event, State
        from events.routing import extract_state_code
        from tenants.models import Tenant

        def _get(n: str) -> str:
            return (request.GET.get(n) or request.POST.get(n) or "").strip()

        def _bool(n: str) -> bool:
            return _get(n).lower() in ("1", "true", "yes", "on")

        slug = _get("tenant_slug") or "liquid-death"
        apply = _bool("apply")
        geocode = _bool("geocode")
        try:
            limit = int(_get("limit") or 0)
        except ValueError:
            limit = 0

        tenant = (
            Tenant.objects.filter(slug=slug).first()
            or Tenant.objects.filter(name__icontains="liquid death").first()
        )
        if tenant is None:
            return JsonResponse({"ok": False, "error": "no-tenant", "slug": slug}, status=404)

        states_by_code: dict = {}
        states_by_name: dict = {}
        for s in State.objects.all():
            if getattr(s, "code", None):
                states_by_code[s.code.upper()] = s
            if getattr(s, "name", None):
                states_by_name[s.name.lower()] = s

        photon = None
        if geocode:
            try:
                from utils.geocoding import photon_state_for_address as photon
            except Exception:
                photon = None

        qs = Event.objects.filter(tenant=tenant, state__isnull=True).only(
            "id", "name", "address"
        ).order_by("id")
        if limit:
            qs = qs[:limit]

        total = resolved = geocoded = unresolved = written = 0
        by_state: Counter = Counter()
        samples: list = []
        unresolved_samples: list = []

        for ev in qs:
            total += 1
            code = extract_state_code(getattr(ev, "address", None)) or extract_state_code(
                getattr(ev, "name", None)
            )
            st = states_by_code.get(code.upper()) if code else None
            via_geocode = False
            if st is None and photon is not None:
                try:
                    nm = photon(getattr(ev, "address", None))
                    if nm and nm.lower() in states_by_name:
                        st = states_by_name[nm.lower()]
                        via_geocode = True
                except Exception:
                    st = None
            if st is not None:
                resolved += 1
                if via_geocode:
                    geocoded += 1
                by_state[st.code.upper()] += 1
                if len(samples) < 40:
                    samples.append({
                        "event": (ev.name or "")[:55], "addr": (ev.address or "")[:60],
                        "state": st.code.upper(), "via": "geocode" if via_geocode else "address",
                    })
                if apply:
                    try:
                        ev.state = st
                        ev.save(update_fields=["state", "updated_at"])
                        written += 1
                    except Exception:
                        pass
            else:
                unresolved += 1
                if len(unresolved_samples) < 40:
                    unresolved_samples.append({
                        "event": (ev.name or "")[:55], "addr": (ev.address or "")[:75],
                    })

        return JsonResponse({
            "ok": True, "tenant": tenant.slug, "apply": apply, "geocode": geocode,
            "null_state_events": total, "resolved": resolved,
            "resolved_via_geocode": geocoded, "unresolved": unresolved, "written": written,
            "by_state": dict(by_state.most_common()),
            "resolved_samples": samples, "unresolved_samples": unresolved_samples,
        })

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class BuildPoliTabView(View):
    """POST `/internal/cron/build-poli-tab`.

    On the LD RMM planning workbook: duplicate the per-person scorecard tab
    (default 'Pat') as a new tab (default 'Poli') with its data-entry rows
    cleared, and add a parallel column to the MASTER monthly grid that mirrors
    the source's column (the National FM / Pat column) but points at the new
    tab — so it rolls into the existing MONTHLY TOTAL + YTD logic.

    The new column is inserted immediately BEFORE the source column so the
    MONTHLY TOTAL `SUM(C:H)` ranges and the YTD references auto-extend to
    include it (Sheets shifts in-range refs on column insert). The column is
    then copy/pasted from the source column (formulas + formatting) and a
    column-scoped find/replace repoints '<source>!' → '<new>!' and the header.

    Params: sheet_url, source_tab (default Pat), new_tab (default Poli),
    master_tab (default MASTER), data_start_row (default 19), apply (dry-run
    default). Idempotent: skips the duplicate if the tab exists and skips the
    MASTER column if a column already references the new tab.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        from utils.sheets_mirror import _col_letter, _service, extract_sheet_id

        def _get(n: str) -> str:
            return (request.GET.get(n) or request.POST.get(n) or "").strip()

        def _bool(n: str) -> bool:
            return _get(n).lower() in ("1", "true", "yes", "on")

        sheet_url = _get("sheet_url") or (
            "https://docs.google.com/spreadsheets/d/"
            "1W4F7X_vdW7d0SmthUvdxujBH2CahG0DaB53xBVr5q04/edit"
        )
        source_tab = _get("source_tab") or "Pat"
        new_tab = _get("new_tab") or "Poli"
        master_tab = _get("master_tab") or "MASTER"
        try:
            data_start = int(_get("data_start_row") or 19)
        except ValueError:
            data_start = 19
        apply = _bool("apply")
        # The MASTER header text for the source column (Pat's column is labeled
        # "NATIONAL FM"); the new column's header.
        source_header = _get("source_header") or "NATIONAL FM"
        new_header = _get("new_header") or new_tab.upper()
        # MASTER wiring is OFF by default: the MASTER monthly grid shares its
        # columns with the YTD table stacked above it, so inserting a region
        # column needs a layout call. Build the tab first; wire MASTER only when
        # explicitly asked (wire_master=1).
        wire_master = _bool("wire_master")
        # The YTD summary table's header row (shares columns with the monthly
        # grid). After the column insert it gets a blank gap; we shift its
        # displaced metrics back. The value row is assumed to be the next row.
        try:
            ytd_header_row = int(_get("ytd_header_row") or 15)
        except ValueError:
            ytd_header_row = 15

        sheet_id = extract_sheet_id(sheet_url)
        if not sheet_id:
            return JsonResponse({"ok": False, "error": "bad-sheet-url"}, status=400)
        svc = _service()
        if svc is None:
            return JsonResponse({"ok": False, "error": "no-credentials"}, status=503)

        def _props():
            meta = (
                svc.spreadsheets()
                .get(spreadsheetId=sheet_id,
                     fields="sheets.properties(title,sheetId,gridProperties)")
                .execute()
            )
            return {
                s["properties"]["title"]: s["properties"]
                for s in meta.get("sheets", [])
            }

        try:
            props = _props()

            # Delete-tabs mode: remove named redundant tabs (e.g. the pre-wire
            # MASTER backup snapshot + the abandoned "WIP (Poli)" stub once the
            # real Poli tab is live). Guarded — refuses to delete the live
            # MASTER / source / new tabs even if named. Honors dry-run (apply=0).
            del_names_raw = _get("delete_tabs")
            if del_names_raw:
                requested = [t.strip() for t in del_names_raw.split(",") if t.strip()]
                protected = {master_tab, source_tab, new_tab}
                to_delete, skipped_protected, not_found = [], [], []
                for name in requested:
                    if name in protected:
                        skipped_protected.append(name)
                    elif name in props:
                        to_delete.append(name)
                    else:
                        not_found.append(name)
                del_plan = {"requested": requested, "to_delete": to_delete,
                            "skipped_protected": skipped_protected,
                            "not_found": not_found, "protected": sorted(protected)}
                if not apply:
                    return JsonResponse({"ok": True, "dry_run": True,
                                         "delete_plan": del_plan})
                if not to_delete:
                    return JsonResponse({"ok": True, "deleted": [], **del_plan})
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [
                        {"deleteSheet": {"sheetId": props[name]["sheetId"]}}
                        for name in to_delete
                    ]},
                ).execute()
                return JsonResponse({"ok": True, "deleted": to_delete,
                                     "skipped_protected": skipped_protected,
                                     "not_found": not_found,
                                     "remaining_tabs": list(_props())})

            if source_tab not in props:
                return JsonResponse({"ok": False, "error": "source-tab-not-found",
                                     "source_tab": source_tab, "tabs": list(props)}, status=404)
            if master_tab not in props:
                return JsonResponse({"ok": False, "error": "master-tab-not-found",
                                     "master_tab": master_tab, "tabs": list(props)}, status=404)
            src_gid = props[source_tab]["sheetId"]
            master_gid = props[master_tab]["sheetId"]
            src_cols = props[source_tab]["gridProperties"].get("columnCount", 65)
            src_rows = props[source_tab]["gridProperties"].get("rowCount", 1011)

            # Locate the source column in MASTER (the one whose formulas
            # reference '<source_tab>!') by scanning the header band.
            band = (
                svc.spreadsheets().values()
                .get(spreadsheetId=sheet_id, range=f"'{master_tab}'!1:30",
                     valueRenderOption="FORMULA")
                .execute().get("values", [])
            )
            ref_token = f"{source_tab}!"
            src_col_idx = None
            ref_row_no = None
            for r_i, row in enumerate(band):
                for c_i, cell in enumerate(row):
                    if isinstance(cell, str) and ref_token in cell:
                        src_col_idx, ref_row_no = c_i, r_i + 1
                        break
                if src_col_idx is not None:
                    break

            poli_exists = new_tab in props
            already_wired = any(
                isinstance(c, str) and f"{new_tab}!" in c
                for row in band for c in row
            )

            plan = {
                "sheet_id": sheet_id, "source_tab": source_tab, "new_tab": new_tab,
                "master_tab": master_tab,
                "source_col_in_master": _col_letter(src_col_idx + 1) if src_col_idx is not None else None,
                "ref_row_sample": band[ref_row_no - 1] if ref_row_no else None,
                "poli_tab_exists": poli_exists, "master_already_wired": already_wired,
                "clear_range": f"'{new_tab}'!A{data_start}:{_col_letter(src_cols)}{src_rows}",
            }
            plan["wire_master"] = wire_master
            if wire_master and src_col_idx is None:
                return JsonResponse({"ok": False, "error": "source-col-not-found-in-master",
                                     "hint": f"no MASTER cell referenced '{ref_token}'", **plan}, status=422)

            if not apply:
                return JsonResponse({"ok": True, "dry_run": True, "plan": plan})

            # Revert: delete the MASTER column that holds the new tab's refs
            # (cleanly auto-reverts the SUM/YTD shifts + closes any gap). Used to
            # undo a partial wire. Does not touch the new tab.
            if _bool("revert"):
                del_idx = None
                for row in band:
                    for c_i, cell in enumerate(row):
                        if isinstance(cell, str) and f"{new_tab}!" in cell:
                            del_idx = c_i
                            break
                    if del_idx is not None:
                        break
                if del_idx is None:
                    return JsonResponse({"ok": True, "reverted": False,
                                         "note": "no MASTER column referenced the new tab"})
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [{"deleteDimension": {
                        "range": {"sheetId": master_gid, "dimension": "COLUMNS",
                                  "startIndex": del_idx, "endIndex": del_idx + 1},
                    }}]},
                ).execute()
                return JsonResponse({"ok": True, "reverted": True,
                                     "deleted_col": _col_letter(del_idx + 1)})

            # Repair-only: close the blank gap a column insert opened in the YTD
            # summary rows (shares columns with the grid) WITHOUT re-inserting.
            # Finds the new-tab column (= the gap) and shifts the YTD metrics to
            # its right back by one. Self-detecting; idempotent (no-op if no gap).
            if _bool("repair_ytd"):
                gap_idx = None
                for row in band:
                    for c_i, cell in enumerate(row):
                        if isinstance(cell, str) and f"{new_tab}!" in cell:
                            gap_idx = c_i
                            break
                    if gap_idx is not None:
                        break
                if gap_idx is None:
                    return JsonResponse({"ok": True, "repaired": False,
                                         "note": "no new-tab column found"})
                hdr = (
                    svc.spreadsheets().values()
                    .get(spreadsheetId=sheet_id,
                         range=f"'{master_tab}'!{ytd_header_row}:{ytd_header_row}",
                         valueRenderOption="FORMULA")
                    .execute().get("values", [[]])
                )
                cells = hdr[0] if hdr else []
                last = max((i for i, c in enumerate(cells) if c not in ("", None)),
                           default=-1)
                gap_at = bool(gap_idx < len(cells) and cells[gap_idx] in ("", None))
                if last <= gap_idx or not gap_at:
                    return JsonResponse({"ok": True, "repaired": False,
                                         "note": "no gap at the new-tab column",
                                         "ytd_header": cells})
                for r in (ytd_header_row, ytd_header_row + 1):
                    rv = (
                        svc.spreadsheets().values()
                        .get(spreadsheetId=sheet_id,
                             range=f"'{master_tab}'!{_col_letter(gap_idx + 2)}{r}:"
                                   f"{_col_letter(last + 1)}{r}",
                             valueRenderOption="FORMULA")
                        .execute().get("values", [[]])
                    )
                    block = (rv[0] if rv else [])
                    block = block + [""] * ((last - gap_idx) - len(block))
                    svc.spreadsheets().values().update(
                        spreadsheetId=sheet_id,
                        range=f"'{master_tab}'!{_col_letter(gap_idx + 1)}{r}",
                        valueInputOption="USER_ENTERED", body={"values": [block]},
                    ).execute()
                    svc.spreadsheets().values().update(
                        spreadsheetId=sheet_id,
                        range=f"'{master_tab}'!{_col_letter(last + 1)}{r}",
                        valueInputOption="USER_ENTERED", body={"values": [[""]]},
                    ).execute()
                after = (
                    svc.spreadsheets().values()
                    .get(spreadsheetId=sheet_id,
                         range=f"'{master_tab}'!{ytd_header_row}:{ytd_header_row}",
                         valueRenderOption="FORMULA")
                    .execute().get("values", [[]])
                )
                return JsonResponse({"ok": True, "repaired": True,
                                     "gap_col": _col_letter(gap_idx + 1),
                                     "ytd_header_after": after[0] if after else None})

            actions = []
            # 1) Duplicate the source scorecard tab → new tab.
            if not poli_exists:
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [{"duplicateSheet": {
                        "sourceSheetId": src_gid, "newSheetName": new_tab,
                    }}]},
                ).execute()
                actions.append(f"duplicated '{source_tab}' → '{new_tab}'")
                props = _props()
            new_gid = props[new_tab]["sheetId"]

            # 2) Clear the duplicated data-entry rows so it starts empty.
            svc.spreadsheets().values().clear(
                spreadsheetId=sheet_id,
                range=f"'{new_tab}'!A{data_start}:{_col_letter(src_cols)}{src_rows}",
            ).execute()
            actions.append(f"cleared data rows {data_start}+ in '{new_tab}'")

            # 3) Wire MASTER — insert a blank column immediately BEFORE the
            #    source column (so MONTHLY TOTAL SUM ranges + YTD refs auto-extend
            #    to include it), then fill it with the source column's formulas
            #    re-pointed to the new tab. We read+rewrite the formulas as TEXT
            #    (not copyPaste) so relative cell refs like F3 are NOT shifted —
            #    only the tab name + header are swapped.
            if wire_master and not already_wired:
                master_rows = props[master_tab]["gridProperties"].get("rowCount", 1036)
                # Safety net: snapshot MASTER before the structural surgery so a
                # mistake on the live dashboard is one-click recoverable.
                backup_name = f"{master_tab} (pre-{new_tab} backup)"
                if backup_name not in props:
                    svc.spreadsheets().batchUpdate(
                        spreadsheetId=sheet_id,
                        body={"requests": [{"duplicateSheet": {
                            "sourceSheetId": master_gid, "newSheetName": backup_name,
                        }}]},
                    ).execute()
                    actions.append(f"backed up '{master_tab}' → '{backup_name}'")
                svc.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [{"insertDimension": {
                        "range": {"sheetId": master_gid, "dimension": "COLUMNS",
                                  "startIndex": src_col_idx, "endIndex": src_col_idx + 1},
                        "inheritFromBefore": True,
                    }}]},
                ).execute()
                new_col = src_col_idx          # the blank inserted column
                src_now = src_col_idx + 1       # source column shifted right by 1
                src_letter = _col_letter(src_now + 1)
                new_letter = _col_letter(new_col + 1)

                col_vals = (
                    svc.spreadsheets().values()
                    .get(spreadsheetId=sheet_id,
                         range=f"'{master_tab}'!{src_letter}1:{src_letter}{master_rows}",
                         valueRenderOption="FORMULA")
                    .execute().get("values", [])
                )
                # Only carry the region-grid cells into the new column: the
                # source-tab refs (=Pat!…) and the block header. Everything else
                # in that column (e.g. the YTD-section formulas that share the
                # column) is left blank so we don't duplicate them.
                out_vals = []
                refs = 0
                for row in col_vals:
                    v = row[0] if row else ""
                    if isinstance(v, str) and (
                        f"{source_tab}!" in v or f"'{source_tab}'!" in v
                    ):
                        out_vals.append([
                            v.replace(f"'{source_tab}'!", f"'{new_tab}'!").replace(
                                f"{source_tab}!", f"{new_tab}!")
                        ])
                        refs += 1
                    elif isinstance(v, str) and v.strip().upper() == source_header.upper():
                        out_vals.append([new_header])
                    else:
                        out_vals.append([""])
                svc.spreadsheets().values().update(
                    spreadsheetId=sheet_id,
                    range=f"'{master_tab}'!{new_letter}1",
                    valueInputOption="USER_ENTERED",
                    body={"values": out_vals},
                ).execute()
                # (The inserted column inherits formatting from its left neighbor
                # via inheritFromBefore; we skip a copyPaste PASTE_FORMAT because
                # it can't paste across the merged header cells in this sheet.)
                actions.append(
                    f"inserted MASTER col {new_letter} mirroring {src_letter} "
                    f"→ '{new_tab}' ({refs} refs repointed)"
                )

                # 4) Repair the YTD summary table: the insert opened a blank gap
                #    in its header/value rows (it shares columns with the grid).
                #    Determine the span from the HEADER row, then shift BOTH the
                #    header and value rows by the same amount to close the gap.
                hdr = (
                    svc.spreadsheets().values()
                    .get(spreadsheetId=sheet_id,
                         range=f"'{master_tab}'!{ytd_header_row}:{ytd_header_row}",
                         valueRenderOption="FORMULA")
                    .execute().get("values", [[]])
                )
                hdr_cells = hdr[0] if hdr else []
                last = max((i for i, c in enumerate(hdr_cells) if c not in ("", None)),
                           default=-1)
                if last > new_col:  # there is a gap at new_col to close
                    for r in (ytd_header_row, ytd_header_row + 1):
                        rv = (
                            svc.spreadsheets().values()
                            .get(spreadsheetId=sheet_id,
                                 range=f"'{master_tab}'!{_col_letter(new_col + 2)}{r}:"
                                       f"{_col_letter(last + 1)}{r}",
                                 valueRenderOption="FORMULA")
                            .execute().get("values", [[]])
                        )
                        block = rv[0] if rv else []
                        block = block + [""] * ((last - new_col) - len(block))
                        svc.spreadsheets().values().update(
                            spreadsheetId=sheet_id,
                            range=f"'{master_tab}'!{_col_letter(new_col + 1)}{r}",
                            valueInputOption="USER_ENTERED",
                            body={"values": [block]},
                        ).execute()
                        svc.spreadsheets().values().update(
                            spreadsheetId=sheet_id,
                            range=f"'{master_tab}'!{_col_letter(last + 1)}{r}",
                            valueInputOption="USER_ENTERED",
                            body={"values": [[""]]},
                        ).execute()
                    actions.append(
                        f"closed YTD gap: shifted cols {_col_letter(new_col + 2)}-"
                        f"{_col_letter(last + 1)} ← 1 on rows "
                        f"{ytd_header_row}-{ytd_header_row + 1}")

                # 5) Read back the key MASTER rows so the result is verifiable.
                verify = (
                    svc.spreadsheets().values()
                    .get(spreadsheetId=sheet_id,
                         range=f"'{master_tab}'!{ytd_header_row}:{ref_row_no}",
                         valueRenderOption="FORMULA")
                    .execute().get("values", [])
                )
                plan["verify_rows"] = {
                    "ytd_header": verify[0] if verify else None,
                    "ref_row": verify[-1] if verify else None,
                }

            return JsonResponse({"ok": True, "apply": True, "new_gid": new_gid,
                                 "actions": actions, "plan": plan})
        except Exception as exc:  # noqa: BLE001
            logger.exception("build-poli-tab failed")
            return JsonResponse({"ok": False, "error": "failed",
                                 "exception": _concise_exc(exc)}, status=500)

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
    weeks later. Read-only apart from the per-cron alert throttle stamp.

    Designed for a frequent-ish GHA cron (every ~6h). Note: the wrapper in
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
class AuditRequestStatusesView(View):
    """POST `/internal/cron/audit-request-statuses` — requests with no status
    and tenants with no default status (`audit_request_statuses`).

    Params: tenant (slug or request_url_name; blank = all tenants), apply
    (restore Pending defaults + move today/future no-status requests to
    Pending; default dry-run). No emails, nothing approved. Secret-gated.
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
            call_command("audit_request_statuses", *cmd_args, stdout=out)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_request_statuses cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply, "log": out.getvalue()})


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
class AuditRoutingStateView(View):
    """POST `/internal/cron/audit-routing-state` — read-only old vs new
    routed state for recent Torch / LD routings (`audit_routing_state`).

    Params: days (default 60), limit (examples per section). Writes and
    sends nothing. Secret-gated.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(n: str) -> str:
            return (request.GET.get(n) or request.POST.get(n) or "").strip()

        cmd_args: list[str] = []
        if _get("days").isdigit():
            cmd_args += ["--days", _get("days")]
        if _get("limit").isdigit():
            cmd_args += ["--limit", _get("limit")]
        out = io.StringIO()
        try:
            call_command("audit_routing_state", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_routing_state cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "audit-routing-state"})


@method_decorator(csrf_exempt, name="dispatch")
class AuditTorchPlanBucketsView(View):
    """POST `/internal/cron/audit-torch-plan-buckets` — where Torch recaps
    land on field-marketing plans (`audit_torch_plan_buckets`).

    Params: since (YYYY-MM-DD), attach_missing=1, fix_event_types=1,
    attach ("custom:1867=REQ-MJM5; ..."), apply=1.
    Read-only unless apply plus a fix flag; then it only adds plan links /
    sets the program on plan events with no recap (never edits a recap).
    Sends nothing. Secret-gated.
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
        if _get("since"):
            cmd_args += ["--since", _get("since")]
        if _on("attach_missing"):
            cmd_args.append("--attach-missing")
        if _on("fix_event_types"):
            cmd_args.append("--fix-event-types")
        if _get("attach"):
            cmd_args += ["--attach", _get("attach")]
        if _on("apply"):
            cmd_args.append("--apply")
        out = io.StringIO()
        try:
            call_command("audit_torch_plan_buckets", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("audit_torch_plan_buckets cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "audit-torch-plan-buckets"})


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
    itself is the dedupe). Designed for an hourly GHA cron.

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
class SyncSheetStaffingView(View):
    """POST `/internal/cron/sync-sheet-staffing`.

    Fires `sync_sheet_staffing` — reads who the Google staffing sheets have
    on each shift and refreshes Spark's read-only mirror of it. Writes to no
    sheet and books nobody. Every-15-minutes GHA cron.

    Params: dry_run ("1"/"true"/"yes") — read and match, store nothing.
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        dry_run = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).lower() in ("1", "true", "yes", "on")
        out = io.StringIO()
        with cron_advisory_lock("sync-sheet-staffing") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command(
                    "sync_sheet_staffing", *(["--dry-run"] if dry_run else []), stdout=out
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Sheet staffing sync cron failed")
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
        return JsonResponse({"ok": True, "endpoint": "sync-sheet-staffing"})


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

        deny = _check_secret(request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "prebuild-feedback-themes"})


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

        deny = _check_secret(request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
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

        deny = _check_secret(request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "geocode-account-map"})


def _registered_views() -> dict[str, Any]:
    """Map URL path → view class. Lets `digest/urls.py` mount these
    without each one being re-exported explicitly.
    """
    return {
        "send-admin-digest": SendAdminDigestView,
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


@method_decorator(csrf_exempt, name="dispatch")
class ShiftOpsTickView(View):
    """POST `/internal/cron/shift-ops-tick`.

    Consolidated 10-minute shift-operations tick that runs the lightweight,
    idempotent shift reminder / alert / clock-sync checks sequentially on a
    single warm Cloud Run worker instead of firing 8-9 concurrent GitHub
    Actions workflows every 10-15 minutes.

    Records an individual ``digest.CronRun`` heartbeat for every sub-step so
    System Health and ``check-cron-health`` continue monitoring each job by
    its canonical name, and isolates errors per step so one failure never
    skips subsequent reminders.
    """

    async def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        import inspect
        from django.db import connections
        from django.http import QueryDict
        from digest.models import record_cron_run
        from staffing.cron import NoShowCascadeCronView
        from timeclock.cron import ClockLinksCronView
        from utils.db import run_offthread

        raw_dry = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).strip().lower()
        dry_run = raw_dry in ("1", "true", "yes", "on")

        steps: list[tuple[str, type[View], dict[str, str]]] = [
            ("activation-reminders", SendActivationRemindersView, {}),
            ("ambassador-job-reminders", SendAmbassadorJobRemindersView, {}),
            ("send-open-shift-alerts", SendOpenShiftAlertsView, {}),
            ("pre-shift-checklists", SendPreShiftChecklistsView, {}),
            ("shift-sms", SendShiftSmsView, {}),
            ("send-event-confirmations", SendEventConfirmationsView, {}),
            ("no-show-alerts", SendNoShowAlertsView, {}),
            ("noshow-cascade", NoShowCascadeCronView, {}),
            (
                "clock-links",
                ClockLinksCronView,
                {"action": "sync", "apply": "false" if dry_run else "true"},
            ),
        ]

        def _invoke_sync_step(view_fn, sub_req: HttpRequest) -> HttpResponse:
            for conn in connections.all(initialized_only=True):
                if not conn.in_atomic_block:
                    try:
                        if conn.connection is not None and not conn.is_usable():
                            conn.close()
                    except Exception:  # noqa: BLE001
                        conn.close()
            return view_fn(sub_req)

        results: dict[str, dict[str, Any]] = {}
        failed: list[str] = []

        for step_name, view_cls, extra_params in steps:
            sub = HttpRequest()
            sub.method = "POST"
            sub.path = f"/internal/cron/{step_name}"
            sub.META = dict(request.META)
            q = QueryDict(mutable=True)
            if dry_run:
                q["dry_run"] = "true"
            for k, v in extra_params.items():
                q[k] = v
            sub.GET = q
            sub._body = b""  # noqa: SLF001

            try:
                view_fn = view_cls.as_view()
                if inspect.iscoroutinefunction(view_fn) or getattr(
                    view_fn, "view_is_async", False
                ):
                    resp = await view_fn(sub)
                else:
                    resp = await run_offthread(_invoke_sync_step, view_fn, sub)
                status_code = int(getattr(resp, "status_code", 500) or 500)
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
                results[step_name] = {"status": status_code, "ok": ok}
                if not ok:
                    failed.append(step_name)

            try:
                await run_offthread(record_cron_run, step_name, status=status_code)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "shift-ops-tick could not record heartbeat for %s",
                    step_name,
                    exc_info=True,
                )

        return JsonResponse(
            {
                "ok": len(failed) == 0,
                "dry_run": dry_run,
                "failed": failed,
                "steps": results,
            },
            status=200 if not failed else 500,
        )

    async def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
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


@method_decorator(csrf_exempt, name="dispatch")
class SyncEventCalendarScheduleView(View):
    """POST `/internal/cron/sync-event-calendar-schedule` — dry-run by default.

    Reconciles a tenant's scheduled Requests/Events from its tab on Ignite's
    EVENT CALENDAR workbook (`sync_event_calendar_schedule`).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _get(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        tenant_slug = _get("tenant_slug")
        tab_gid = _get("tab_gid")
        if not tenant_slug or not tab_gid:
            return JsonResponse(
                {"ok": False, "error": "tenant_slug and tab_gid are required"},
                status=400,
            )

        cmd_args = ["--tenant-slug", tenant_slug, "--tab-gid", tab_gid]
        for param, flag in (
            ("sheet_id", "--sheet-id"),
            ("default_state", "--default-state"),
            ("timezone_code", "--timezone-code"),
            ("from_date", "--from-date"),
            ("exclude_rows", "--exclude-rows"),
        ):
            val = _get(param)
            if val:
                cmd_args += [flag, val]

        if _get("no_red_bg_skip").lower() in ("1", "true", "yes", "on"):
            cmd_args.append("--no-red-bg-skip")

        raw_apply = (_get("apply") or _get("execute")).lower()
        apply_it = raw_apply in ("1", "true", "yes", "on")
        if apply_it:
            cmd_args.append("--apply")

        out = io.StringIO()
        try:
            call_command("sync_event_calendar_schedule", *cmd_args, stdout=out)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync-event-calendar-schedule cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": _concise_exc(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": apply_it, "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)
