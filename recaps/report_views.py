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


def _report_pdf_cache_key(request_id: int, request_obj) -> str:
    """Build a versioned cache key from request identity + ``updated_at``."""
    updated = getattr(request_obj, "updated_at", None)
    updated_str = updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
    raw = "|".join(
        [
            str(request_id),
            str(getattr(request_obj, "uuid", "") or ""),
            updated_str,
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
        return JsonResponse(
            {
                "error": "expired",
                "message": "This report link has expired. Please ask for a fresh link.",
            },
            status=410,
        )
    except (BadSignature, ValueError):
        return JsonResponse(
            {
                "error": "invalid",
                "message": "This report link is invalid or has been tampered with.",
            },
            status=400,
        )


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


@csrf_exempt
@require_http_methods(["GET"])
def public_report_view(request: HttpRequest, token: str) -> HttpResponse:
    """Return the campaign report JSON for a valid share token.

    The payload mirrors the ``CampaignReport`` GraphQL fields (camelCase,
    nested ``kpis`` / ``events`` / ``photos`` / ``ambassadors`` /
    ``highlights``) but WITHOUT ``shareToken`` — the caller already holds
    the token they arrived with.
    """
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    request_id = verified

    request_obj = report_service.get_report_request(request_id)
    if request_obj is None:
        return JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )

    def _compute_dict() -> dict:
        from django.utils import timezone

        built = report_service.build_campaign_report(
            request_obj, generated_at=timezone.now().isoformat(), approved_only=True
        )
        return report_service.report_to_dict(built)

    tenant_id = getattr(request_obj, "tenant_id", None)
    if tenant_id is not None:
        from recaps.report_cache import cached_tenant_report

        updated = getattr(request_obj, "updated_at", None)
        updated_str = (
            updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
        )
        report_dict = cached_tenant_report(
            "public_campaign_report",
            int(tenant_id),
            {"rid": int(request_id), "u": updated_str},
            _compute_dict,
            ttl=180,
            deepcopy_result=False,
        )
    else:
        report_dict = _compute_dict()

    response = JsonResponse({"report": report_dict})
    response["Cache-Control"] = "private, max-age=180"
    return response


@csrf_exempt
@require_http_methods(["GET"])
def public_report_pdf_view(request: HttpRequest, token: str) -> HttpResponse:
    """Stream the branded report PDF for a valid share token.

    Rate-limited per IP and cached for 10 minutes keyed by request identity +
    ``updated_at`` so repeated public GETs avoid spinning WeasyPrint
    synchronously on Cloud Run.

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

    # Cheap existence check before paying for a render, so a stale link to
    # a deleted request 404s instead of 500-ing inside the PDF builder.
    request_obj = report_service.get_report_request(request_id)
    if request_obj is None:
        return JsonResponse(
            {"error": "not_found", "message": "Report not found."}, status=404
        )

    cache_key = _report_pdf_cache_key(request_id, request_obj)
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
        except CampaignReportPdfError as exc:
            logger.exception(
                "campaign_report_pdf: render failed for request_id=%s", request_id
            )
            return JsonResponse(
                {"error": "pdf_failed", "message": str(exc)}, status=500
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
    return response
