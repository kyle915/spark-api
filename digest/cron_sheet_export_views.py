"""Sheet sync, export, report, and tracker diagnostic cron views.

Extracted from ``digest.cron_views`` to keep the monolith manageable. Every
view class is re-exported from ``digest.cron_views`` and dispatches
``call_command`` and ``cron_advisory_lock`` through ``digest.cron_views`` so
existing unit-test patches and ``digest.urls`` routes remain unchanged.
"""

from __future__ import annotations

import io
import json
import logging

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
        with _cron_advisory_lock("export-recaps-to-sheet") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("export_recaps_to_sheet", *cmd_args, stdout=out)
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
        with _cron_advisory_lock("export-ld-summary") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("export_ld_summary_to_sheet", *cmd_args, stdout=out)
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
            _call_command("describe_sheet_tabs", *cmd_args, stdout=out)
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
            _call_command("add_ld_others_row", stdout=out, **kwargs)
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
            _call_command("explain_request_mirror", stdout=out, **kwargs)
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
            _call_command("sync_tenant_to_sheet", *cmd_args, stdout=out)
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
        # Two runs at once would both find the row missing and both add it.
        with _cron_advisory_lock("reconcile-tracker-rows") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("reconcile_tracker_rows", stdout=out, **kwargs)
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
            _call_command("fix_ld_orphan_log_rows", stdout=out, **kwargs)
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
            _call_command("export_expense_receipts", stdout=out, **kwargs)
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
            _call_command("build_torch_combined_tab", stdout=out, **kwargs)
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
            _call_command("flatten_torch_sheet", stdout=out, **kwargs)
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
            _call_command("reflow_torch_sheet", stdout=out, **kwargs)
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
            _call_command("diagnose_torch_sheet", stdout=out, **kwargs)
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
            _call_command("export_recap_pdf", stdout=out, **kwargs)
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
            _call_command("add_ld_type_rows", stdout=out, **kwargs)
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
            _call_command("fix_ld_kpi_totals", *cmd_args, stdout=out)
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
class WeeklyMileageReportView(View):
    """POST `/internal/cron/weekly-mileage-report`.

    Emails the prior Mon-Sun week's mileage reimbursement summary + CSV
    (weekly_mileage_report command). Scheduled Mondays 13:00 UTC; params:
    week_ending (Sunday YYYY-MM-DD, sends that week again), dry_run.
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
            with _cron_advisory_lock("weekly-mileage-report", needed=not (dry_run or week_ending)) as acquired:
                if not acquired:
                    return locked_answer()
                _call_command("weekly_mileage_report", *cmd_args, stdout=out)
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
        with _cron_advisory_lock("export-ld-recaps") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command("export_ld_recaps_to_sheet", *cmd_args, stdout=out)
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
            assert svc is not None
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
                assert src_col_idx is not None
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
class SyncSheetStaffingView(View):
    """POST `/internal/cron/sync-sheet-staffing`.

    Fires `sync_sheet_staffing` — reads who the Google staffing sheets have
    on each shift and refreshes Spark's read-only mirror of it. Writes to no
    sheet and books nobody. Every-15-minutes GHA cron.

    Params: dry_run ("1"/"true"/"yes") — read and match, store nothing.
    """

    def _run_sync(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        dry_run = (
            request.GET.get("dry_run") or request.POST.get("dry_run") or ""
        ).lower() in ("1", "true", "yes", "on")
        out = io.StringIO()
        with _cron_advisory_lock("sync-sheet-staffing") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                _call_command(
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

        return await run_offthread(self._run_sync, request)

    async def get(self, request: HttpRequest) -> HttpResponse:
        from utils.db import run_offthread

        deny = await run_offthread(_check_secret, request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "sync-sheet-staffing"})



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
            _call_command("sync_event_calendar_schedule", *cmd_args, stdout=out)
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
