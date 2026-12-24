"""Scheduled digest, reminder, and notification cron views.

Extracted from ``digest.cron_views`` to keep the monolith manageable. Every
view class is re-exported from ``digest.cron_views`` and dispatches
``call_command`` and ``cron_advisory_lock`` through ``digest.cron_views`` so
existing unit-test patches and ``digest.urls`` routes remain unchanged.
"""

from __future__ import annotations

import io
import logging

from django.db import close_old_connections
from django.db.utils import InterfaceError, OperationalError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from digest.cron_core import _check_secret, locked_answer

logger = logging.getLogger(__name__)


def _call_command(*args, **kwargs):
    from digest import cron_views

    return cron_views.call_command(*args, **kwargs)


def _cron_advisory_lock(lock_name: str, **options: bool):
    from digest import cron_views

    return cron_views.cron_advisory_lock(lock_name, **options)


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
            _call_command("send_admin_digest", *cmd_args, stdout=out)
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
        with _cron_advisory_lock("send-executive-summary", needed=not dry_run) as acquired:
            if not acquired:
                # The first try is still working through the brands.
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("send_executive_summary", *cmd_args, stdout=out)
            except Exception as exc:  # noqa: BLE001 — surface to caller
                # Some brands failed. A retry only sends what did not go out.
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
            _call_command("send_new_gig_digest", *cmd_args, stdout=out)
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
            _call_command("send_recap_reminders", *cmd_args, stdout=out)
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
            _call_command("notify_payments_sent", *cmd_args, stdout=out)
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

    Fires `send_document_expiry_reminders` — sends each BA one reminder a day
    for documents expiring within N days, and marks already-expired docs.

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
            with _cron_advisory_lock("send-document-expiry-reminders", needed=not dry_run) as acquired:
                if not acquired:
                    return locked_answer()
                _call_command("send_document_expiry_reminders", *cmd_args, stdout=out)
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
      - resend: "1" / "true" / "yes" — send a tenant's report again although
        it already has this month's. Requires tenant.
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
        resend = _bool("resend", default=False)
        if resend and not tenant:
            return JsonResponse(
                {"ok": False, "error": "resend requires tenant"}, status=400
            )

        # No args -> command defaults to the prior complete month, which is
        # exactly what a 1st-of-month run wants.
        cmd_args: list[str] = []
        if dry_run:
            cmd_args.append("--dry-run")
        if tenant:
            cmd_args.extend(["--tenant", str(tenant)])
        if month:
            cmd_args.extend(["--month", str(month)])
        if resend:
            cmd_args.append("--resend")

        out = io.StringIO()
        try:
            with _cron_advisory_lock(
                "send-scheduled-client-reports", needed=not (dry_run or tenant)
            ) as acquired:
                if not acquired:
                    return locked_answer()
                _call_command("send_scheduled_client_reports", *cmd_args, stdout=out)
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
            _call_command("send_activation_reminders", *cmd_args, stdout=out)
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
            _call_command("send_pre_shift_checklists", *cmd_args, stdout=out)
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
            with _cron_advisory_lock("ambassador-job-reminders", needed=not dry_run) as acquired:
                if not acquired:
                    return locked_answer()
                _call_command("send_ambassador_job_reminders", *cmd_args, stdout=out)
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
            _call_command("send_recap_nudges", *cmd_args, stdout=out)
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
        with _cron_advisory_lock("walkup-draft-reminders") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("send_walkup_draft_reminders", *cmd_args, stdout=out)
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

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "walkup-draft-reminders"})


@method_decorator(csrf_exempt, name="dispatch")
class SendOpenShiftAlertsView(View):
    """POST `/internal/cron/send-open-shift-alerts`.

    Fires `send_open_shift_alerts` — pushes eligible BAs when a shift is
    dropped (an OpenShift opens up). Runs off-request because there's no RQ
    worker in prod and the fan-out shouldn't block the drop mutation; each
    person is told about an OpenShift once, however often this runs.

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
            with _cron_advisory_lock("send-open-shift-alerts", needed=not dry_run) as acquired:
                if not acquired:
                    return locked_answer()
                try:
                    _call_command("send_open_shift_alerts", *cmd_args, stdout=out)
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
                    _call_command("send_open_shift_alerts", *cmd_args, stdout=out)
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
      - as_of: ISO date or datetime (Pacific time unless it says otherwise)
        the digest window ends at (match a past Monday).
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
            with _cron_advisory_lock(
                "send-client-weekly-digest", needed=not (dry_run or tenant)
            ) as acquired:
                if not acquired:
                    return locked_answer()
                _call_command("send_client_weekly_digest", *cmd_args, stdout=out)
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


