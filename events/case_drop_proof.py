"""Public no-login QR delivery confirmation ("Box Received + Photo") and
carrier tracking helpers for Product Seeding / Case Drop stops.

Mirrors the zero-migration signed-token posture of ``receipts/tokens.py`` +
``receipts/views.py``:
- ``TimestampSigner(salt="events.case_drop_proof.v1")`` issues a stable,
  tamper-proof token keyed off ``Request.id`` with no DB schema migration.
- Optional carrier tracking numbers (stored in ``[Tracking: ...]`` on
  ``Request.notes``) resolve to direct UPS / FedEx / USPS / DHL tracking URLs.
- Public ``GET /api/public/case-drop/<token>`` returns display metadata for
  the recipient card.
- Public ``POST /api/public/case-drop/<token>/confirm`` accepts 1-tap
  confirmation + optional photo upload (multipart or JSON), uploads the photo
  to GCS under ``case-drops/<tenant_id>/<request_id>/<uuid>.<ext>``, sets the
  Request status to ``done`` (Delivered), and writes a structured
  ``[DeliveryProof: {...}]`` tag to ``Request.notes``.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import uuid
from typing import Any
from urllib.parse import quote_plus

from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone as dj_tz
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from events import models
from events.market import tidy_city
from utils import security_log
from utils.gcs import public_url, upload_bytes
from utils.stored_links import key_in

logger = logging.getLogger(__name__)

_PHOTO_FOLDER = "case-drops/"

_CASE_DROP_TOKEN_SALT = "events.case_drop_proof.v1"
DEFAULT_CASE_DROP_TOKEN_MAX_AGE_SECONDS = 180 * 24 * 60 * 60

_TRACKING_EXTRACT_RE = re.compile(r"(?im)^\s*\[tracking:\s*([^\]]+?)\s*\]\s*$")
_DELIVERY_PROOF_LINE_RE = re.compile(
    r"(?im)^\s*\[deliveryproof:\s*(\{[^\n]*\})\s*\]\s*$\n?"
)

_UPS_RE = re.compile(r"\b(1Z[A-Z0-9]{16})\b", re.IGNORECASE)
_USPS_RE = re.compile(r"\b((?:94|93|92|95)\d{18,24})\b")
_FEDEX_DIGITS_RE = re.compile(r"\b(\d{12}|\d{14}|\d{15}|\d{20}|\d{22})\b")
_DHL_DIGITS_RE = re.compile(r"\b(\d{10})\b")
_HTTP_URL_RE = re.compile(r"(https?://\S+)", re.IGNORECASE)

_ALLOWED_IMAGE_TYPES = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/heic": "heic",
    "image/heif": "heif",
}
_MAX_PHOTO_BYTES = 15 * 1024 * 1024


def _signer() -> TimestampSigner:
    return TimestampSigner(salt=_CASE_DROP_TOKEN_SALT)


def make_case_drop_token(request_id: int) -> str:
    """Issue a signed token for a Case Drop Request's public QR proof card."""
    return _signer().sign(str(int(request_id)))


def verify_case_drop_token(
    token: str,
    *,
    max_age: int | None = DEFAULT_CASE_DROP_TOKEN_MAX_AGE_SECONDS,
) -> int:
    """Verify a signed Case Drop token and return the Request id."""
    payload = _signer().unsign(token, max_age=max_age)
    return int(payload)


def extract_tracking_raw(
    notes_or_tracking: str | None, *, allow_raw: bool = False
) -> str | None:
    """Extract the `[Tracking: ...]` tag from Request.notes.

    When ``allow_raw=True`` (explicit tracking string input rather than full
    ``Request.notes``), falls back to the raw single-line string.
    """
    raw = (notes_or_tracking or "").strip()
    if not raw:
        return None
    m = _TRACKING_EXTRACT_RE.search(raw)
    if m:
        val = m.group(1).strip()
        return val or None
    if allow_raw and "\n" not in raw and not raw.startswith("["):
        return raw
    return None


def parse_carrier_tracking(
    notes_or_tracking: str | None, *, allow_raw: bool = False
) -> dict[str, str | None] | None:
    """Detect carrier & build a direct tracking URL from Request.notes or raw text."""
    clean = extract_tracking_raw(notes_or_tracking, allow_raw=allow_raw)
    if not clean:
        return None

    url_match = _HTTP_URL_RE.search(clean)
    if url_match:
        url = url_match.group(1).rstrip(").,;]")
        return {
            "raw": clean,
            "carrier": "Carrier link",
            "trackingNumber": url,
            "trackingUrl": url,
        }

    low = clean.lower()
    without_carrier = re.sub(
        r"^\s*(?:ups|usps|fedex|fed\s*ex|dhl)\s*[:#-]?\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    )
    compact = re.sub(r"[\s-]+", "", without_carrier)

    ups_m = _UPS_RE.search(compact)
    if ups_m:
        num = ups_m.group(1).upper()
        return {
            "raw": clean,
            "carrier": "UPS",
            "trackingNumber": num,
            "trackingUrl": f"https://www.ups.com/track?tracknum={quote_plus(num)}",
        }
    if "ups" in low:
        tok = re.findall(r"[A-Z0-9]{10,26}", compact, re.IGNORECASE)
        if tok:
            num = tok[-1].upper()
            return {
                "raw": clean,
                "carrier": "UPS",
                "trackingNumber": num,
                "trackingUrl": f"https://www.ups.com/track?tracknum={quote_plus(num)}",
            }

    usps_m = _USPS_RE.search(compact)
    if usps_m:
        num = usps_m.group(1)
        return {
            "raw": clean,
            "carrier": "USPS",
            "trackingNumber": num,
            "trackingUrl": f"https://tools.usps.com/go/TrackConfirmAction?tLabels={quote_plus(num)}",
        }
    if "usps" in low:
        tok = re.findall(r"[A-Z0-9]{12,30}", compact, re.IGNORECASE)
        if tok:
            num = tok[-1].upper()
            return {
                "raw": clean,
                "carrier": "USPS",
                "trackingNumber": num,
                "trackingUrl": f"https://tools.usps.com/go/TrackConfirmAction?tLabels={quote_plus(num)}",
            }

    if "dhl" in low:
        dhl_m = _DHL_DIGITS_RE.search(compact) or re.search(
            r"([A-Z0-9]{10,22})", compact, re.IGNORECASE
        )
        if dhl_m:
            num = dhl_m.group(1).upper()
            return {
                "raw": clean,
                "carrier": "DHL",
                "trackingNumber": num,
                "trackingUrl": f"https://www.dhl.com/us-en/home/tracking.html?tracking-id={quote_plus(num)}",
            }

    if "fedex" in low:
        fx_m = _FEDEX_DIGITS_RE.search(compact) or re.search(r"(\d{10,22})", compact)
        if fx_m:
            num = fx_m.group(1)
            return {
                "raw": clean,
                "carrier": "FedEx",
                "trackingNumber": num,
                "trackingUrl": f"https://www.fedex.com/fedextrack/?trknbr={quote_plus(num)}",
            }

    fx_m = _FEDEX_DIGITS_RE.search(compact)
    if fx_m:
        num = fx_m.group(1)
        return {
            "raw": clean,
            "carrier": "FedEx",
            "trackingNumber": num,
            "trackingUrl": f"https://www.fedex.com/fedextrack/?trknbr={quote_plus(num)}",
        }

    return {
        "raw": clean,
        "carrier": None,
        "trackingNumber": clean,
        "trackingUrl": None,
    }


def _proof_photo_key(raw_obj: dict[str, Any], request_id: int) -> str | None:
    """The file key of a saved proof photo, also for one saved as an address.

    Request notes can be typed by hand, so only a photo that was sent in for
    this request counts: ``case-drops/<brand>/<request>/<file>``.
    """
    blob = str(raw_obj.get("photoBlob") or "").strip()
    if not blob.startswith(_PHOTO_FOLDER):
        blob = key_in(raw_obj.get("photoUrl"), (_PHOTO_FOLDER,)) or ""
    parts = blob.split("/")
    return blob if len(parts) == 4 and parts[2] == str(request_id) else None


def _resolve_proof_photo_url(raw_obj: dict[str, Any], request_id: int) -> str | None:
    blob = _proof_photo_key(raw_obj, request_id)
    if blob:
        try:
            return public_url(blob)
        except Exception:
            logger.warning(
                "Failed resolving case-drop proof photo url for blob=%s",
                blob,
                exc_info=True,
            )
    url = str(raw_obj.get("photoUrl") or "").strip()
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return None


def extract_delivery_proof(
    notes: str | None, request_id: int
) -> dict[str, Any] | None:
    """Parse structured `[DeliveryProof: {...}]` metadata from Request.notes."""
    if not notes:
        return None
    m = _DELIVERY_PROOF_LINE_RE.search(notes)
    if not m:
        return None
    try:
        raw = json.loads(m.group(1))
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    confirmed_at = str(raw.get("confirmedAt") or "").strip()
    if not confirmed_at:
        return None
    return {
        "confirmedAt": confirmed_at,
        "recipientName": str(raw.get("recipientName") or "").strip(),
        "note": str(raw.get("note") or "").strip(),
        "photoBlob": _proof_photo_key(raw, request_id),
        "photoUrl": _resolve_proof_photo_url(raw, request_id),
    }


def merge_delivery_proof(
    existing_notes: str | None, proof: dict[str, Any] | None
) -> str | None:
    """Upsert or remove `[DeliveryProof: {...}]` inside Request.notes."""
    base = _DELIVERY_PROOF_LINE_RE.sub("", existing_notes or "").strip()
    if not proof:
        return base or None
    compact: dict[str, Any] = {
        "confirmedAt": str(proof.get("confirmedAt") or dj_tz.now().isoformat()),
        "recipientName": str(proof.get("recipientName") or "").strip()[:120],
        "note": str(proof.get("note") or "").strip()[:500],
    }
    if proof.get("photoBlob"):
        compact["photoBlob"] = str(proof["photoBlob"]).strip()[:300]
    elif proof.get("photoUrl"):
        compact["photoUrl"] = str(proof["photoUrl"]).strip()[:500]
    tag = f"[DeliveryProof: {json.dumps(compact, separators=(',', ':'))}]"
    return f"{base}\n{tag}" if base else tag


def _is_seeding_request(req: models.Request) -> bool:
    from events.activation_plans import classify_request_channel

    rt_name = getattr(getattr(req, "request_type", None), "name", None)
    ch = classify_request_channel(rt_name, getattr(req, "cases_to_be_shipped", None))
    return ch == "product_seeding"


def _verify_or_4xx(token: str) -> int | HttpResponse:
    try:
        return verify_case_drop_token(token)
    except SignatureExpired:
        return JsonResponse(
            {
                "error": "expired",
                "message": "This delivery confirmation link has expired.",
            },
            status=410,
        )
    except (BadSignature, ValueError):
        return JsonResponse(
            {
                "error": "invalid",
                "message": "This delivery confirmation link is invalid.",
            },
            status=400,
        )


def _load_seeding_request_or_404(req_id: int) -> models.Request | HttpResponse:
    req = (
        models.Request.objects.filter(id=req_id, deleted_at__isnull=True)
        .select_related(
            "tenant", "status", "request_type", "retailer", "location", "state"
        )
        .prefetch_related("request_product__product")
        .first()
    )
    if req is None or not _is_seeding_request(req):
        return JsonResponse(
            {"error": "not_found", "message": "Case drop stop not found."},
            status=404,
        )
    security_log.note_record(req)
    return req


def _brand_theme_primary(tenant) -> str | None:
    if tenant is None:
        return None
    try:
        from tenants.types import _tenant_primary_color

        return _tenant_primary_color(tenant)
    except Exception:
        return None


def _case_drop_payload(req: models.Request) -> dict[str, Any]:
    from events.activation_plans import _parse_int_cases

    tenant = getattr(req, "tenant", None)
    venue = (
        getattr(getattr(req, "retailer", None), "name", None)
        or getattr(req, "retailer_name", None)
        or getattr(req, "name", None)
        or "Case drop delivery"
    ).strip()
    city = tidy_city(getattr(getattr(req, "location", None), "name", None))
    state_code = getattr(getattr(req, "state", None), "code", None) or ""
    status_slug = (getattr(getattr(req, "status", None), "slug", None) or "pending").lower()
    tracking = parse_carrier_tracking(req.notes)
    proof = extract_delivery_proof(req.notes, req.id)
    proof_public = (
        {
            "confirmedAt": proof["confirmedAt"],
            "recipientName": proof["recipientName"],
            "note": proof["note"],
            "photoUrl": proof["photoUrl"],
        }
        if proof
        else None
    )
    dt = getattr(req, "date", None)
    scheduled_date = (
        dt.date().isoformat()
        if hasattr(dt, "date")
        else (str(dt)[:10] if dt else None)
    )
    products = [
        (getattr(getattr(rp, "product", None), "name", None) or "").strip()
        for rp in req.request_product.all()
    ]
    products = [p for p in products if p]
    return {
        "brandName": (getattr(tenant, "name", None) or "").strip(),
        "brandPrimaryColor": _brand_theme_primary(tenant),
        "venueName": venue,
        "address": (req.address or req.retailer_address or "").strip(),
        "city": city,
        "stateCode": state_code,
        "casesCommitted": _parse_int_cases(getattr(req, "cases_to_be_shipped", None)),
        "productNames": products,
        "onsitePoc": (req.onsite_poc or "").strip(),
        "scheduledDate": scheduled_date,
        "statusSlug": status_slug,
        "alreadyConfirmed": status_slug == "done" or proof_public is not None,
        "tracking": tracking,
        "deliveryProof": proof_public,
    }


def _extract_upload_from_request(
    request: HttpRequest,
) -> tuple[str, str, bytes | None, str | None] | HttpResponse:
    """Return (recipient_name, note, photo_bytes, content_type) or 4xx response."""
    ct = (request.content_type or "").lower()
    if ct.startswith("multipart/form-data"):
        recipient_name = (request.POST.get("recipientName") or "").strip()[:120]
        note = (request.POST.get("note") or "").strip()[:500]
        photo_file = request.FILES.get("photo")
        if photo_file is None:
            return recipient_name, note, None, None
        file_ct = (getattr(photo_file, "content_type", None) or "").split(";")[0].strip().lower()
        if file_ct not in _ALLOWED_IMAGE_TYPES:
            return JsonResponse(
                {
                    "error": "unsupported_type",
                    "message": "Please upload a JPG, PNG, WebP, or HEIC photo.",
                },
                status=400,
            )
        file_size = getattr(photo_file, "size", None)
        if isinstance(file_size, int) and file_size > _MAX_PHOTO_BYTES:
            return JsonResponse(
                {
                    "error": "too_large",
                    "message": "Photo exceeds the 15 MB limit.",
                },
                status=413,
            )
        data = photo_file.read()
        if len(data) > _MAX_PHOTO_BYTES:
            return JsonResponse(
                {
                    "error": "too_large",
                    "message": "Photo exceeds the 15 MB limit.",
                },
                status=413,
            )
        return recipient_name, note, data, file_ct

    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(
            {"error": "bad_request", "message": "Invalid JSON body."},
            status=400,
        )
    if not isinstance(body, dict):
        return JsonResponse(
            {"error": "bad_request", "message": "Request body must be a JSON object."},
            status=400,
        )
    recipient_name = str(body.get("recipientName") or "").strip()[:120]
    note = str(body.get("note") or "").strip()[:500]
    img_b64 = (body.get("imageBase64") or "").strip()
    if not img_b64:
        return recipient_name, note, None, None
    img_ct = str(body.get("contentType") or "image/jpeg").split(";")[0].strip().lower()
    if img_ct not in _ALLOWED_IMAGE_TYPES:
        return JsonResponse(
            {
                "error": "unsupported_type",
                "message": "Please upload a JPG, PNG, WebP, or HEIC photo.",
            },
            status=400,
        )
    if "," in img_b64 and img_b64.startswith("data:"):
        img_b64 = img_b64.split(",", 1)[1]
    if len(img_b64) > (_MAX_PHOTO_BYTES * 4) // 3 + 64:
        return JsonResponse(
            {"error": "too_large", "message": "Photo exceeds the 15 MB limit."},
            status=413,
        )
    try:
        data = base64.b64decode(img_b64, validate=True)
    except (binascii.Error, ValueError):
        return JsonResponse(
            {"error": "bad_image", "message": "Could not decode uploaded photo."},
            status=400,
        )
    if len(data) > _MAX_PHOTO_BYTES:
        return JsonResponse(
            {"error": "too_large", "message": "Photo exceeds the 15 MB limit."},
            status=413,
        )
    return recipient_name, note, data, img_ct


@csrf_exempt
@require_http_methods(["GET"])
def public_case_drop_view(request: HttpRequest, token: str) -> HttpResponse:
    """GET /api/public/case-drop/<token> — display info for QR proof card."""
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    loaded = _load_seeding_request_or_404(verified)
    if isinstance(loaded, HttpResponse):
        return loaded
    return JsonResponse(_case_drop_payload(loaded))


@csrf_exempt
@require_http_methods(["POST"])
def public_case_drop_confirm_view(request: HttpRequest, token: str) -> HttpResponse:
    """POST /api/public/case-drop/<token>/confirm — 1-tap Box Received + Photo."""
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    loaded = _load_seeding_request_or_404(verified)
    if isinstance(loaded, HttpResponse):
        return loaded
    req = loaded

    parsed = _extract_upload_from_request(request)
    if isinstance(parsed, HttpResponse):
        return parsed
    recipient_name, note, photo_bytes, photo_ct = parsed

    existing_proof = extract_delivery_proof(req.notes, req.id)
    photo_blob = existing_proof.get("photoBlob") if existing_proof else None
    photo_url = existing_proof.get("photoUrl") if existing_proof else None

    if photo_bytes is not None and photo_ct is not None:
        ext = _ALLOWED_IMAGE_TYPES[photo_ct]
        blob_name = f"case-drops/{req.tenant_id}/{req.id}/{uuid.uuid4().hex}.{ext}"
        try:
            upload_bytes(blob_name, photo_bytes, content_type=photo_ct)
        except Exception:
            logger.exception("case drop photo upload failed request_id=%s", req.id)
            return JsonResponse(
                {
                    "error": "upload_failed",
                    "message": "Could not save photo right now. Please try again.",
                },
                status=500,
            )
        photo_blob = blob_name
        photo_url = public_url(blob_name)

    final_recipient = recipient_name or (
        existing_proof.get("recipientName") if existing_proof else ""
    )
    final_note = note or (existing_proof.get("note") if existing_proof else "")
    confirmed_at = (
        existing_proof.get("confirmedAt")
        if existing_proof and existing_proof.get("confirmedAt")
        else dj_tz.now().isoformat()
    )

    proof_record: dict[str, Any] = {
        "confirmedAt": confirmed_at,
        "recipientName": final_recipient,
        "note": final_note,
    }
    if photo_blob:
        proof_record["photoBlob"] = photo_blob
    elif photo_url:
        proof_record["photoUrl"] = photo_url

    done_status = (
        models.RequestStatus.objects.filter(
            tenant_id=req.tenant_id, slug="done"
        ).first()
        or models.RequestStatus.objects.filter(slug="done").first()
    )
    update_fields = ["notes", "reviewed", "scheduling_status", "updated_at"]
    if done_status is not None:
        req.status = done_status
        update_fields.append("status")
    req.reviewed = True
    req.scheduling_status = models.SchedulingStatus.ALREADY_SCHEDULED
    req.notes = merge_delivery_proof(req.notes, proof_record)
    req.save(update_fields=update_fields)

    try:
        from inventory.service import decrement_stock_for_case_drop

        decrement_stock_for_case_drop(req)
    except Exception:  # noqa: BLE001
        logger.debug("case_drop inventory decrement skipped request=%s", req.id)

    try:
        from pilot.webhooks import dispatch_webhook_event

        store_name = (
            (req.retailer.name if getattr(req, "retailer_id", None) and req.retailer else "")
            or getattr(req, "retailer_name", "")
            or req.name
            or ""
        )
        dispatch_webhook_event(
            tenant_id=req.tenant_id,
            event_type="case_drop.delivered",
            data={
                "requestUuid": str(req.uuid),
                "storeName": store_name,
                "recipientName": final_recipient or "",
                "confirmedAt": confirmed_at,
                "hasPhoto": bool(photo_blob or photo_url),
            },
        )
    except Exception:  # noqa: BLE001
        logger.debug("case_drop.delivered webhook skipped request=%s", req.id)

    return JsonResponse({"ok": True, **_case_drop_payload(req)})
