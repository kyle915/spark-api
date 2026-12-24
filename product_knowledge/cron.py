"""Cron endpoints for BA product knowledge (``X-Cron-Secret`` gated).

* ``/internal/cron/refresh-product-knowledge`` — ``action=list`` returns the
  brand ids to refresh; ``action=refresh&tenant=<id>[&scope=…][&dry_run=1]``
  refreshes one brand; ``action=refresh_all[&limit=5][&scope=…][&dry_run=1]``
  refreshes a bounded batch of active brands (oldest-refreshed first) under a
  Postgres advisory lock so Cloud Scheduler ticks perform real refreshes.
* ``/internal/cron/set-brand-websites`` — ``map`` = JSON object of tenant
  id/slug/name → website; dry run unless ``apply=true``.
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
import io
import json
import logging
import time

from django.core.management import call_command
from django.db.models import Max
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views import View

from digest.cron_views import _check_secret, _concise_exc, cron_advisory_lock

logger = logging.getLogger(__name__)

_DEFAULT_REFRESH_ALL_LIMIT = 5
_MAX_REFRESH_ALL_LIMIT = 25
# No other brand is started after this. One brand may take four minutes
# (CRON_BUDGET_SECONDS) and Cloud Run ends a request after 15.
_REFRESH_ALL_SECONDS = 600


def _param(request: HttpRequest, name: str) -> str:
    return (request.GET.get(name) or request.POST.get(name) or "").strip()


def _flag(request: HttpRequest, name: str) -> bool:
    return _param(request, name).lower() in ("1", "true", "yes", "on")


class RefreshProductKnowledgeView(View):
    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        action = _param(request, "action") or "refresh"
        if action == "list":
            from product_knowledge.refresh import tenants_to_refresh

            return JsonResponse({"ok": True, "tenants": tenants_to_refresh()})
        if action == "refresh_all":
            return self._refresh_all(request)
        if action != "refresh":
            return JsonResponse({"ok": False, "error": "invalid-action"}, status=400)
        tenant = _param(request, "tenant")
        if not tenant.isdigit():
            return JsonResponse({"ok": False, "error": "tenant-required"}, status=400)
        scope = _param(request, "scope") or "all"
        args = ["--tenant", tenant, "--scope", scope]
        if _flag(request, "dry_run"):
            args.append("--dry-run")
        out = io.StringIO()
        with cron_advisory_lock(f"refresh-product-knowledge:{tenant}") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})
            try:
                call_command("refresh_product_knowledge", *args, stdout=out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("refresh-product-knowledge failed tenant=%s", tenant)
                return JsonResponse(
                    {
                        "ok": False,
                        "error": "command-failed",
                        "detail": _concise_exc(exc),
                        "log": out.getvalue(),
                    },
                    status=500,
                )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def _refresh_all(self, request: HttpRequest) -> HttpResponse:
        """Refresh a bounded batch of active tenants, oldest-refreshed first."""
        raw_limit = _param(request, "limit")
        batch_limit = _DEFAULT_REFRESH_ALL_LIMIT
        if raw_limit:
            try:
                batch_limit = max(1, min(int(raw_limit), _MAX_REFRESH_ALL_LIMIT))
            except ValueError:
                return JsonResponse({"ok": False, "error": "invalid-limit"}, status=400)

        scope = _param(request, "scope") or "all"
        dry_run = _flag(request, "dry_run")

        with cron_advisory_lock("refresh-product-knowledge") as acquired:
            if not acquired:
                return JsonResponse({"ok": True, "skipped": "locked"})

            from product_knowledge.models import KnowledgeRefresh
            from product_knowledge.refresh import tenants_to_refresh
            from tenants.models import ARCHIVED_NAME_PREFIX, Tenant

            candidate_ids = list(tenants_to_refresh())
            if not candidate_ids:
                return JsonResponse(
                    {
                        "ok": True,
                        "action": "refresh_all",
                        "dry_run": dry_run,
                        "refreshed": [],
                        "errors": [],
                        "total_candidates": 0,
                        "limit": batch_limit,
                    }
                )

            # Restrict to active (non-archived) tenants when DB is available.
            try:
                active_ids = list(
                    Tenant.objects.filter(id__in=candidate_ids)
                    .exclude(name__istartswith=ARCHIVED_NAME_PREFIX)
                    .values_list("id", flat=True)
                )
            except Exception:  # noqa: BLE001
                active_ids = candidate_ids

            # Order never-refreshed tenants first, then oldest last-refreshed.
            last_by_tenant: dict[int, datetime | None] = {}
            if active_ids:
                try:
                    for row in (
                        KnowledgeRefresh.objects.filter(tenant_id__in=active_ids)
                        .values("tenant_id")
                        .annotate(last_started=Max("started_at"))
                    ):
                        last_by_tenant[int(row["tenant_id"])] = row["last_started"]
                except Exception:  # noqa: BLE001
                    last_by_tenant = {}

            epoch_min = datetime.min.replace(tzinfo=dt_timezone.utc)
            ordered = sorted(
                active_ids,
                key=lambda tid: (
                    last_by_tenant.get(int(tid)) is not None,
                    last_by_tenant.get(int(tid)) or epoch_min,
                    int(tid),
                ),
            )
            selected = ordered[:batch_limit]

            refreshed: list[dict] = []
            errors: list[dict] = []
            started = time.monotonic()
            for tid in selected:
                if time.monotonic() - started > _REFRESH_ALL_SECONDS:
                    break
                out = io.StringIO()
                cmd_args = ["--tenant", str(tid), "--scope", scope]
                if dry_run:
                    cmd_args.append("--dry-run")
                try:
                    with cron_advisory_lock(f"refresh-product-knowledge:{tid}") as free:
                        if not free:
                            continue  # somebody started this brand by hand
                        call_command("refresh_product_knowledge", *cmd_args, stdout=out)
                    refreshed.append({"tenant_id": int(tid), "log": out.getvalue().strip()})
                except Exception as exc:  # noqa: BLE001
                    logger.exception("refresh-product-knowledge batch failed tenant=%s", tid)
                    errors.append(
                        {
                            "tenant_id": int(tid),
                            "error": _concise_exc(exc),
                            "log": out.getvalue().strip(),
                        }
                    )

            return JsonResponse(
                {
                    "ok": len(errors) == 0,
                    "action": "refresh_all",
                    "dry_run": dry_run,
                    "refreshed": refreshed,
                    "errors": errors,
                    "total_candidates": len(active_ids),
                    "limit": batch_limit,
                },
                status=200 if not errors else 500,
            )

    def get(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        return JsonResponse({"ok": True, "endpoint": "refresh-product-knowledge"})


class SetBrandWebsitesView(View):
    def post(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny
        raw = _param(request, "map")
        try:
            mapping = json.loads(raw or "{}")
        except ValueError:
            return JsonResponse({"ok": False, "error": "invalid-json"}, status=400)
        if not isinstance(mapping, dict) or not mapping:
            return JsonResponse({"ok": False, "error": "map-required"}, status=400)
        from product_knowledge.management.commands.set_brand_websites import apply_map

        apply = _flag(request, "apply")
        rows = apply_map(mapping, apply=apply)
        return JsonResponse({"ok": True, "dry_run": not apply, "rows": rows})
