"""Public (no-JWT) HTTP endpoints for a shared invoice.

The signed share token IS the authorization — these views take no JWT and no
cookie, exactly like the events approval flow (``events/views.py``), the
receipts upload flow, and the campaign-report flow
(``recaps/report_views.py``). Two read-only operations, both keyed off the
``billing.invoice.v1`` token:

* GET /api/public/invoice/<token>        → the invoice as camelCase JSON.
* GET /api/public/invoice/<token>/pdf    → the branded invoice PDF.

Bad / expired tokens 4xx in the SAME shape as the other public flows:
``400`` (``{"error": "invalid", ...}``) for a tampered/malformed token and
``410`` (``{"error": "expired", ...}``) for one past its lifetime.
"""

from __future__ import annotations

import hashlib
import logging
import time
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from billing import models
from billing.pdf import InvoicePdfError, generate_invoice_pdf
from billing.tokens import BadSignature, SignatureExpired, verify_invoice_token
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit as limiter_hit

logger = logging.getLogger(__name__)

_PUBLIC_PDF_IP_PER_MIN = 10
_PUBLIC_PDF_IP_PER_HOUR = 40
_PUBLIC_PDF_CACHE_TTL_SECONDS = 600


def _check_pdf_rate_limit(request: HttpRequest) -> HttpResponse | None:
    """Tight per-IP rate limit on public WeasyPrint invoice PDF renders."""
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
            (f"pub:invoice_pdf:ip:{ip}:1m", per_min, 60),
            (f"pub:invoice_pdf:ip:{ip}:1h", per_hr, 3600),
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


def _invoice_pdf_cache_key(invoice_id: int, invoice) -> str:
    """Build a versioned cache key from invoice identity + mutation stamp."""
    items_sig = ""
    rel = getattr(invoice, "line_items", None)
    if rel is not None and hasattr(rel, "all"):
        try:
            items_sig = ";".join(
                f"{getattr(li, 'id', '')}:{_iso_or_none(getattr(li, 'updated_at', None))}:{_money_str(getattr(li, 'amount', None))}"
                for li in sorted(
                    rel.all(),
                    key=lambda i: (getattr(i, "sort_order", 0) or 0, getattr(i, "id", 0) or 0),
                )
            )
        except Exception:  # noqa: BLE001
            items_sig = ""
    raw = "|".join(
        [
            str(invoice_id),
            str(getattr(invoice, "uuid", "") or ""),
            str(_iso_or_none(getattr(invoice, "updated_at", None)) or ""),
            str(getattr(invoice, "status", "") or ""),
            _money_str(getattr(invoice, "total", None)),
            items_sig,
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"pub_pdf:invoice:v1:{invoice_id}:{digest}"


def _verify_or_4xx(token: str) -> int | HttpResponse:
    """Return the invoice id, or a 4xx JsonResponse matching the other public
    flows' error shape."""
    try:
        return verify_invoice_token(token)
    except SignatureExpired:
        resp = JsonResponse(
            {
                "error": "expired",
                "message": "This invoice link has expired. Please ask for a fresh link.",
            },
            status=410,
        )
        resp["Cache-Control"] = "private, no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp
    except (BadSignature, ValueError):
        resp = JsonResponse(
            {
                "error": "invalid",
                "message": "This invoice link is invalid or has been tampered with.",
            },
            status=400,
        )
        resp["Cache-Control"] = "private, no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp


def _load_invoice_or_404(invoice_id: int):
    """Return a non-deleted invoice (tenant + line_items prefetched), or a
    404 JsonResponse when it's missing / soft-deleted."""
    invoice = (
        models.Invoice.objects.filter(deleted_at__isnull=True)
        .select_related("tenant")
        .prefetch_related("line_items")
        .filter(id=invoice_id)
        .first()
    )
    if invoice is None:
        resp = JsonResponse(
            {"error": "not_found", "message": "Invoice not found."}, status=404
        )
        resp["Cache-Control"] = "private, no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp
    return invoice


def _money_str(value) -> str:
    """Serialize a Decimal-ish money value as a 2dp string (lossless)."""
    if value is None:
        return "0.00"
    try:
        return f"{Decimal(str(value)):.2f}"
    except Exception:
        return str(value)


def _iso_or_none(value) -> str | None:
    if value is None:
        return None
    try:
        return value.isoformat()
    except Exception:
        return str(value)


def _line_item_payload(item: models.InvoiceLineItem) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "description": item.description or "",
        "quantity": _money_str(item.quantity),
        "unitPrice": _money_str(item.unit_price),
        "amount": _money_str(item.amount),
        "eventId": str(item.event_id) if getattr(item, "event_id", None) else None,
        "sortOrder": int(getattr(item, "sort_order", 0) or 0),
    }


def _invoice_payload(invoice: models.Invoice) -> dict[str, Any]:
    """The invoice as camelCase JSON — the same fields as the ``Invoice``
    GraphQL type MINUS ``shareToken`` (the caller already holds the token
    they arrived with), including the ordered ``lineItems``."""
    tenant = getattr(invoice, "tenant", None)
    client_name = getattr(tenant, "name", "") or ""
    line_items = sorted(
        invoice.line_items.all(),
        key=lambda i: (getattr(i, "sort_order", 0) or 0, i.id),
    )
    return {
        "uuid": str(invoice.uuid),
        "number": invoice.number or "",
        "status": invoice.status or "",
        "clientName": client_name,
        "issueDate": _iso_or_none(invoice.issue_date),
        "dueDate": _iso_or_none(invoice.due_date),
        "currency": invoice.currency or "USD",
        "notes": invoice.notes or "",
        "subtotal": _money_str(invoice.subtotal),
        "taxRate": _money_str(invoice.tax_rate),
        "taxAmount": _money_str(invoice.tax_amount),
        "total": _money_str(invoice.total),
        "lineItems": [_line_item_payload(item) for item in line_items],
        "sentAt": _iso_or_none(invoice.sent_at),
        "paidAt": _iso_or_none(invoice.paid_at),
        "createdAt": _iso_or_none(invoice.created_at),
        "updatedAt": _iso_or_none(invoice.updated_at),
    }


def _public_invoice_sync(token: str) -> HttpResponse:
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    invoice_id = verified

    loaded = _load_invoice_or_404(invoice_id)
    if isinstance(loaded, HttpResponse):
        return loaded
    invoice: models.Invoice = loaded

    response = JsonResponse({"invoice": _invoice_payload(invoice)})
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@csrf_exempt
@require_http_methods(["GET"])
async def public_invoice_view(request: HttpRequest, token: str) -> HttpResponse:
    """Return the invoice JSON for a valid share token."""
    from utils.db import run_offthread

    return await run_offthread(_public_invoice_sync, token)


def _public_invoice_pdf_sync(request: HttpRequest, token: str) -> HttpResponse:
    """Stream the branded invoice PDF for a valid share token.

    Rate-limited per IP and cached for 10 minutes keyed by invoice identity +
    ``updated_at``/line-item signature so repeated public GETs avoid spinning
    WeasyPrint synchronously on Cloud Run.

    A render failure (missing WeasyPrint native deps / a render error)
    returns a clean 500 — :func:`generate_invoice_pdf` raises
    :class:`InvoicePdfError` rather than letting the worker crash.
    """
    limited = _check_pdf_rate_limit(request)
    if limited is not None:
        return limited

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    invoice_id = verified

    # Cheap existence check before paying for a render, so a stale link to a
    # deleted invoice 404s instead of 500-ing inside the PDF builder.
    loaded = _load_invoice_or_404(invoice_id)
    if isinstance(loaded, HttpResponse):
        return loaded
    invoice: models.Invoice = loaded

    cache_key = _invoice_pdf_cache_key(invoice_id, invoice)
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
            pdf_bytes = generate_invoice_pdf(invoice_id)
        except (InvoicePdfError, Exception):
            logger.exception(
                "invoice_pdf: render failed for invoice_id=%s", invoice_id
            )
            return JsonResponse(
                {
                    "error": "pdf_failed",
                    "message": "Failed to render invoice PDF. Please try again shortly.",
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
        f'inline; filename="{invoice.number or f"invoice-{invoice_id}"}.pdf"'
    )
    response["X-PDF-Cache"] = "HIT" if cache_hit else "MISS"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@csrf_exempt
@require_http_methods(["GET"])
async def public_invoice_pdf_view(request: HttpRequest, token: str) -> HttpResponse:
    """Async off-thread wrapper for branded invoice PDF streaming."""
    from utils.db import run_offthread

    return await run_offthread(_public_invoice_pdf_sync, request, token)


__all__ = ["public_invoice_view", "public_invoice_pdf_view"]
