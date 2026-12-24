"""Repair, backfill, audit, and dump maintenance cron views.

Extracted from ``digest.cron_views`` to keep the monolith manageable. Every
view class is re-exported from ``digest.cron_views`` and dispatches
``call_command``, ``cron_advisory_lock``, and ``_run_dry_run_command`` through
``digest.cron_views`` so existing unit-test patches and ``digest.urls`` routes
remain unchanged.
"""

from __future__ import annotations

import io
import json
import logging

from django.core.management.base import CommandError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from digest.cron_core import _check_secret, _concise_exc, locked_answer

logger = logging.getLogger(__name__)


def _call_command(*args, **kwargs):
    from digest import cron_views

    return cron_views.call_command(*args, **kwargs)


def _cron_advisory_lock(lock_name: str, **options: bool):
    from digest import cron_views

    return cron_views.cron_advisory_lock(lock_name, **options)


def _delegated_dry_run_command(*args, **kwargs):
    from digest import cron_views

    return cron_views._run_dry_run_command(*args, **kwargs)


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
            _call_command(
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
            _call_command(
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
            _call_command(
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
            _call_command(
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
            _call_command(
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
            _call_command("backfill_request_rmm_routing", stdout=out, **cmd_kwargs)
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
            _call_command(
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
            _call_command("backfill_girlbeer_receipts", stdout=out, **kwargs)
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
        nothing, and a week gets one email. Used by the weekly scheduled run.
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
            with _cron_advisory_lock("audit-tenant-onboarding", needed=execute or notify) as acquired:
                if not acquired:
                    return locked_answer()
                _call_command(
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
            _call_command("audit_tenant_consumers", stdout=out, **kwargs)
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
            _call_command("audit_tenant_account_spend", stdout=out, **kwargs)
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
            _call_command("dump_tenant_receipts", stdout=out, **kwargs)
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
            _call_command("audit_client_submissions", stdout=out, **kwargs)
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
            _call_command("dump_field_sampling", stdout=out, **kwargs)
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
            _call_command("export_recap_fields", stdout=out, **kwargs)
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
            _call_command("audit_legacy_recaps", stdout=out, **kwargs)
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
            _call_command("audit_access_misuse", stdout=out, **kwargs)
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
            _call_command("audit_number_fixes", stdout=out, **kwargs)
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
            _call_command("backfill_recap_retailers", stdout=out, **kwargs)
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
            _call_command("backfill_store_recap_names", stdout=out, **kwargs)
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

        kwargs: dict[str, object] = {"tenant": _str("tenant") or "keee-torch-thc"}
        for key in ("since", "until", "focus_since"):
            if _str(key):
                kwargs[key] = _str(key)
        if _str("no_csv").lower() in ("1", "true", "yes", "on"):
            kwargs["no_csv"] = True

        out = io.StringIO()
        try:
            _call_command("audit_torch_recaps", stdout=out, **kwargs)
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
        with _cron_advisory_lock("audit-brand-group-sheet-config") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("audit_brand_group_sheet_config", stdout=out, **kwargs)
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
            _call_command("audit_ld_tracker_sync", stdout=out, **kwargs)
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
            _call_command("backfill_torch_public_form_sheet", stdout=out, **kwargs)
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
            _call_command("audit_ba_accounts", *cmd_args, stdout=out)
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
            _call_command("sync_tenant_to_sheet", *cmd_args, stdout=out)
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
                    nm = photon(str(getattr(ev, "address", None) or ""))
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
                        logger.warning(
                            "Failed saving backfilled state for event=%s",
                            getattr(ev, "id", None),
                            exc_info=True,
                        )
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
            _call_command("audit_request_statuses", *cmd_args, stdout=out)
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
            _call_command("audit_routing_state", *cmd_args, stdout=out)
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
            _call_command("audit_torch_plan_buckets", *cmd_args, stdout=out)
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


