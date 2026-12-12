"""Public (no-JWT) HTTP endpoints for consumer receipt upload.

A shopper at a sampling event scans a QR / opens a link tied to that event,
sees what they're uploading a receipt *for*, and submits a photo of their
purchase receipt (plus optional self-reported details). No login, no Spark
account — exactly like the public *approval* flow in `events/views.py`,
which these views are modeled on.

Two operations, both keyed off a per-event signed token (see
`receipts/tokens.py`):

* GET  /api/public/receipts/<token>            → event/brand display info
* POST /api/public/receipts/<token>/submit     → store image + create receipt

The consumer can't call the authenticated `getUploadUrl` GraphQL field
(that needs a JWT), so the image is stored server-side here: the POST body
carries the bytes (multipart file OR base64 JSON), we validate type/size,
push to GCS via `utils.gcs.upload_bytes` under
`consumer-receipts/<tenant>/<event>/...`, and create a `pending`
ConsumerReceipt. The admin queue later resolves the stored blob path to a
public URL.

Both views are CSRF-exempt (token-authenticated, cross-origin from the
public upload page) — same as `public_approval_view`.
"""

from __future__ import annotations

import base64
import binascii
from functools import wraps
import hashlib
import json
import logging
import time
import types
import uuid
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Sum
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from events.models import Event
from receipts import models, precheck
from receipts.tokens import (
    BadSignature,
    SignatureExpired,
    make_receipt_claim_token,
    verify_event_receipt_token,
    verify_receipt_claim_token,
)
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit as limiter_hit
from utils.gcs import extract_blob_name_from_url, public_url, upload_bytes

logger = logging.getLogger(__name__)


def _offthread_view(fn):
    """Run a sync Django view handler off Hypercorn's event-loop thread."""
    from utils.db import run_offthread

    @wraps(fn)
    async def _wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        return await run_offthread(fn, request, *args, **kwargs)

    return _wrapped

# Per-IP and per-token/campaign upload rate limits to prevent unauthenticated
# vision/OCR spend floods on the public receipt submit endpoints.
_RECEIPT_IP_PER_MIN = 10
_RECEIPT_IP_PER_HOUR = 40
_RECEIPT_SCOPE_PER_MIN = 30
_RECEIPT_SCOPE_PER_HOUR = 120


def _rate_limit_429(retry_after: int) -> JsonResponse:
    resp = JsonResponse(
        {
            "error": "rate_limited",
            "message": "Too many receipt submissions — please wait a moment and try again.",
        },
        status=429,
    )
    resp["Retry-After"] = str(max(int(retry_after), 1))
    resp["Cache-Control"] = "no-store"
    return resp


def _check_submit_rate_limit(
    request: HttpRequest, *, scope_prefix: str, scope_id: str
) -> HttpResponse | None:
    """Enforce tight per-IP and per-token/campaign rate limits on public
    receipt uploads (Postgres limiter primary, Django cache fallback)."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None

    ip = client_ip(request)
    ip_min = int(
        getattr(settings, "PUBLIC_RECEIPT_SUBMIT_IP_PER_MINUTE", _RECEIPT_IP_PER_MIN)
    )
    ip_hr = int(
        getattr(settings, "PUBLIC_RECEIPT_SUBMIT_IP_PER_HOUR", _RECEIPT_IP_PER_HOUR)
    )
    sc_min = int(
        getattr(
            settings,
            "PUBLIC_RECEIPT_SUBMIT_SCOPE_PER_MINUTE",
            _RECEIPT_SCOPE_PER_MIN,
        )
    )
    sc_hr = int(
        getattr(
            settings,
            "PUBLIC_RECEIPT_SUBMIT_SCOPE_PER_HOUR",
            _RECEIPT_SCOPE_PER_HOUR,
        )
    )
    rules = [
        (f"pub:{scope_prefix}:ip:{ip}:1m", ip_min, 60),
        (f"pub:{scope_prefix}:ip:{ip}:1h", ip_hr, 3600),
        (f"pub:{scope_prefix}:sc:{scope_id}:1m", sc_min, 60),
        (f"pub:{scope_prefix}:sc:{scope_id}:1h", sc_hr, 3600),
    ]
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
            return _rate_limit_429(worst_retry) if worst_retry > 0 else None

    # Fallback fixed-window counter in Django cache (used when DB limiter table
    # is unavailable, e.g. non-DB sqlite unit tests).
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
    return _rate_limit_429(worst_retry) if worst_retry > 0 else None

# Accepted receipt image MIME types. Kept tight on purpose — a receipt is a
# photo or a scan, so we allow the common camera/scan formats plus PDF (some
# stores email a PDF receipt). HEIC included because iPhone cameras default
# to it. Anything else is rejected before it ever touches GCS.
_ALLOWED_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/heic",
    "image/heif",
    "application/pdf",
}

# Map content type → file extension for the stored blob name.
_EXTENSION_BY_CONTENT_TYPE = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/heic": "heic",
    "image/heif": "heif",
    "application/pdf": "pdf",
}

# Hard ceiling on a single receipt upload. The project allows 100MB uploads
# globally (DATA_UPLOAD_MAX_MEMORY_SIZE), but a phone photo of a receipt is
# ~a few MB; 15MB is comfortably above a high-res scan while keeping an
# abusive payload off the bucket.
_MAX_IMAGE_BYTES = 15 * 1024 * 1024


def _verify_or_4xx(token: str) -> int | HttpResponse:
    """Return the event id for a valid token, or a 4xx JsonResponse."""
    try:
        return verify_event_receipt_token(token)
    except SignatureExpired:
        return JsonResponse(
            {
                "error": "expired",
                "message": "This upload link has expired. Please ask the event team for a new one.",
            },
            status=410,
        )
    except (BadSignature, ValueError):
        return JsonResponse(
            {
                "error": "invalid",
                "message": "This upload link is invalid or has been tampered with.",
            },
            status=400,
        )


def _load_event_or_404(event_id: int) -> Event | HttpResponse:
    try:
        return Event.objects.select_related("tenant").get(id=event_id)
    except Event.DoesNotExist:
        return JsonResponse(
            {"error": "not_found", "message": "Event not found."}, status=404
        )


def _event_display_payload(event: Event) -> dict[str, Any]:
    """The subset of event/brand info the public upload page renders.

    Intentionally minimal — no internal notes, no roster, no recap data.
    Just enough for the shopper to know what they're uploading a receipt
    for: the event name, the brand (tenant) name, and any product context.
    """
    tenant_name = ""
    if getattr(event, "tenant_id", None):
        tenant_name = getattr(event.tenant, "name", "") or ""

    return {
        "eventName": getattr(event, "name", "") or "",
        "brandName": tenant_name,
        "product": getattr(event, "notes", "") or "",
        "address": getattr(event, "address", "") or "",
    }


@csrf_exempt
@require_http_methods(["GET"])
@_offthread_view
def public_receipt_event_view(request: HttpRequest, token: str) -> HttpResponse:
    """GET — resolve a token to the event/brand display info for the page."""
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    event_id = verified

    loaded = _load_event_or_404(event_id)
    if isinstance(loaded, HttpResponse):
        return loaded
    event: Event = loaded

    return JsonResponse({"event": _event_display_payload(event)})


def _extract_image(request: HttpRequest) -> tuple[bytes, str] | HttpResponse:
    """Pull (bytes, content_type) from a multipart OR base64-JSON body.

    Returns a 4xx JsonResponse on any validation failure (missing image,
    bad base64, disallowed type, too large).
    """
    content_type = (request.content_type or "").lower()

    raw: bytes | None = None
    declared_type: str = ""

    if content_type.startswith("multipart/form-data"):
        upload = request.FILES.get("image") or request.FILES.get("file")
        if upload is None:
            return JsonResponse(
                {"error": "image_required", "message": "No receipt image was attached."},
                status=400,
            )
        upload_size = getattr(upload, "size", None)
        if isinstance(upload_size, int) and upload_size > _MAX_IMAGE_BYTES:
            return JsonResponse(
                {
                    "error": "too_large",
                    "message": "Receipt image is too large (max 15MB).",
                },
                status=413,
            )
        raw = upload.read()
        declared_type = (getattr(upload, "content_type", "") or "").lower()
    else:
        # JSON body with base64. Accept either a bare base64 string or a
        # data: URL (data:image/jpeg;base64,....).
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = {}
        b64 = body.get("image") or body.get("imageBase64") or body.get("file")
        if not b64 or not isinstance(b64, str):
            return JsonResponse(
                {"error": "image_required", "message": "No receipt image was provided."},
                status=400,
            )
        declared_type = (body.get("contentType") or body.get("content_type") or "").lower()
        if b64.startswith("data:"):
            header, _, data_part = b64.partition(",")
            # data:image/jpeg;base64
            meta = header[5:].split(";")[0].strip().lower()
            if meta:
                declared_type = meta
            b64 = data_part
        try:
            raw = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            return JsonResponse(
                {"error": "bad_image", "message": "Receipt image is not valid base64."},
                status=400,
            )

    if not raw:
        return JsonResponse(
            {"error": "image_required", "message": "Receipt image was empty."},
            status=400,
        )
    if len(raw) > _MAX_IMAGE_BYTES:
        return JsonResponse(
            {
                "error": "too_large",
                "message": "Receipt image is too large (max 15MB).",
            },
            status=413,
        )

    declared_type = declared_type or "image/jpeg"
    if declared_type not in _ALLOWED_CONTENT_TYPES:
        return JsonResponse(
            {
                "error": "unsupported_type",
                "message": f"Unsupported image type: {declared_type!r}.",
            },
            status=415,
        )

    return raw, declared_type


def _clean_str(value: Any, max_len: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:max_len]


def _build_receipt_fields(request: HttpRequest) -> dict[str, Any]:
    """Read the optional consumer/store/purchase fields from the request.

    Works for both multipart (request.POST) and JSON bodies; multipart
    fields take precedence, then JSON. Every field is optional.
    """
    data: dict[str, Any] = {}
    if request.content_type and request.content_type.lower().startswith(
        "multipart/form-data"
    ):
        data = {k: request.POST.get(k) for k in request.POST.keys()}
    else:
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {}

    def pick(*names: str) -> Any:
        for name in names:
            if name in data and data[name] not in (None, ""):
                return data[name]
        return None

    fields: dict[str, Any] = {
        "consumer_name": _clean_str(pick("consumerName", "consumer_name"), 255),
        "consumer_email": _clean_str(pick("consumerEmail", "consumer_email"), 254),
        "consumer_phone": _clean_str(pick("consumerPhone", "consumer_phone"), 50),
        "store_name": _clean_str(pick("storeName", "store_name"), 255),
        "product": _clean_str(pick("product"), 10000),
    }

    # Consumer payout details. payout_handle is the consumer's PayPal.me
    # handle (a public identifier, NOT a credential); strip a leading "@".
    # payout_method defaults to "paypal". Harmless on the legacy event flow,
    # which simply never sends these.
    handle = _clean_str(pick("payoutHandle", "payout_handle"), 255)
    if handle:
        fields["payout_handle"] = handle.lstrip("@")
    method = _clean_str(pick("payoutMethod", "payout_method"), 16)
    fields["payout_method"] = method or "paypal"

    # purchase_date — accept an ISO date string; ignore anything unparseable
    # rather than 400 (the field is optional, best-effort).
    purchase_date = pick("purchaseDate", "purchase_date")
    if purchase_date:
        from django.utils.dateparse import parse_date

        parsed = parse_date(str(purchase_date)[:10])
        if parsed is not None:
            fields["purchase_date"] = parsed

    # amount — best-effort decimal parse; ignore if not a number.
    amount = pick("amount")
    if amount not in (None, ""):
        from decimal import Decimal, InvalidOperation

        try:
            fields["amount"] = Decimal(str(amount))
        except (InvalidOperation, ValueError):
            pass

    return fields


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_receipt_submit_view(request: HttpRequest, token: str) -> HttpResponse:
    """POST — store the receipt image to GCS and create a pending receipt."""
    token_hash = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:16]
    limited = _check_submit_rate_limit(
        request, scope_prefix="receipt_submit", scope_id=token_hash
    )
    if limited is not None:
        return limited

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    event_id = verified

    loaded = _load_event_or_404(event_id)
    if isinstance(loaded, HttpResponse):
        return loaded
    event: Event = loaded

    extracted = _extract_image(request)
    if isinstance(extracted, HttpResponse):
        return extracted
    image_bytes, content_type = extracted

    extension = _EXTENSION_BY_CONTENT_TYPE.get(content_type, "jpg")
    blob_name = (
        f"consumer-receipts/{event.tenant_id}/{event.id}/"
        f"{uuid.uuid4().hex}.{extension}"
    )

    try:
        upload_bytes(blob_name, image_bytes, content_type=content_type)
    except Exception:
        logger.exception(
            "public_receipt_submit: GCS upload failed for event_id=%s", event.id
        )
        return JsonResponse(
            {
                "error": "upload_failed",
                "message": "We couldn't store your receipt. Please try again.",
            },
            status=502,
        )

    fields = _build_receipt_fields(request)
    image_sha256 = hashlib.sha256(image_bytes).hexdigest()
    precheck_fields = precheck.run_upload_precheck(
        tenant_id=event.tenant_id,
        campaign=None,
        image_bytes=image_bytes,
        content_type=content_type,
        image_sha256=image_sha256,
        fields=fields,
    )

    try:
        receipt = models.ConsumerReceipt.objects.create(
            tenant=event.tenant,
            event=event,
            image=blob_name,
            status=models.ConsumerReceipt.STATUS_PENDING,
            **precheck_fields,
            **fields,
        )
    except Exception:
        logger.exception(
            "public_receipt_submit: receipt row create failed for event_id=%s",
            event.id,
        )
        return JsonResponse(
            {
                "error": "create_failed",
                "message": "We couldn't record your receipt. Please try again.",
            },
            status=500,
        )

    try:
        from receipts.notifications import notify_receipt_submitted

        notify_receipt_submitted(receipt)
    except Exception:  # noqa: BLE001
        logger.debug("receipt submit notification skipped receipt=%s", receipt.id)

    return JsonResponse({"ok": True})


# ---------------------------------------------------------------------------
# Campaign public surface (GoToAisle-style). A campaign is addressed by its
# slug (no token — the link is meant to be public / QR'd / printed on signage)
# and is gated only by `is_active`. New consumer submissions attach to the
# campaign and capture the consumer's PayPal handle for later payout.
# ---------------------------------------------------------------------------
def _load_campaign_or_404(slug: str):
    """Return an ACTIVE ReceiptCampaign for the slug, or a 4xx JsonResponse."""
    try:
        campaign = models.ReceiptCampaign.objects.select_related("tenant").get(
            slug=slug, deleted_at__isnull=True
        )
    except models.ReceiptCampaign.DoesNotExist:
        return JsonResponse(
            {"error": "not_found", "message": "Campaign not found."},
            status=404,
        )
    if not campaign.is_active:
        # Don't leak that an inactive campaign exists — same shape as missing.
        return JsonResponse(
            {
                "error": "not_found",
                "message": "This campaign is not currently active.",
            },
            status=404,
        )
    return campaign


GIRLBEER_REBATE_DESCRIPTION = (
    "Bought Girl Beer? Photograph your receipt and submit it here. "
    "Once we verify the purchase, we'll send your rebate to the PayPal "
    "email you enter."
)


def _public_campaign_description(campaign) -> str:
    """Copy shown on /c/:slug. Replaces leftover placeholder jokes."""
    raw = (campaign.description or "").strip()
    slug = (getattr(campaign, "slug", "") or "").strip().lower()
    if slug == "girlbeer" and (not raw or "connor" in raw.lower()):
        return GIRLBEER_REBATE_DESCRIPTION
    return raw


def _campaign_brand_theme(campaign) -> tuple[str | None, dict[str, str] | None]:
    """Resolve tenant logo URL and preferred CSS theme variables in one round-trip."""
    brand_logo_url: str | None = None
    brand_vars: dict[str, str] | None = None
    tenant_id = getattr(campaign, "tenant_id", None)
    if not tenant_id:
        return brand_logo_url, brand_vars

    tenant = getattr(campaign, "tenant", None)
    raw_img = getattr(tenant, "image", None) if tenant is not None else None
    if raw_img:
        try:
            blob = extract_blob_name_from_url(str(raw_img))
            brand_logo_url = public_url(blob) if blob else str(raw_img)
        except Exception:  # noqa: BLE001
            brand_logo_url = None

    try:
        from tenants.models import TenantTheme

        themes = list(
            TenantTheme.objects.filter(tenant_id=tenant_id).only(
                "color_scheme", "css_variables"
            )
        )
        preferred = next(
            (t for t in themes if (getattr(t, "color_scheme", "") or "").lower() == "dark"),
            None,
        ) or next(
            (t for t in themes if (getattr(t, "color_scheme", "") or "").lower() == "light"),
            None,
        )
        if preferred is None and themes:
            preferred = themes[0]
        css_vars = getattr(preferred, "css_variables", None) if preferred else None
        if isinstance(css_vars, dict) and css_vars:
            brand_vars = {str(k): str(v) for k, v in css_vars.items() if v is not None}
    except Exception:  # noqa: BLE001 — non-DB unit tests or missing theme rows
        brand_vars = None

    return brand_logo_url, brand_vars


def _mask_payout_handle(raw: str | None) -> str:
    """Mask consumer email or Venmo handle on public claim status responses."""
    s = (raw or "").strip()
    if not s:
        return ""
    if "@" in s and not s.startswith("@"):
        local, domain = s.split("@", 1)
        head = local[:1] if local else ""
        tail = local[-1:] if len(local) > 2 else ""
        return f"{head}***{tail}@{domain}"
    prefix = "@" if s.startswith("@") else ""
    body = s.lstrip("@")
    if len(body) <= 2:
        return f"{prefix}{body[:1]}***"
    return f"{prefix}{body[0]}***{body[-1]}"


def _precheck_cache_key(campaign_id: int, image_sha256: str) -> str:
    return f"rcpt_precheck:v1:{int(campaign_id)}:{image_sha256}"


def _receipt_short_code(receipt) -> str:
    raw = str(getattr(receipt, "uuid", None) or getattr(receipt, "id", "") or "")
    return f"RC-{raw[-4:].upper()}" if raw else ""


def _campaign_display_payload(campaign) -> dict[str, Any]:
    """The subset of campaign/brand info the public upload page renders."""
    reward = campaign.reward_amount or Decimal("0")
    brand = ""
    tenant_request_url_name = ""
    if getattr(campaign, "tenant_id", None):
        brand = getattr(campaign.tenant, "name", "") or ""
        # Lets the public page fall back to tenantPublic/tenantThemePublic when needed.
        tenant_request_url_name = (
            getattr(campaign.tenant, "request_url_name", "") or ""
        )
    brand_logo_url, brand_vars = _campaign_brand_theme(campaign)
    hero_image = getattr(campaign, "hero_image", None)
    product_image = getattr(campaign, "product_image", None)
    return {
        "name": campaign.name or "",
        "brandName": brand,
        "tenantRequestUrlName": tenant_request_url_name,
        "brandLogoUrl": brand_logo_url,
        "brandVars": brand_vars,
        "headline": campaign.headline or "",
        "description": _public_campaign_description(campaign),
        "product": campaign.product or "",
        "rewardAmount": f"{reward:.2f}",
        "rewardLabel": f"${reward:.2f}",
        "isActive": campaign.is_active,
        "heroImage": public_url(extract_blob_name_from_url(hero_image))
        if hero_image
        else None,
        "productImage": public_url(extract_blob_name_from_url(product_image))
        if product_image
        else None,
    }


def _campaign_budget_exhausted(campaign) -> bool:
    """True when a budget-capped campaign has paid out >= its cap."""
    cap = campaign.budget_cap
    if cap is None:
        return False
    paid = (
        models.ConsumerReceipt.objects.filter(
            campaign=campaign, paid_at__isnull=False
        ).aggregate(total=Sum("reward_amount"))["total"]
        or Decimal("0")
    )
    return paid >= cap


def _duplicate_flag(campaign, image_sha256: str, fields: dict) -> tuple[bool, str]:
    """Detect a likely duplicate submission within the campaign.

    Flags (never auto-rejects) when the exact image was already submitted, when
    OCR store + amount + date match an earlier submission, or when the same
    consumer email/handle/phone + amount + purchase date repeats. The admin
    decides — this just surfaces a "possible duplicate" badge.
    """
    return precheck.detect_duplicate_receipt(
        tenant_id=campaign.tenant_id,
        campaign=campaign,
        image_sha256=image_sha256,
        fields=fields,
    )


@csrf_exempt
@require_http_methods(["GET"])
@_offthread_view
def public_campaign_view(request: HttpRequest, slug: str) -> HttpResponse:
    """GET — resolve a campaign slug to its public display info."""
    loaded = _load_campaign_or_404(slug)
    if isinstance(loaded, HttpResponse):
        return loaded
    resp = JsonResponse({"campaign": _campaign_display_payload(loaded)})
    resp["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    return resp


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_campaign_precheck_view(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — instant OCR scan & pre-fill for a shopper's picked receipt photo."""
    clean_slug = (slug or "").strip().lower()[:64] or "unknown"
    limited = _check_submit_rate_limit(
        request, scope_prefix="campaign_precheck", scope_id=clean_slug
    )
    if limited is not None:
        return limited

    loaded = _load_campaign_or_404(slug)
    if isinstance(loaded, HttpResponse):
        return loaded
    campaign = loaded

    if _campaign_budget_exhausted(campaign):
        return JsonResponse(
            {
                "error": "budget_reached",
                "message": "This rebate has reached its limit and is no longer accepting receipts.",
            },
            status=409,
        )

    extracted = _extract_image(request)
    if isinstance(extracted, HttpResponse):
        return extracted
    image_bytes, content_type = extracted
    image_sha256 = hashlib.sha256(image_bytes).hexdigest()

    precheck_fields = precheck.run_upload_precheck(
        tenant_id=campaign.tenant_id,
        campaign=campaign,
        image_bytes=image_bytes,
        content_type=content_type,
        image_sha256=image_sha256,
        fields={},
        ocr_timeout=6.0,
    )

    try:
        cache.set(
            _precheck_cache_key(campaign.id, image_sha256),
            precheck_fields,
            timeout=900,
        )
    except Exception:  # noqa: BLE001
        pass

    active_names: list[str] = []
    try:
        from events.models import Product

        active_names = list(
            Product.objects.filter(
                tenant_id=campaign.tenant_id, is_archived=False
            ).values_list("name", flat=True)[:60]
        )
    except Exception:  # noqa: BLE001
        active_names = []

    stub = types.SimpleNamespace(
        campaign=campaign,
        tenant=getattr(campaign, "tenant", None),
        event=None,
        purchase_date=None,
        **precheck_fields,
    )
    verdict = precheck.evaluate_receipt_precheck(
        stub, active_product_names=active_names
    )

    ocr_date = precheck_fields.get("ocr_date")
    ocr_amount = precheck_fields.get("ocr_amount")
    resp = JsonResponse(
        {
            "ok": True,
            "precheck": {
                "status": verdict.status,
                "summary": verdict.summary,
                "storeName": precheck_fields.get("ocr_store") or "",
                "purchaseDate": ocr_date.isoformat() if ocr_date else "",
                "amount": f"{ocr_amount:.2f}" if ocr_amount is not None else "",
                "matchedProduct": verdict.matched_product or "",
            },
        }
    )
    resp["Cache-Control"] = "no-store"
    return resp


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_campaign_submit_view(
    request: HttpRequest, slug: str
) -> HttpResponse:
    """POST — store the receipt image to GCS + create a pending receipt."""
    clean_slug = (slug or "").strip().lower()[:64] or "unknown"
    limited = _check_submit_rate_limit(
        request, scope_prefix="campaign_submit", scope_id=clean_slug
    )
    if limited is not None:
        return limited

    loaded = _load_campaign_or_404(slug)
    if isinstance(loaded, HttpResponse):
        return loaded
    campaign = loaded

    # Stop accepting submissions once a budget-capped campaign is exhausted.
    if _campaign_budget_exhausted(campaign):
        return JsonResponse(
            {
                "error": "budget_reached",
                "message": "This rebate has reached its limit and is no longer accepting receipts.",
            },
            status=409,
        )

    extracted = _extract_image(request)
    if isinstance(extracted, HttpResponse):
        return extracted
    image_bytes, content_type = extracted
    image_sha256 = hashlib.sha256(image_bytes).hexdigest()

    extension = _EXTENSION_BY_CONTENT_TYPE.get(content_type, "jpg")
    blob_name = (
        f"consumer-receipts/{campaign.tenant_id}/campaign-{campaign.id}/"
        f"{uuid.uuid4().hex}.{extension}"
    )

    try:
        upload_bytes(blob_name, image_bytes, content_type=content_type)
    except Exception:
        logger.exception(
            "public_campaign_submit: GCS upload failed for campaign_id=%s",
            campaign.id,
        )
        return JsonResponse(
            {
                "error": "upload_failed",
                "message": "We couldn't store your receipt. Please try again.",
            },
            status=502,
        )

    fields = _build_receipt_fields(request)
    cached_pre = None
    try:
        cached_pre = cache.get(_precheck_cache_key(campaign.id, image_sha256))
    except Exception:  # noqa: BLE001
        cached_pre = None

    if isinstance(cached_pre, dict) and cached_pre.get("ocr_ran_at") is not None:
        flagged, flag_reason = precheck.detect_duplicate_receipt(
            tenant_id=campaign.tenant_id,
            campaign=campaign,
            image_sha256=image_sha256,
            fields=fields,
            ocr_store=cached_pre.get("ocr_store") or "",
            ocr_amount=cached_pre.get("ocr_amount"),
            ocr_date=cached_pre.get("ocr_date"),
        )
        precheck_fields = {
            "image_sha256": image_sha256,
            "is_flagged": flagged,
            "flag_reason": flag_reason,
            "ocr_store": cached_pre.get("ocr_store") or "",
            "ocr_amount": cached_pre.get("ocr_amount"),
            "ocr_date": cached_pre.get("ocr_date"),
            "ocr_text": cached_pre.get("ocr_text") or "",
            "ocr_ran_at": cached_pre.get("ocr_ran_at"),
        }
    else:
        precheck_fields = precheck.run_upload_precheck(
            tenant_id=campaign.tenant_id,
            campaign=campaign,
            image_bytes=image_bytes,
            content_type=content_type,
            image_sha256=image_sha256,
            fields=fields,
        )

    # Optional demo-to-rebate event attribution (when QR link includes ?eventToken= or ?eventId=).
    attributed_event = None
    event_token = (
        request.GET.get("eventToken")
        or request.POST.get("eventToken")
        or request.POST.get("event_token")
        or ""
    ).strip()
    if event_token:
        try:
            ev_id = verify_event_receipt_token(event_token)
            attributed_event = Event.objects.filter(
                id=ev_id, tenant_id=campaign.tenant_id
            ).first()
        except Exception:  # noqa: BLE001
            attributed_event = None
    if attributed_event is None:
        raw_ev_id = (
            request.GET.get("eventId")
            or request.POST.get("eventId")
            or request.POST.get("event_id")
            or ""
        ).strip()
        if raw_ev_id.isdigit():
            attributed_event = Event.objects.filter(
                id=int(raw_ev_id), tenant_id=campaign.tenant_id
            ).first()

    try:
        receipt = models.ConsumerReceipt.objects.create(
            tenant=campaign.tenant,
            campaign=campaign,
            event=attributed_event,
            image=blob_name,
            status=models.ConsumerReceipt.STATUS_PENDING,
            **precheck_fields,
            **fields,
        )
    except Exception:
        logger.exception(
            "public_campaign_submit: receipt create failed for campaign_id=%s",
            campaign.id,
        )
        return JsonResponse(
            {
                "error": "create_failed",
                "message": "We couldn't record your receipt. Please try again.",
            },
            status=500,
        )

    try:
        from receipts.notifications import notify_receipt_submitted

        notify_receipt_submitted(receipt)
    except Exception:  # noqa: BLE001
        logger.debug("campaign receipt submit notification skipped receipt=%s", receipt.id)

    claim_token = make_receipt_claim_token(campaign.id, receipt.id)
    receipt_code = _receipt_short_code(receipt)
    return JsonResponse(
        {
            "ok": True,
            "claimToken": claim_token,
            "receiptCode": receipt_code,
        }
    )


@csrf_exempt
@require_http_methods(["GET"])
@_offthread_view
def public_campaign_claim_status_view(
    request: HttpRequest, slug: str, token: str
) -> HttpResponse:
    """GET — stateless HMAC-signed no-login claim status tracker for a shopper."""
    try:
        campaign_id, receipt_id = verify_receipt_claim_token(token)
    except (BadSignature, SignatureExpired):
        resp = JsonResponse(
            {
                "error": "invalid_claim",
                "message": "This tracking link is invalid or has expired.",
            },
            status=400,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    receipt = (
        models.ConsumerReceipt.objects.select_related("campaign")
        .filter(
            id=receipt_id,
            campaign_id=campaign_id,
            campaign__slug=slug,
            campaign__deleted_at__isnull=True,
        )
        .first()
    )
    if receipt is None:
        resp = JsonResponse(
            {"error": "not_found", "message": "Claim not found."},
            status=404,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    if receipt.paid_at is not None:
        stage = "paid"
    elif receipt.status == models.ConsumerReceipt.STATUS_VALIDATED:
        stage = "validated"
    elif receipt.status == models.ConsumerReceipt.STATUS_REJECTED:
        stage = "rejected"
    else:
        stage = "received"

    reward_val = (
        receipt.reward_amount
        if receipt.reward_amount is not None
        else (receipt.campaign.reward_amount if receipt.campaign else Decimal("0"))
    ) or Decimal("0")

    resp = JsonResponse(
        {
            "ok": True,
            "claim": {
                "receiptCode": _receipt_short_code(receipt),
                "stage": stage,
                "status": receipt.status,
                "rewardLabel": f"${reward_val:.2f}",
                "payoutMethod": (receipt.payout_method or "paypal").lower(),
                "maskedHandle": _mask_payout_handle(receipt.payout_handle),
                "submittedAt": receipt.submitted_at.isoformat()
                if receipt.submitted_at
                else None,
                "reviewedAt": receipt.reviewed_at.isoformat()
                if receipt.reviewed_at
                else None,
                "paidAt": receipt.paid_at.isoformat() if receipt.paid_at else None,
                "reviewNote": (receipt.review_note or "").strip()
                if stage == "rejected"
                else "",
            },
        }
    )
    resp["Cache-Control"] = "private, no-store"
    return resp


# Async wrappers — config/urls.py wires the public surface into an ASGI app
# alongside async GraphQL views. Django runs sync views in a threadpool
# under ASGI, but the events public views are plain sync; we keep these
# sync too for symmetry. (No async needed: the only I/O is GCS + a single
# ORM create, both fine in the sync threadpool.)
__all__ = [
    "public_receipt_event_view",
    "public_receipt_submit_view",
    "public_campaign_view",
    "public_campaign_precheck_view",
    "public_campaign_submit_view",
    "public_campaign_claim_status_view",
]
