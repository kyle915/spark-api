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
import json
import logging
import time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from billing import models
from billing.email_service import build_public_invoice_url
from billing.pdf import InvoicePdfError, generate_invoice_pdf
from billing.tokens import BadSignature, SignatureExpired, verify_invoice_token
from utils import security_log
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit as limiter_hit

logger = logging.getLogger(__name__)

_PUBLIC_PDF_IP_PER_MIN = 10
_PUBLIC_PDF_IP_PER_HOUR = 40
_PUBLIC_PDF_CACHE_TTL_SECONDS = 600
_PUBLIC_CHECKOUT_IP_PER_MIN = 10
_PUBLIC_CHECKOUT_IP_PER_HOUR = 30
_MAX_BATCH_INVOICE_TENANTS = 100


def _check_public_rate_limit(
    request: HttpRequest,
    *,
    bucket: str,
    per_min: int,
    per_hr: int,
    message: str,
) -> HttpResponse | None:
    """Per-IP rate limit on public invoice actions (PDF render / checkout session)."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None

    ip = client_ip(request)
    active = [
        (k[:200], lim, win)
        for k, lim, win in (
            (f"pub:{bucket}:ip:{ip}:1m", per_min, 60),
            (f"pub:{bucket}:ip:{ip}:1h", per_hr, 3600),
        )
        if lim > 0
    ]
    if not active:
        return None

    def _resp_429(retry_after: int) -> JsonResponse:
        resp = JsonResponse(
            {"error": "rate_limited", "message": message},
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
            bucket_idx = int(now // win)
            retry_after = int((bucket_idx + 1) * win - now) + 1
            ckey = f"rl:v1:{key}:{bucket_idx}"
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


def _check_pdf_rate_limit(request: HttpRequest) -> HttpResponse | None:
    """Tight per-IP rate limit on public WeasyPrint invoice PDF renders."""
    return _check_public_rate_limit(
        request,
        bucket="invoice_pdf",
        per_min=int(
            getattr(settings, "PUBLIC_PDF_IP_PER_MINUTE", _PUBLIC_PDF_IP_PER_MIN)
        ),
        per_hr=int(
            getattr(settings, "PUBLIC_PDF_IP_PER_HOUR", _PUBLIC_PDF_IP_PER_HOUR)
        ),
        message="Too many PDF requests — please slow down and try again shortly.",
    )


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
    security_log.note_record(invoice)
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


def _no_store_json(payload: dict[str, Any], *, status: int = 200) -> JsonResponse:
    resp = JsonResponse(payload, status=status)
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _public_invoice_checkout_sync(request: HttpRequest, token: str) -> HttpResponse:
    """Create a stateless Stripe Checkout payment session for a shared invoice."""
    limited = _check_public_rate_limit(
        request,
        bucket="invoice_checkout",
        per_min=int(
            getattr(
                settings, "PUBLIC_CHECKOUT_IP_PER_MINUTE", _PUBLIC_CHECKOUT_IP_PER_MIN
            )
        ),
        per_hr=int(
            getattr(
                settings, "PUBLIC_CHECKOUT_IP_PER_HOUR", _PUBLIC_CHECKOUT_IP_PER_HOUR
            )
        ),
        message="Too many payment requests — please try again shortly.",
    )
    if limited is not None:
        return limited

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    invoice_id = verified

    loaded = _load_invoice_or_404(invoice_id)
    if isinstance(loaded, HttpResponse):
        return loaded
    invoice: models.Invoice = loaded

    if invoice.status == models.Invoice.STATUS_PAID:
        return _no_store_json(
            {"ok": False, "reason": "Invoice is already paid."}, status=400
        )
    if invoice.status == models.Invoice.STATUS_VOID:
        return _no_store_json(
            {"ok": False, "reason": "Invoice is void and cannot be paid."}, status=400
        )

    total_dec = Decimal(str(invoice.total or 0))
    if total_dec <= Decimal("0.00"):
        return _no_store_json(
            {"ok": False, "reason": "Invoice total must be greater than zero."},
            status=400,
        )
    amount_cents = int((total_dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    from pilot.subscriptions import StripeBillingAdapter

    try:
        adapter = StripeBillingAdapter()
    except PermissionError as exc:
        logger.warning("public_invoice_checkout: Stripe mode mismatch: %s", exc)
        return _no_store_json(
            {"ok": False, "reason": "Payments not enabled"}, status=200
        )
    if not adapter.has_remote_credentials:
        return _no_store_json(
            {"ok": False, "reason": "Payments not enabled"}, status=200
        )

    public_url = build_public_invoice_url(invoice)
    sep = "&" if "?" in public_url else "?"
    idem_bucket = int(time.time() // 300)
    idempotency_key = f"inv_pay:{invoice.id}:{amount_cents}:{idem_bucket}"
    try:
        session = adapter.create_invoice_checkout_session(
            invoice_id=invoice.id,
            invoice_uuid=str(invoice.uuid),
            invoice_number=invoice.number or "",
            tenant_uuid=str(getattr(invoice.tenant, "uuid", "")),
            amount_cents=amount_cents,
            currency=invoice.currency or "USD",
            idempotency_key=idempotency_key,
            success_url=f"{public_url}{sep}paid=1",
            cancel_url=f"{public_url}{sep}paid=cancelled",
        )
    except Exception:  # noqa: BLE001 — avoid leaking upstream secrets
        logger.exception(
            "public_invoice_checkout: failed to create Stripe session for invoice_id=%s",
            invoice.id,
        )
        return _no_store_json(
            {
                "ok": False,
                "reason": "Unable to start payment session right now. Please try again shortly.",
            },
            status=502,
        )
    return _no_store_json(
        {
            "ok": True,
            "sessionId": session["session_id"],
            "url": session["checkout_url"],
        },
        status=200,
    )


@csrf_exempt
@require_http_methods(["POST"])
async def public_invoice_checkout_view(request: HttpRequest, token: str) -> HttpResponse:
    """Async off-thread wrapper for stateless public invoice Stripe Checkout."""
    from utils.db import run_offthread

    return await run_offthread(_public_invoice_checkout_sync, request, token)


def _batch_draft_invoices_sync(request: HttpRequest) -> HttpResponse:
    from billing.mutations import generate_draft_invoices_batch
    from tenants.brand_kit_studio import _authenticated_user
    from utils.graphql.permissions import user_grants_ignite_admin

    user = _authenticated_user(request)
    if user is None:
        return _no_store_json(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )
    if not user_grants_ignite_admin(user):
        return _no_store_json(
            {"ok": False, "error": "forbidden", "message": "Ignite admin access required."},
            status=403,
        )

    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _no_store_json(
            {"ok": False, "error": "invalid_json", "message": "Invalid JSON body."},
            status=400,
        )
    if not isinstance(body, dict):
        return _no_store_json(
            {"ok": False, "error": "invalid_json", "message": "JSON object expected."},
            status=400,
        )

    raw_tenant_ids = body.get("tenantIds") or body.get("tenant_ids")
    if not isinstance(raw_tenant_ids, list) or not raw_tenant_ids:
        return _no_store_json(
            {
                "ok": False,
                "error": "invalid_tenants",
                "message": "Provide a non-empty tenantIds list.",
            },
            status=400,
        )
    if len(raw_tenant_ids) > _MAX_BATCH_INVOICE_TENANTS:
        return _no_store_json(
            {
                "ok": False,
                "error": "too_many_tenants",
                "message": f"Limit {_MAX_BATCH_INVOICE_TENANTS} tenants per batch.",
            },
            status=400,
        )

    start_raw = str(body.get("startDate") or body.get("start_date") or "")[:10]
    end_raw = str(body.get("endDate") or body.get("end_date") or "")[:10]
    start_date = parse_date(start_raw) if start_raw else None
    end_date = parse_date(end_raw) if end_raw else None
    if start_date is None or end_date is None:
        return _no_store_json(
            {
                "ok": False,
                "error": "invalid_dates",
                "message": "Valid ISO startDate and endDate (YYYY-MM-DD) are required.",
            },
            status=400,
        )
    if start_date > end_date:
        return _no_store_json(
            {
                "ok": False,
                "error": "invalid_dates",
                "message": "startDate must be on or before endDate.",
            },
            status=400,
        )

    raw_due = body.get("dueInDays", body.get("due_in_days", 30))
    try:
        if isinstance(raw_due, bool):
            raise ValueError("bool")
        due_in_days = int(str(raw_due))
        if due_in_days < 0:
            raise ValueError("negative")
    except (TypeError, ValueError):
        return _no_store_json(
            {
                "ok": False,
                "error": "invalid_due_days",
                "message": "dueInDays must be a non-negative integer.",
            },
            status=400,
        )
    notes = str(body.get("notes") or "").strip()

    results = generate_draft_invoices_batch(
        raw_tenant_ids,
        start_date=start_date,
        end_date=end_date,
        user=user,
        due_in_days=due_in_days,
        notes=notes,
    )
    created_count = sum(1 for r in results if r["ok"])
    failed_count = len(results) - created_count
    return _no_store_json(
        {
            "ok": True,
            "createdCount": created_count,
            "failedCount": failed_count,
            "results": results,
        },
        status=200,
    )


@csrf_exempt
@require_http_methods(["POST"])
async def batch_draft_invoices_view(request: HttpRequest) -> HttpResponse:
    """Staff-only REST endpoint ``POST /api/billing/invoices/batch-draft``."""
    from utils.db import run_offthread

    return await run_offthread(_batch_draft_invoices_sync, request)


__all__ = [
    "public_invoice_view",
    "public_invoice_pdf_view",
    "public_invoice_checkout_view",
    "batch_draft_invoices_view",
]
