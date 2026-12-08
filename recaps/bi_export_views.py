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

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.http import require_GET

from recaps.data_portability import (
    BRAND_ONLY_DATASETS,
    VALID_DATASETS,
    build_client_dataset_table,
    is_provider_agency_only_user,
    render_dataset_csv,
    verify_bi_feed_token,
)

logger = logging.getLogger(__name__)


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
        return tenant, None

    # 2. Spark MCP OAuth Bearer token
    auth_header = (request.META.get("HTTP_AUTHORIZATION") or "").strip()
    if auth_header.lower().startswith("bearer "):
        raw_bearer = auth_header[7:].strip()
        if raw_bearer:
            try:
                from spark_mcp.access import authenticate_bearer

                conn = authenticate_bearer(raw_bearer)
                if conn is not None and getattr(conn, "tenant_id", None):
                    tenant = Tenant.objects.filter(id=conn.tenant_id).first()
                    if tenant is not None:
                        conn_user = getattr(conn, "user", None)
                        if dataset in BRAND_ONLY_DATASETS and is_provider_agency_only_user(
                            conn_user, tenant.id
                        ):
                            return None, JsonResponse(
                                {
                                    "ok": False,
                                    "error": "Outside field agencies cannot export consolidated brand POS or rebate datasets.",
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
    if dataset in BRAND_ONLY_DATASETS and is_provider_agency_only_user(user, tenant.id):
        return None, JsonResponse(
            {
                "ok": False,
                "error": "Outside field agencies cannot export consolidated brand POS or rebate datasets.",
            },
            status=403,
        )
    return tenant, None


@require_GET
def bi_csv_export_view(request: HttpRequest, dataset: str) -> HttpResponse:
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

    start_d = _parse_date(request.GET.get("start_date") or request.GET.get("startDate"))
    end_d = _parse_date(request.GET.get("end_date") or request.GET.get("endDate"))
    raw_states = (request.GET.get("states") or "").strip()
    raw_chains = (request.GET.get("chains") or "").strip()
    states = [s.strip() for s in raw_states.split(",") if s.strip()] if raw_states else None
    chains = [c.strip() for c in raw_chains.split(",") if c.strip()] if raw_chains else None

    headers, rows = build_client_dataset_table(
        tenant, ds, start=start_d, end=end_d, states=states, chains=chains
    )
    csv_body = render_dataset_csv(headers, rows)
    slug = (tenant.slug or "brand").strip() or "brand"
    resp = HttpResponse(csv_body, content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{slug}-{ds}.csv"'
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp
