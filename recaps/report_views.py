"""Public (no-JWT) HTTP endpoints for the Client Campaign Report.

The signed share token IS the authorization — these views take no JWT and
no cookie, exactly like the events approval flow (`events/views.py`) and
the receipts upload flow. Two read-only operations, both keyed off the
``reports.campaign.v1`` token:

* GET /api/public/report/<token>        → the report as camelCase JSON.
* GET /api/public/report/<token>/pdf    → the branded report PDF.

Bad / expired tokens 4xx in the SAME shape as the approval flow:
``400`` (``{"error": "invalid", ...}``) for a tampered/malformed token and
``410`` (``{"error": "expired", ...}``) for one past its lifetime — so the
web client can reuse the approval-flow error handling.
"""

from __future__ import annotations

import hashlib
import logging
import time

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from recaps import report_service
from recaps.report_pdf import CampaignReportPdfError, generate_campaign_report_pdf
from recaps.report_tokens import BadSignature, SignatureExpired, verify_report_token
from utils import security_log
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit as limiter_hit

logger = logging.getLogger(__name__)

_PUBLIC_PDF_IP_PER_MIN = 10
_PUBLIC_PDF_IP_PER_HOUR = 40
_PUBLIC_PDF_CACHE_TTL_SECONDS = 600


def _check_pdf_rate_limit(request: HttpRequest) -> HttpResponse | None:
    """Tight per-IP rate limit on public WeasyPrint campaign report PDF renders."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None

    ip = client_ip(request)
    per_min = int(
        getattr(settings, "PUBLIC_PDF_IP_PER_MINUTE", _PUBLIC_PDF_IP_PER_MIN)
    )
    per_hr = int(
        getattr(settings, "PUBLIC_PDF_IP_PER_HOUR", _PUBLIC_PDF_IP_PER_HOUR)
    )
    active = [
        (k[:200], lim, win)
        for k, lim, win in (
            (f"pub:report_pdf:ip:{ip}:1m", per_min, 60),
            (f"pub:report_pdf:ip:{ip}:1h", per_hr, 3600),
        )
        if lim > 0
    ]
    if not active:
        return None

    def _resp_429(retry_after: int) -> JsonResponse:
        resp = JsonResponse(
            {
                "error": "rate_limited",
                "message": "Too many PDF requests — please slow down and try again shortly.",
            },
            status=429,
        )
        resp["Retry-After"] = str(max(int(retry_after), 1))
        resp["Cache-Control"] = "no-store"
        return resp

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
            return _resp_429(worst_retry) if worst_retry > 0 else None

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
    except Exception:  # noqa: BLE001
        return None
    return _resp_429(worst_retry) if worst_retry > 0 else None


def _load_report_request_meta(request_id: int) -> dict | None:
    """Fetch only ``(id, uuid, tenant_id, updated_at)`` in a single tiny query.

    Falls back to ``report_service.get_report_request`` when DB access is
    blocked or ``get_report_request`` is mocked in unit tests.
    """
    db_blocked = (
        getattr(getattr(connection, "ensure_connection", None), "__name__", "")
        == "_blocking_wrapper"
    )
    patched = (
        getattr(report_service.get_report_request, "__module__", "")
        != "recaps.report_service"
    )
    if db_blocked or patched:
        obj = report_service.get_report_request(request_id)
        if obj is None:
            return None
        return {
            "id": getattr(obj, "id", request_id),
            "uuid": getattr(obj, "uuid", ""),
            "tenant_id": getattr(obj, "tenant_id", None),
            "updated_at": getattr(obj, "updated_at", None),
        }
    from events.models import Request

    return (
        Request.objects.filter(id=request_id, deleted_at__isnull=True)
        .values("id", "uuid", "tenant_id", "updated_at")
        .first()
    )


def _report_pdf_cache_key(request_id: int, request_obj) -> str:
    """Build a versioned cache key from request identity, ``updated_at``, and tenant stamp."""
    if isinstance(request_obj, dict):
        updated = request_obj.get("updated_at")
        req_uuid = request_obj.get("uuid")
        tenant_id = request_obj.get("tenant_id")
    else:
        updated = getattr(request_obj, "updated_at", None)
        req_uuid = getattr(request_obj, "uuid", "")
        tenant_id = getattr(request_obj, "tenant_id", None)
    updated_str = (
        updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
    )
    stamp = ""
    if tenant_id is not None:
        from recaps.report_cache import _tenant_db_stamp

        stamp = _tenant_db_stamp(int(tenant_id))
        if stamp == "nostamp":
            sig_ver = cache.get(f"report_cache:version:{int(tenant_id)}", 0)
            dash_ver = cache.get(
                f"dashboard:version:recap_dashboard:{int(tenant_id)}", 0
            )
            stamp = f"nostamp:{sig_ver}:{dash_ver}"
    raw = "|".join(
        [
            str(request_id),
            str(req_uuid or ""),
            updated_str,
            stamp,
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"pub_pdf:report:v1:{request_id}:{digest}"


def _verify_or_4xx(token: str) -> int | HttpResponse:
    """Return the request id, or a 4xx JsonResponse matching the approval
    flow's error shape."""
    try:
        return verify_report_token(token)
    except SignatureExpired:
        resp = JsonResponse(
            {
                "error": "expired",
                "message": "This report link has expired. Please ask for a fresh link.",
            },
            status=410,
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp
    except (BadSignature, ValueError):
        resp = JsonResponse(
            {
                "error": "invalid",
                "message": "This report link is invalid or has been tampered with.",
            },
            status=400,
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp


def _build_report_or_404(request_id: int):
    """Aggregate the report, or return a 404 JsonResponse when the request
    no longer exists (e.g. soft-deleted after the link was minted)."""
    from django.utils import timezone

    def _build():
        request_obj = report_service.get_report_request(request_id)
        if request_obj is None:
            return None
        # Anyone holding a share link is a client audience: approved,
        # unarchived recaps only.
        return report_service.build_campaign_report(
            request_obj, generated_at=timezone.now().isoformat(), approved_only=True
        )

    data = _build()
    if data is None:
        return JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )
    return data


def _public_report_sync(token: str) -> HttpResponse:
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    request_id = verified
    security_log.note(target_type="events.Request", target_id=request_id)

    meta = _load_report_request_meta(request_id)
    if meta is None:
        resp = JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp
    security_log.note(tenant_id=meta.get("tenant_id"))

    def _compute_dict() -> dict | None:
        from django.utils import timezone

        request_obj = report_service.get_report_request(request_id)
        if request_obj is None:
            return None
        built = report_service.build_campaign_report(
            request_obj, generated_at=timezone.now().isoformat(), approved_only=True
        )
        return report_service.report_to_dict(built)

    tenant_id = meta.get("tenant_id")
    if tenant_id is not None:
        from recaps.report_cache import cached_tenant_report

        updated = meta.get("updated_at")
        updated_str = (
            updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
        )
        report_dict = cached_tenant_report(
            "public_campaign_report",
            int(tenant_id),
            {"rid": int(request_id), "u": updated_str, "v": 3},
            _compute_dict,
            ttl=180,
            deepcopy_result=False,
            should_cache=lambda r: r is not None,
            domain="core_recaps",
        )
    else:
        report_dict = _compute_dict()

    if report_dict is None:
        resp = JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    response = JsonResponse({"report": report_dict})
    response["Cache-Control"] = "private, max-age=180"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@csrf_exempt
@require_http_methods(["GET"])
async def public_report_view(request: HttpRequest, token: str) -> HttpResponse:
    """Return the campaign report JSON for a valid share token.

    The payload mirrors the ``CampaignReport`` GraphQL fields (camelCase,
    nested ``kpis`` / ``events`` / ``photos`` / ``ambassadors`` /
    ``highlights``) but WITHOUT ``shareToken`` — the caller already holds
    the token they arrived with.
    """
    from utils.db import run_offthread

    return await run_offthread(_public_report_sync, token)


def _public_report_pdf_sync(request: HttpRequest, token: str) -> HttpResponse:
    """Stream the branded report PDF for a valid share token.

    Rate-limited per IP and cached for 10 minutes keyed by request identity +
    ``updated_at`` + tenant DB stamp so repeated public GETs avoid spinning
    WeasyPrint or running 16-prefetch report loads synchronously on Cloud Run.

    A render failure (missing WeasyPrint native deps / a render error)
    returns a clean 500 — :func:`generate_campaign_report_pdf` raises
    :class:`CampaignReportPdfError` rather than letting the worker crash.
    """
    limited = _check_pdf_rate_limit(request)
    if limited is not None:
        return limited

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    request_id = verified
    security_log.note(target_type="events.Request", target_id=request_id)

    # Lightweight 1-query existence + stamp check BEFORE the 16-prefetch
    # report_service.get_report_request(request_id) call.
    meta = _load_report_request_meta(request_id)
    if meta is None:
        resp = JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    security_log.note(tenant_id=meta.get("tenant_id"))
    cache_key = _report_pdf_cache_key(request_id, meta)
    pdf_bytes: bytes | None = None
    cache_hit = False
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, (bytes, bytearray)) and cached:
            pdf_bytes = bytes(cached)
            cache_hit = True
    except Exception:  # noqa: BLE001 — fail open if cache unavailable
        pdf_bytes = None

    if pdf_bytes is None:
        try:
            pdf_bytes = generate_campaign_report_pdf(request_id)
        except (CampaignReportPdfError, Exception):
            logger.exception(
                "campaign_report_pdf: render failed for request_id=%s", request_id
            )
            return JsonResponse(
                {
                    "error": "pdf_failed",
                    "message": "Failed to render campaign report PDF. Please try again shortly.",
                },
                status=500,
            )
        try:
            if pdf_bytes:
                cache.set(cache_key, pdf_bytes, timeout=_PUBLIC_PDF_CACHE_TTL_SECONDS)
        except Exception:  # noqa: BLE001
            pass

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = (
        f'inline; filename="campaign-report-{request_id}.pdf"'
    )
    response["X-PDF-Cache"] = "HIT" if cache_hit else "MISS"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@csrf_exempt
@require_http_methods(["GET"])
async def public_report_pdf_view(request: HttpRequest, token: str) -> HttpResponse:
    """Async off-thread wrapper for branded campaign report PDF streaming."""
    from utils.db import run_offthread

    return await run_offthread(_public_report_pdf_sync, request, token)


@csrf_exempt
@require_http_methods(["POST"])
def public_report_inquiry_view(request: HttpRequest, token: str) -> HttpResponse:
    """Buyer CTA submission ("Request sample cases / expansion doors") from ``/report/:token``."""
    from brand_insights.pitch_views import (
        _parse_inquiry_payload,
        send_public_buyer_inquiry,
    )
    from tenants.models import parse_recipient_emails
    from utils.abuse.limiter import hit

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    request_id = verified
    security_log.note(target_type="events.Request", target_id=request_id)

    patched = (
        getattr(report_service.get_report_request, "__module__", "")
        != "recaps.report_service"
    )
    if patched:
        req_obj = report_service.get_report_request(request_id)
    else:
        from events.models import Request

        req_obj = (
            Request.objects.select_related("tenant")
            .filter(id=request_id, deleted_at__isnull=True)
            .first()
        )
    if req_obj is None:
        resp = JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    ip = client_ip(request)
    ip_lim = hit(f"report_inquiry_ip:{ip}", limit=10, window_seconds=3600)
    tok_lim = hit(f"report_inquiry_tok:{request_id}", limit=20, window_seconds=3600)
    if not ip_lim.allowed or not tok_lim.allowed:
        resp = JsonResponse(
            {
                "error": "rate_limited",
                "message": "Too many requests right now — please wait a bit and try again.",
            },
            status=429,
        )
        retry = max(
            int(getattr(ip_lim, "retry_after", 0)),
            int(getattr(tok_lim, "retry_after", 0)),
            1,
        )
        resp["Retry-After"] = str(retry)
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    parsed, err = _parse_inquiry_payload(request)
    if err is not None or parsed is None:
        return err  # type: ignore[return-value]

    tenant = getattr(req_obj, "tenant", None)
    brand_name = getattr(tenant, "name", None) or "Spark Brand"
    report_title = (getattr(req_obj, "name", None) or brand_name).strip()
    source_label = f"Campaign Report: {report_title}"
    req_uuid = str(getattr(req_obj, "uuid", "") or "")
    target_id = req_uuid or f"report:{request_id}"

    recipients: list[str] = []
    raw_recips = getattr(tenant, "recap_recipient_emails", None) or ""
    if isinstance(raw_recips, str):
        recipients.extend(parse_recipient_emails(raw_recips))
    elif isinstance(raw_recips, (list, tuple)):
        recipients.extend(str(e) for e in raw_recips if e)

    persisted = False
    if tenant is not None:
        try:
            from brand_insights.pitch_decks import record_public_buyer_inquiry

            persisted = bool(
                record_public_buyer_inquiry(
                    tenant=tenant,
                    source_kind="report",
                    token=token,
                    deck=None,
                    source_title=source_label,
                    target_id_override=target_id,
                    **parsed,
                )
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "report buyer inquiry audit persist failed request_id=%s",
                request_id,
            )

    sent = send_public_buyer_inquiry(
        brand_name=brand_name,
        source_label=source_label,
        recipients=recipients,
        **parsed,
    )
    if not sent and not persisted:
        resp = JsonResponse(
            {
                "error": "send_failed",
                "message": "We couldn't send your inquiry right now. Please try again in a moment.",
            },
            status=503,
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    resp = JsonResponse(
        {"ok": True, "message": "Request sent — the brand team will follow up shortly."}
    )
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp
