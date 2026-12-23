"""Authenticated read-only BI CSV Feeds: ``GET /api/exports/v1/<dataset>.csv``.

Supported datasets: ``recaps``, ``stores``, ``skus``, ``shelf``, ``pos``, ``rebates``.

Authentication (3 sanctioned read-only paths):
1. ``?token=<signed_bi_feed_token>`` (signed via ``mintBiFeedToken`` for direct
   Google Sheets ``=IMPORTDATA(...)``, Looker Studio, Power BI, Tableau feeds)
2. ``Authorization: Bearer <spark_mcp_oauth_token>`` (Spark MCP OAuth connection)
3. ``Authorization: JWT <token>`` or Django session (with ``?tenant_id=`` for staff)

Approved-only, strictly tenant-scoped, ZERO BA PII and ZERO shopper PII.
"""

from __future__ import annotations

import logging
from datetime import date

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from recaps.data_portability import (
    VALID_DATASETS,
    build_client_dataset_table,
    is_provider_agency_only_user,
    render_dataset_csv,
    verify_bi_feed_token,
)
from utils import security_log
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit as limiter_hit

logger = logging.getLogger(__name__)

_BI_EXPORT_IP_PER_MIN = 30
_BI_EXPORT_IP_PER_HOUR = 240
_BI_EXPORT_TOKEN_PER_MIN = 30
_BI_EXPORT_TOKEN_PER_HOUR = 240


def _bi_rate_limit_429(retry_after: int) -> JsonResponse:
    resp = JsonResponse(
        {
            "ok": False,
            "error": "rate_limited",
            "message": "Too many export requests — please slow down and try again shortly.",
        },
        status=429,
    )
    resp["Retry-After"] = str(max(int(retry_after), 1))
    resp["Cache-Control"] = "no-store"
    return resp


def _check_bi_export_rate_limit(request: HttpRequest) -> HttpResponse | None:
    """Enforce per-IP and per-token rate limits on BI CSV exports."""
    import hashlib
    import time

    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None

    ip = client_ip(request)
    ip_min = int(getattr(settings, "BI_EXPORT_IP_PER_MINUTE", _BI_EXPORT_IP_PER_MIN))
    ip_hr = int(getattr(settings, "BI_EXPORT_IP_PER_HOUR", _BI_EXPORT_IP_PER_HOUR))
    tok_min = int(
        getattr(settings, "BI_EXPORT_TOKEN_PER_MINUTE", _BI_EXPORT_TOKEN_PER_MIN)
    )
    tok_hr = int(
        getattr(settings, "BI_EXPORT_TOKEN_PER_HOUR", _BI_EXPORT_TOKEN_PER_HOUR)
    )

    rules: list[tuple[str, int, int]] = [
        (f"pub:bi_export:ip:{ip}:1m", ip_min, 60),
        (f"pub:bi_export:ip:{ip}:1h", ip_hr, 3600),
    ]
    raw_token = (
        (request.GET.get("token") or "").strip()
        or (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    )
    if raw_token:
        tok_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()[:16]
        rules.extend(
            [
                (f"pub:bi_export:tok:{tok_hash}:1m", tok_min, 60),
                (f"pub:bi_export:tok:{tok_hash}:1h", tok_hr, 3600),
            ]
        )

    active = [(k[:200], lim, win) for k, lim, win in rules if lim > 0]
    if not active:
        return None

    db_blocked = (
        getattr(getattr(connection, "ensure_connection", None), "__name__", "")
        == "_blocking_wrapper"
    )
    degraded = db_blocked
    worst_retry = 0
    if not db_blocked:
        for key, lim, win in active:
            try:
                res = limiter_hit(key, lim, win)
            except Exception:  # noqa: BLE001
                degraded = True
                break
            if res.degraded:
                degraded = True
                break
            if not res.allowed and res.retry_after > worst_retry:
                worst_retry = res.retry_after
        if not degraded:
            return _bi_rate_limit_429(worst_retry) if worst_retry > 0 else None

    now = time.time()
    worst_retry = 0
    try:
        for key, lim, win in active:
            bucket = int(now // win)
            retry_after = int((bucket + 1) * win - now) + 1
            ckey = f"rl:v1:{key}:{bucket}"
            if cache.add(ckey, 1, timeout=win + 5):
                count = 1
            else:
                try:
                    count = int(cache.incr(ckey))
                except Exception:  # noqa: BLE001
                    count = int(cache.get(ckey) or 0) + 1
                    cache.set(ckey, count, timeout=win + 5)
            if count > lim and retry_after > worst_retry:
                worst_retry = retry_after
    except Exception:  # noqa: BLE001 — fail open if cache errors
        return None
    return _bi_rate_limit_429(worst_retry) if worst_retry > 0 else None


def _is_bi_export_denied_for_user(user, tenant_id: int) -> bool:
    """Deny BI CSV exports for outside field-agency and distributor-scoped users.

    Ignite admins are never restricted.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    from events.distributor_scope import _is_ignite_admin, user_distributor_ids

    if _is_ignite_admin(user):
        return False
    return bool(
        is_provider_agency_only_user(user, tenant_id)
        or user_distributor_ids(user, tenant_id)
    )


def _parse_date(raw: str | None) -> date | None:
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _resolve_tenant_for_bi_request(request: HttpRequest, *, dataset: str):
    """Return ``(tenant, error_response)`` via signed token, MCP Bearer, or JWT."""
    from tenants.models import Tenant

    security_log.note(action=dataset)
    # 1. Signed BI feed token (?token=...)
    feed_token = (request.GET.get("token") or "").strip()
    if feed_token:
        tid = verify_bi_feed_token(feed_token)
        if tid is None:
            return None, JsonResponse(
                {"ok": False, "error": "Invalid, expired, or revoked BI feed token."}, status=401
            )
        tenant = Tenant.objects.filter(id=tid).first()
        if tenant is None:
            return None, JsonResponse({"ok": False, "error": "Brand not found."}, status=404)
        security_log.note(tenant_id=tenant.pk, source="feed_link")
        return tenant, None

    # 2. Spark MCP OAuth Bearer token
    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    if auth_header.lower().startswith("bearer "):
        try:
            from spark_mcp.access import authenticate_bearer

            bearer_res = authenticate_bearer(auth_header)
            conn = getattr(bearer_res, "connection", None)
            if conn is not None and getattr(conn, "tenant_id", None):
                tenant = Tenant.objects.filter(id=conn.tenant_id).first()
                if tenant is not None:
                    conn_user = getattr(conn, "user", None)
                    security_log.note_person(conn_user, tenant_id=tenant.pk, source="connector")
                    security_log.note(connection_id=conn.pk)
                    if _is_bi_export_denied_for_user(conn_user, tenant.id):
                        return None, JsonResponse(
                            {
                                "ok": False,
                                "error": "Outside field agencies and distributor accounts cannot export consolidated brand BI datasets.",
                            },
                            status=403,
                        )
                    return tenant, None
        except Exception:  # noqa: BLE001
            logger.debug("BI export MCP bearer check skipped", exc_info=True)

    # 3. Standard Spark JWT / Django session auth
    from brand_chat.service import resolve_tenant
    from brand_chat.views import _authenticated_user

    user = _authenticated_user(request)
    if user is None:
        return None, JsonResponse(
            {"ok": False, "error": "Authentication required."}, status=401
        )
    req_tid = (request.GET.get("tenant_id") or request.GET.get("tenantId") or "").strip() or None
    tenant = resolve_tenant(user, req_tid)
    if tenant is None:
        return None, JsonResponse(
            {"ok": False, "error": "No authorized brand in scope."}, status=403
        )
    security_log.note_person(user, tenant_id=tenant.pk, source="app")
    if _is_bi_export_denied_for_user(user, tenant.id):
        return None, JsonResponse(
            {
                "ok": False,
                "error": "Outside field agencies and distributor accounts cannot export consolidated brand BI datasets.",
            },
            status=403,
        )
    return tenant, None


def _handle_bi_csv_export(request: HttpRequest, dataset: str) -> HttpResponse:
    from events.retailer_aliases import accepted_alias_map
    from events.retailer_names import current_retailers
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    limited = _check_bi_export_rate_limit(request)
    if limited is not None:
        return limited

    ds = (dataset or "").strip().lower()
    if ds not in VALID_DATASETS:
        return JsonResponse(
            {
                "ok": False,
                "error": f"Unknown dataset '{ds}'. Expected one of: {', '.join(sorted(VALID_DATASETS))}.",
            },
            status=404,
        )

    tenant, err_resp = _resolve_tenant_for_bi_request(request, dataset=ds)
    if err_resp is not None or tenant is None:
        return err_resp or JsonResponse({"ok": False, "error": "Unauthorized."}, status=401)
    if not (request.GET.get("token") or "").strip():
        req_user = getattr(request, "user", None)
        if _is_bi_export_denied_for_user(req_user, tenant.id):
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Outside field agencies and distributor accounts cannot export consolidated brand BI datasets.",
                },
                status=403,
            )

    start_d = _parse_date(request.GET.get("start_date") or request.GET.get("startDate"))
    end_d = _parse_date(request.GET.get("end_date") or request.GET.get("endDate"))
    raw_states = (request.GET.get("states") or "").strip()
    raw_chains = (request.GET.get("chains") or "").strip()
    states = [s.strip() for s in raw_states.split(",") if s.strip()] if raw_states else None
    chains = [c.strip() for c in raw_chains.split(",") if c.strip()] if raw_chains else None

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    if norm_chains:
        # A saved feed address keeps the name a retailer had when it was made.
        norm_chains = current_retailers(norm_chains, accepted_alias_map(tenant.id))
    cache_params = {
        "start": start_d.isoformat() if start_d else None,
        "end": end_d.isoformat() if end_d else None,
        "states": norm_states or None,
        "chains": norm_chains or None,
    }

    def _build_csv() -> str:
        headers, rows = build_client_dataset_table(
            tenant,
            ds,
            start=start_d,
            end=end_d,
            states=norm_states or None,
            chains=norm_chains or None,
        )
        return render_dataset_csv(headers, rows)

    bi_domain = (
        "shelf_readings"
        if ds == "shelf"
        else ("pilot_pos" if ds in {"pos", "rebates"} else "core_recaps")
    )
    csv_body = cached_tenant_report(
        f"bi_csv:{ds}",
        tenant.id,
        cache_params,
        _build_csv,
        ttl=300,
        deepcopy_result=False,
        domain=bi_domain,
    )
    # Lines after the heading. A few more than the rows when an answer has a
    # line break in it.
    security_log.note(rows=max(csv_body.count("\n") - 1, 0))
    slug = (tenant.slug or "brand").strip() or "brand"
    resp = HttpResponse(csv_body, content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{slug}-{ds}.csv"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _handle_bi_recaps_xlsx_export(request: HttpRequest) -> HttpResponse:
    import re

    from brand_chat.views import _authenticated_user
    from events.distributor_scope import _is_ignite_admin
    from events.retailer_aliases import accepted_alias_map
    from events.retailer_names import current_retailers
    from recaps.raw_excel_export import build_raw_recaps_xlsx
    from utils.graphql.territory import normalize_chains, normalize_states

    limited = _check_bi_export_rate_limit(request)
    if limited is not None:
        return limited

    tenant, err_resp = _resolve_tenant_for_bi_request(request, dataset="recaps")
    if err_resp is not None or tenant is None:
        return err_resp or JsonResponse({"ok": False, "error": "Unauthorized."}, status=401)

    using_feed_token = bool((request.GET.get("token") or "").strip())
    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    using_mcp_bearer = auth_header.lower().startswith("bearer ")
    resolved_user = None
    if not using_feed_token and not using_mcp_bearer:
        resolved_user = _authenticated_user(request)
        if _is_bi_export_denied_for_user(resolved_user, tenant.id):
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Outside field agencies and distributor accounts cannot export consolidated brand recaps.",
                },
                status=403,
            )

    # Default strictly client-safe & approved-only for every caller.
    raw_cs = (request.GET.get("client_safe") or request.GET.get("clientSafe") or "1").strip().lower()
    wants_internal = raw_cs in {"0", "false", "no"}
    is_admin = bool(resolved_user is not None and _is_ignite_admin(resolved_user))
    client_safe = True if (not is_admin or not wants_internal) else False

    start_d = _parse_date(request.GET.get("start_date") or request.GET.get("startDate"))
    end_d = _parse_date(request.GET.get("end_date") or request.GET.get("endDate"))
    raw_states = (request.GET.get("states") or "").strip()
    raw_chains = (request.GET.get("chains") or "").strip()
    states = [s.strip() for s in raw_states.split(",") if s.strip()] if raw_states else None
    chains = [c.strip() for c in raw_chains.split(",") if c.strip()] if raw_chains else None
    event_type = (request.GET.get("event_type") or request.GET.get("eventType") or "").strip() or None
    retailer = (request.GET.get("retailer") or "").strip() or None

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    if norm_chains:
        # A saved feed address keeps the name a retailer had when it was made.
        norm_chains = current_retailers(norm_chains, accepted_alias_map(tenant.id))
    xlsx_bytes = build_raw_recaps_xlsx(
        tenant,
        start=start_d,
        end=end_d,
        states=norm_states or None,
        chains=norm_chains or None,
        client_safe=client_safe,
        approved_only=True if client_safe else (
            (request.GET.get("approved_only") or "1").strip().lower() not in {"0", "false", "no"}
        ),
        event_type=event_type,
        retailer=retailer,
    )

    raw_slug = (tenant.slug or "brand").strip() or "brand"
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw_slug).strip("-") or "brand"
    if start_d and end_d:
        range_part = f"{start_d.isoformat()}-to-{end_d.isoformat()}"
    elif start_d:
        range_part = f"from-{start_d.isoformat()}"
    elif end_d:
        range_part = f"through-{end_d.isoformat()}"
    else:
        range_part = "all-dates"
    mode = "approved-recaps" if client_safe else "recaps-internal"
    filename = f"{slug}-{mode}-{range_part}.xlsx"

    resp = HttpResponse(
        xlsx_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@require_GET
async def bi_csv_export_view(request: HttpRequest, dataset: str) -> HttpResponse:
    from utils.db import run_offthread

    return await run_offthread(_handle_bi_csv_export, request, dataset)


@require_GET
async def bi_recaps_xlsx_export_view(request: HttpRequest) -> HttpResponse:
    from utils.db import run_offthread

    return await run_offthread(_handle_bi_recaps_xlsx_export, request)
