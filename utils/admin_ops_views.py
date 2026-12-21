"""Ignite-admin REST endpoints for workspace preview, regional rosters, and ops health.

Mounted at ``/api/admin/ops/`` (strictly gated to Ignite platform admins via
``user_grants_ignite_admin``; zero DB migrations; zero GraphQL schema drift):

  - ``POST /api/admin/ops/workspace-preview``
      Seed or purge outbound-suppressed preview data for any tenant via
      ``tenants.workspace_preview``.
  - ``GET/POST /api/admin/ops/field-markets``
      Read or update structured regional Field Marketing markets & manager
      rosters stored on ``Tenant.checkin_markets``.
  - ``GET /api/admin/ops/system-ops-summary``
      Compact read-only snapshot combining ``RecapPhotoTag`` vision queue
      health (tagged / excluded / unreadable) and cross-tenant ops queue totals.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from typing import Any

from django.db.models import Count, Q
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from strawberry.relay import from_base64

from photo_library.models import RecapPhotoTag
from recaps.report_cache import invalidate_tenant_reports
from tenants.brand_kit_studio import _authenticated_user
from tenants.models import Tenant
from tenants.workspace_preview import purge_workspace_preview, seed_workspace_preview
from utils.db import run_offthread
from utils.graphql.permissions import user_grants_ignite_admin
from utils.ops_triage_views import _build_triage_querysets

logger = logging.getLogger(__name__)

_KEY_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _no_store(payload: dict[str, Any], *, status: int = 200) -> JsonResponse:
    resp = JsonResponse(payload, status=status)
    resp["Cache-Control"] = "private, no-store"
    return resp


def _require_admin(request: HttpRequest) -> tuple[Any | None, JsonResponse | None]:
    user = _authenticated_user(request)
    if user is None:
        return None, _no_store(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )
    if not user_grants_ignite_admin(user):
        return None, _no_store(
            {"ok": False, "error": "forbidden", "message": "Ignite admin access required."},
            status=403,
        )
    return user, None


def _parse_json_body(request: HttpRequest) -> dict[str, Any]:
    if not request.body:
        return {}
    try:
        parsed = json.loads(request.body.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def _resolve_tenant_ref(raw_ref: str | int | None) -> Tenant | None:
    """Resolve a tenant by Relay global ID, numeric pk, or exact slug/request_url_name."""
    text = str(raw_ref or "").strip()
    if not text:
        return None
    if text.isdigit():
        return Tenant.objects.filter(pk=int(text)).first()
    try:
        _type, decoded_id = from_base64(text)
        if decoded_id and decoded_id.isdigit():
            found = Tenant.objects.filter(pk=int(decoded_id)).first()
            if found is not None:
                return found
    except Exception:  # noqa: BLE001 — fall through to exact slug lookup
        logger.debug("admin_ops: tenant ref %r is not a numeric Relay ID", text)
    return (
        Tenant.objects.filter(Q(slug__iexact=text) | Q(request_url_name__iexact=text))
        .order_by("id")
        .first()
    )


def _slug_key(raw: str) -> str:
    return _KEY_CLEAN_RE.sub("-", (raw or "").strip().lower()).strip("-")


def normalize_market_roster(raw: Any) -> list[dict[str, str]]:
    """Normalize ``Tenant.checkin_markets`` into editable structured rows."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            label = item.strip()
            key = _slug_key(label)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "key": key,
                    "label": label,
                    "managerName": "",
                    "managerEmail": "",
                    "managerPhone": "",
                }
            )
            continue
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("name") or "").strip()
        key = _slug_key(str(item.get("key") or item.get("slug") or label))
        if not key or not label or key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "key": key,
                "label": label,
                "managerName": str(item.get("managerName") or item.get("manager") or "").strip()[:120],
                "managerEmail": str(item.get("managerEmail") or item.get("email") or "").strip()[:180],
                "managerPhone": str(item.get("managerPhone") or item.get("phone") or "").strip()[:40],
            }
        )
    return out


def _serialize_photo_library_health() -> dict[str, Any]:
    status_rows = list(
        RecapPhotoTag.objects.values("status").annotate(count=Count("pk"))
    )
    by_status = {row["status"]: int(row["count"] or 0) for row in status_rows}
    excluded_reasons_qs = (
        RecapPhotoTag.objects.filter(
            status__in=[RecapPhotoTag.STATUS_EXCLUDED, RecapPhotoTag.STATUS_UNREADABLE]
        )
        .values("status", "excluded_reason")
        .annotate(count=Count("pk"))
        .order_by("-count", "status", "excluded_reason")[:10]
    )
    excluded_reasons = [
        {
            "status": str(row["status"] or ""),
            "reason": str(row["excluded_reason"] or "unspecified"),
            "count": int(row["count"] or 0),
        }
        for row in excluded_reasons_qs
    ]
    return {
        "tagged": by_status.get(RecapPhotoTag.STATUS_TAGGED, 0),
        "excluded": by_status.get(RecapPhotoTag.STATUS_EXCLUDED, 0),
        "unreadable": by_status.get(RecapPhotoTag.STATUS_UNREADABLE, 0),
        "excludedReasons": excluded_reasons,
    }


def _serialize_ops_queue_totals() -> dict[str, int]:
    now = timezone.now()
    cutoff72 = now - timedelta(hours=72)
    cutoff24 = now - timedelta(hours=24)
    approval_qs, legacy_recap_qs, custom_recap_qs, walkup_qs, receipt_qs = (
        _build_triage_querysets(cutoff72=cutoff72, cutoff24=cutoff24)
    )
    tenant_ids: set[int] = set()
    approvals = overdue_approvals = 0
    for row in approval_qs:
        tenant_ids.add(int(row["tenant_id"]))
        approvals += int(row["pending"] or 0)
        overdue_approvals += int(row["overdue"] or 0)

    recaps = overdue_recaps = 0
    for qs in (legacy_recap_qs, custom_recap_qs):
        for row in qs:
            tid = row.get("event__tenant_id")
            if tid is None:
                tid = row.get("tenant_id")
            if tid is None:
                continue
            tenant_ids.add(int(tid))
            recaps += int(row["pending"] or 0)
            overdue_recaps += int(row["overdue"] or 0)

    walkups = 0
    for row in walkup_qs:
        tenant_ids.add(int(row["tenant_id"]))
        walkups += int(row["pending"] or 0)

    receipts = awaiting_payout = 0
    for row in receipt_qs:
        tenant_ids.add(int(row["tenant_id"]))
        receipts += int(row["pending"] or 0)
        awaiting_payout += int(row["awaiting_payout"] or 0)

    return {
        "brandsWithPending": len(tenant_ids),
        "approvals": approvals,
        "overdueApprovals72h": overdue_approvals,
        "recaps": recaps,
        "overdueRecaps24h": overdue_recaps,
        "walkups": walkups,
        "receipts": receipts,
        "awaitingPayoutReceipts": awaiting_payout,
    }


def _admin_workspace_preview_sync(request: HttpRequest) -> JsonResponse:
    """Seed or purge outbound-suppressed preview data for any tenant."""
    user, denied = _require_admin(request)
    if denied is not None:
        return denied

    body = _parse_json_body(request)
    tenant = _resolve_tenant_ref(body.get("tenantId") or body.get("tenant"))
    if tenant is None:
        return _no_store({"ok": False, "error": "tenant_not_found", "message": "Brand not found."}, status=404)

    mode = str(body.get("mode") or "seed").strip().lower()
    apply = bool(body.get("apply", False))
    if mode not in ("seed", "purge"):
        return _no_store(
            {"ok": False, "error": "invalid_mode", "message": "Mode must be 'seed' or 'purge'."},
            status=400,
        )

    if mode == "purge":
        counts = purge_workspace_preview(tenant, creator=user, apply=apply)
        return _no_store({"ok": True, "mode": "purge", "apply": apply, "tenant": tenant.slug, "counts": counts})

    summary = seed_workspace_preview(tenant, creator=user, apply=apply)
    return _no_store({"ok": True, "mode": "seed", **summary})


@csrf_exempt
@require_POST
async def admin_workspace_preview_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for seeding or purging workspace preview data."""
    return await run_offthread(_admin_workspace_preview_sync, request)


def _admin_field_markets_sync(request: HttpRequest) -> JsonResponse:
    """Read or update structured regional Field Marketing rosters on ``Tenant.checkin_markets``."""
    _user, denied = _require_admin(request)
    if denied is not None:
        return denied

    if request.method == "GET":
        raw_ref = request.GET.get("tenantId") or request.GET.get("tenant")
        tenant = _resolve_tenant_ref(raw_ref)
        if tenant is None:
            return _no_store({"ok": False, "error": "tenant_not_found", "message": "Brand not found."}, status=404)
        return _no_store(
            {
                "ok": True,
                "tenantSlug": tenant.slug,
                "markets": normalize_market_roster(tenant.checkin_markets),
            }
        )

    body = _parse_json_body(request)
    tenant = _resolve_tenant_ref(body.get("tenantId") or body.get("tenant"))
    if tenant is None:
        return _no_store({"ok": False, "error": "tenant_not_found", "message": "Brand not found."}, status=404)

    raw_markets = body.get("markets")
    if not isinstance(raw_markets, list):
        return _no_store(
            {"ok": False, "error": "invalid_markets", "message": "Expected a list of markets."},
            status=400,
        )

    cleaned = normalize_market_roster(raw_markets)
    if len(cleaned) > 50:
        return _no_store(
            {"ok": False, "error": "too_many_markets", "message": "Limit 50 markets per brand."},
            status=400,
        )

    # Store plain strings only when no manager details are present, keeping
    # walk-up market chips backward-compatible for retail-only brands.
    has_roster = any(
        row["managerName"] or row["managerEmail"] or row["managerPhone"]
        for row in cleaned
    )
    tenant.checkin_markets = cleaned if has_roster else [row["label"] for row in cleaned]
    tenant.save(update_fields=["checkin_markets"])
    invalidate_tenant_reports(tenant.id)
    return _no_store({"ok": True, "tenantSlug": tenant.slug, "markets": cleaned})


@csrf_exempt
@require_http_methods(["GET", "POST"])
async def admin_field_markets_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for regional Field Marketing market rosters."""
    return await run_offthread(_admin_field_markets_sync, request)


def _admin_system_ops_summary_sync(request: HttpRequest) -> JsonResponse:
    """Return photo-library vision tagging health and cross-tenant ops queue totals."""
    _user, denied = _require_admin(request)
    if denied is not None:
        return denied

    try:
        photo_health = _serialize_photo_library_health()
    except Exception:  # noqa: BLE001 — degrade gracefully if photo_library isn't populated
        logger.warning("admin_ops: photo library health summary failed", exc_info=True)
        photo_health = {
            "tagged": 0,
            "excluded": 0,
            "unreadable": 0,
            "excludedReasons": [],
        }

    try:
        ops_queue = _serialize_ops_queue_totals()
    except Exception:  # noqa: BLE001
        logger.warning("admin_ops: ops queue summary failed", exc_info=True)
        ops_queue = {
            "brandsWithPending": 0,
            "approvals": 0,
            "overdueApprovals72h": 0,
            "recaps": 0,
            "overdueRecaps24h": 0,
            "walkups": 0,
            "receipts": 0,
            "awaitingPayoutReceipts": 0,
        }

    return _no_store(
        {
            "ok": True,
            "photoLibrary": photo_health,
            "opsQueue": ops_queue,
        }
    )


@csrf_exempt
@require_GET
async def admin_system_ops_summary_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for system ops health summary."""
    return await run_offthread(_admin_system_ops_summary_sync, request)


def _admin_ba_reliability_sync(request: HttpRequest) -> JsonResponse:
    """Staff-only unified BA reliability scorecard (``GET /api/admin/ba-reliability``)."""
    _user, denied = _require_admin(request)
    if denied is not None:
        return denied

    raw_tenant = (
        request.GET.get("tenantId")
        or request.GET.get("tenant")
        or request.GET.get("tenantUuid")
        or ""
    ).strip()
    tenant = _resolve_tenant_ref(raw_tenant) if raw_tenant else None
    if raw_tenant and tenant is None:
        return _no_store(
            {"ok": False, "error": "tenant_not_found", "message": "Brand not found."},
            status=404,
        )

    try:
        days = max(1, min(int(request.GET.get("days") or 90), 365))
    except (TypeError, ValueError):
        days = 90
    try:
        limit = max(1, min(int(request.GET.get("limit") or 100), 500))
    except (TypeError, ValueError):
        limit = 100

    from ambassadors.reliability import build_unified_ba_reliability_scorecard

    rows = build_unified_ba_reliability_scorecard(
        tenant_id=tenant.id if tenant is not None else None,
        days=days,
        limit=limit,
    )
    return _no_store(
        {
            "ok": True,
            "days": days,
            "tenantSlug": tenant.slug if tenant is not None else None,
            "count": len(rows),
            "rows": rows,
        }
    )


@csrf_exempt
@require_http_methods(["GET"])
async def admin_ba_reliability_view(request: HttpRequest) -> JsonResponse:
    """Async off-thread wrapper for the staff-only BA reliability scorecard."""
    return await run_offthread(_admin_ba_reliability_sync, request)
