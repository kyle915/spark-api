"""Live in-app Nano Banana Brand Kit Studio endpoints (zero DB migrations).

Two visual workflows powered by Google's Gemini Interactions API
(``gemini-nano-banana-2.1`` via ``POST /v1/interactions``) and gated behind
``GEMINI_API_KEY``, tenant-level JWT authorization, per-tenant hourly rate
limiting, and Spark's shared daily AI spend cap:

1. **1-Click SKU Studio Packshots** (``POST /api/brand-kit/studio/sku-packshot``)
   Takes a rough phone bottle/can upload (or regenerates from an existing
   ``Product.image``), turns it into a clean studio packshot on a transparent
   background (640x640 RGBA PNG), uploads to GCS, and updates
   ``events.Product.image`` directly — so Brand Kit, SKU Launch Scorecards,
   Store Dossiers, Buyer QBR Decks, and ``/training/:code`` all upgrade at once.

2. **Ideal Tasting Table Setup Reference Card**
   (``POST /api/brand-kit/studio/ideal-setup``)
   Generates a brand-specific 4:3 visual merchandising reference card using the
   brand's active SKUs (including up to 4 existing SKU packshots as multimodal
   reference images), target MSRP, talking points, and custom setup notes.
   Uploads to GCS and upserts a ``kind="image"`` entry labeled
   ``"Ideal Tasting Table Setup"`` inside ``Tenant.checkin_resources``,
   surfacing immediately on ``/brand-kit``, ``/checkin/:code``, and
   ``/training/:code``.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
import uuid as uuid_lib
from collections import deque
from typing import Any

import httpx
from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from PIL import Image, ImageOps

from events.models import Product
from tenants.models import (
    MAX_CHECKIN_RESOURCES,
    Tenant,
    TenantedUser,
    normalize_checkin_resources,
)
from utils.abuse.limiter import hit as abuse_hit
from utils.ai_telemetry import (
    is_daily_spend_cap_exceeded,
    record_ai_event,
    record_ai_usage,
)
from utils.gcs import (
    IMAGE_CACHE_CONTROL,
    download_blob_bytes,
    extract_blob_name_from_url,
    public_url,
    upload_bytes,
)
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import user_grants_ignite_admin

logger = logging.getLogger(__name__)

IDEAL_SETUP_RESOURCE_LABEL = "Ideal Tasting Table Setup"
DEFAULT_IMAGE_MODEL = "gemini-nano-banana-2.1"
DEFAULT_GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1"
GEMINI_API_REVISION = "2026-05-20"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
STUDIO_PER_TENANT_HOURLY_LIMIT = 20
ESTIMATED_IMAGE_COST_USD = 0.04
PACKSHOT_CANVAS_PX = 640
IDEAL_SETUP_SIZE = (1024, 768)

ALLOWED_IMAGE_MIMES = frozenset(
    {"image/jpeg", "image/jpg", "image/png", "image/webp"}
)


class StudioGenerationError(RuntimeError):
    """Domain error with an HTTP status code and machine-readable code."""

    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _gemini_api_key() -> str:
    return (getattr(settings, "GEMINI_API_KEY", "") or "").strip()


def _gemini_image_model() -> str:
    return (
        getattr(settings, "GEMINI_IMAGE_MODEL", "") or DEFAULT_IMAGE_MODEL
    ).strip()


def _gemini_api_base_url() -> str:
    return (
        getattr(settings, "GEMINI_API_BASE_URL", "") or DEFAULT_GEMINI_API_BASE_URL
    ).strip().rstrip("/")


def _authenticated_user(request: HttpRequest):
    """Resolve authenticated user from gqlauth JWT middleware or Django session."""
    try:
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY, get_user_or_error

        user_or_error = getattr(request, USER_OR_ERROR_KEY, None)
        if user_or_error is None:
            user_or_error = get_user_or_error(request)
        jwt_user = (
            getattr(user_or_error, "user", None) if user_or_error is not None else None
        )
        if jwt_user is not None and getattr(jwt_user, "is_authenticated", False):
            return jwt_user
    except Exception:  # noqa: BLE001
        logger.debug("brand_kit_studio JWT resolution fallback", exc_info=True)

    req_user = getattr(request, "user", None)
    if req_user is not None and getattr(req_user, "is_authenticated", False):
        return req_user
    return None


def _parse_uuid_or_none(value: str) -> uuid_lib.UUID | None:
    try:
        return uuid_lib.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None


def _resolve_tenant_for_user(user, raw_tenant_id: Any) -> Tenant:
    """Resolve and authorize tenant access for either Ignite admins or client users."""
    if raw_tenant_id is None or str(raw_tenant_id).strip() == "":
        raise StudioGenerationError(
            "missing_tenant", "A workspace (tenantId) is required.", status=400
        )

    tenant: Tenant | None = None
    tid_str = str(raw_tenant_id).strip()
    try:
        tid_int = resolve_id_to_int(tid_str)
    except Exception:  # noqa: BLE001
        tid_int = None

    if tid_int is not None:
        tenant = Tenant.objects.filter(pk=tid_int).first()
    if tenant is None:
        parsed_uuid = _parse_uuid_or_none(tid_str)
        if parsed_uuid is not None:
            tenant = Tenant.objects.filter(uuid=parsed_uuid).first()
    if tenant is None:
        raise StudioGenerationError(
            "tenant_not_found", "Workspace not found.", status=404
        )

    if user_grants_ignite_admin(user):
        return tenant

    user_pk = getattr(user, "pk", None)
    if not user_pk:
        raise StudioGenerationError(
            "forbidden", "You do not have access to this workspace.", status=403
        )

    has_membership = TenantedUser.objects.filter(
        user_id=user_pk,
        tenant_id=tenant.id,
        is_active=True,
    ).exists()
    if not has_membership:
        raise StudioGenerationError(
            "forbidden", "You do not have access to this workspace.", status=403
        )
    return tenant


def _resolve_product_for_tenant(tenant: Tenant, raw_product_id: Any) -> Product:
    if raw_product_id is None or str(raw_product_id).strip() == "":
        raise StudioGenerationError(
            "missing_product", "Select a SKU (productId) to generate a packshot.", status=400
        )
    pid_str = str(raw_product_id).strip()
    try:
        pid_int = resolve_id_to_int(pid_str)
    except Exception:  # noqa: BLE001
        pid_int = None

    product: Product | None = None
    if pid_int is not None:
        product = Product.objects.filter(
            pk=pid_int, tenant_id=tenant.id, is_archived=False
        ).first()
    if product is None:
        parsed_uuid = _parse_uuid_or_none(pid_str)
        if parsed_uuid is not None:
            product = Product.objects.filter(
                uuid=parsed_uuid, tenant_id=tenant.id, is_archived=False
            ).first()
    if product is None:
        raise StudioGenerationError(
            "product_not_found",
            "SKU not found in this workspace.",
            status=404,
        )
    return product


def _check_tenant_studio_rate_limit(tenant_id: int) -> None:
    try:
        res = abuse_hit(
            f"brand_kit_studio:t{tenant_id}:1h",
            limit=STUDIO_PER_TENANT_HOURLY_LIMIT,
            window_seconds=3600,
        )
        if not res.allowed:
            raise StudioGenerationError(
                "rate_limited",
                f"Workspace studio limit reached ({STUDIO_PER_TENANT_HOURLY_LIMIT} generations/hour). Try again soon.",
                status=429,
            )
    except StudioGenerationError:
        raise
    except Exception:  # noqa: BLE001 — fail open on limiter storage glitch
        logger.debug("brand_kit_studio rate limiter skipped", exc_info=True)


def _check_studio_availability() -> tuple[bool, str | None]:
    if not _gemini_api_key():
        return (
            False,
            "Nano Banana Studio requires GEMINI_API_KEY to be configured on the server.",
        )
    if is_daily_spend_cap_exceeded():
        return (
            False,
            "Spark's daily AI spend cap has been reached. Generation resets automatically in the next UTC window.",
        )
    return True, None


def extract_ideal_setup_from_tenant(tenant: Tenant) -> tuple[str | None, str]:
    """Return ``(image_url, note)`` for the tenant's Ideal Tasting Table Setup card."""
    rows = normalize_checkin_resources(getattr(tenant, "checkin_resources", None))
    for row in rows:
        label = (row.get("label") or "").strip().lower()
        kind = (row.get("kind") or "").strip().lower()
        if kind == "image" and (
            label == IDEAL_SETUP_RESOURCE_LABEL.lower()
            or "tasting table" in label
            or "ideal setup" in label
        ):
            url = (row.get("url") or "").strip()
            if url:
                return url, (row.get("note") or "").strip()
    return None, ""


def upsert_ideal_setup_resource(
    tenant: Tenant, *, image_url: str, note: str
) -> list[dict]:
    """Persist the Ideal Tasting Table Setup image inside ``Tenant.checkin_resources``.

    Replaces any prior Ideal Tasting Table Setup entry while preserving other
    prep links and respecting ``MAX_CHECKIN_RESOURCES`` (6) — zero DB migrations.
    """
    existing = normalize_checkin_resources(getattr(tenant, "checkin_resources", None))
    kept = [
        row
        for row in existing
        if not (
            (row.get("kind") or "").strip().lower() == "image"
            and (row.get("label") or "").strip().lower()
            == IDEAL_SETUP_RESOURCE_LABEL.lower()
        )
    ]
    entry: dict[str, str] = {
        "label": IDEAL_SETUP_RESOURCE_LABEL,
        "kind": "image",
        "url": image_url.strip(),
    }
    clean_note = " ".join((note or "").split())[:140]
    if clean_note:
        entry["note"] = clean_note

    if len(kept) >= MAX_CHECKIN_RESOURCES:
        # Preserve non-image PDFs/guides first; replace the oldest trailing slot.
        kept = kept[: MAX_CHECKIN_RESOURCES - 1]

    updated = normalize_checkin_resources([entry, *kept])
    tenant.checkin_resources = updated
    tenant.save(update_fields=["checkin_resources"])
    return updated


def _prepare_reference_image(raw_bytes: bytes, *, max_side: int = 1024) -> tuple[bytes, str]:
    """Validate and resize an input image to a clean JPEG/PNG payload for Gemini."""
    if not raw_bytes:
        raise StudioGenerationError(
            "empty_image", "Uploaded image file is empty.", status=400
        )
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise StudioGenerationError(
            "file_too_large", "Image must be 10 MB or smaller.", status=400
        )
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            if w < 16 or h < 16:
                raise StudioGenerationError(
                    "invalid_image", "Image dimensions are too small.", status=400
                )
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            if img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                img.convert("RGBA").save(buf, format="PNG", optimize=True)
                return buf.getvalue(), "image/png"
            img.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except StudioGenerationError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise StudioGenerationError(
            "invalid_image",
            "Could not decode image. Please upload a JPG, PNG, or WebP photo.",
            status=400,
        ) from exc


def _has_transparent_border(rgba: Image.Image) -> bool:
    w, h = rgba.size
    corners = [
        rgba.getpixel((0, 0)),
        rgba.getpixel((w - 1, 0)),
        rgba.getpixel((0, h - 1)),
        rgba.getpixel((w - 1, h - 1)),
    ]
    return sum(1 for px in corners if px[3] < 40) >= 3


def _flood_remove_uniform_backdrop(rgba: Image.Image, tolerance: int = 34) -> Image.Image:
    """Border flood-fill cutout when a model returns an opaque studio backdrop."""
    w, h = rgba.size
    pixels = rgba.load()
    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
    # Only strip backdrop if the 4 corners agree closely (solid white/gray/chroma).
    ref_r = sum(c[0] for c in corners) // 4
    ref_g = sum(c[1] for c in corners) // 4
    ref_b = sum(c[2] for c in corners) // 4
    for c in corners:
        if (
            abs(c[0] - ref_r) > 28
            or abs(c[1] - ref_g) > 28
            or abs(c[2] - ref_b) > 28
        ):
            return rgba

    visited = bytearray(w * h)
    q: deque[tuple[int, int]] = deque()
    for sx, sy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        idx = sy * w + sx
        if not visited[idx]:
            visited[idx] = 1
            q.append((sx, sy))

    tol_sq = tolerance * tolerance
    soft_sq = (tolerance + 18) * (tolerance + 18)
    out = rgba.copy()
    out_px = out.load()

    while q:
        x, y = q.popleft()
        r, g, b, a = pixels[x, y]
        dr = r - ref_r
        dg = g - ref_g
        db = b - ref_b
        dist_sq = dr * dr + dg * dg + db * db
        if dist_sq <= tol_sq:
            out_px[x, y] = (r, g, b, 0)
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    nidx = ny * w + nx
                    if not visited[nidx]:
                        visited[nidx] = 1
                        q.append((nx, ny))
        elif dist_sq <= soft_sq:
            ratio = (dist_sq - tol_sq) / max(1, (soft_sq - tol_sq))
            out_px[x, y] = (r, g, b, int(a * ratio))

    return out


def _normalize_studio_packshot_png(raw_bytes: bytes) -> bytes:
    """Normalize a generated packshot into a centered 640x640 transparent PNG."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        rgba = img.convert("RGBA")
        if not _has_transparent_border(rgba):
            rgba = _flood_remove_uniform_backdrop(rgba)

        bbox = rgba.getbbox()
        if bbox:
            rgba = rgba.crop(bbox)

        inner = int(PACKSHOT_CANVAS_PX * 0.86)
        rgba.thumbnail((inner, inner), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (PACKSHOT_CANVAS_PX, PACKSHOT_CANVAS_PX), (0, 0, 0, 0))
        x = (PACKSHOT_CANVAS_PX - rgba.width) // 2
        y = (PACKSHOT_CANVAS_PX - rgba.height) // 2
        canvas.paste(rgba, (x, y), rgba)

        buf = io.BytesIO()
        canvas.save(buf, format="PNG", optimize=True)
        return buf.getvalue()


def _normalize_ideal_setup_jpeg(raw_bytes: bytes) -> bytes:
    """Normalize a generated Ideal Tasting Table Setup photo into a crisp 4:3 JPEG."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        rgb = ImageOps.fit(
            img.convert("RGB"),
            IDEAL_SETUP_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=86, optimize=True, progressive=True)
        return buf.getvalue()


def _extract_image_bytes_from_interaction(payload: dict[str, Any]) -> tuple[bytes, str]:
    """Extract inline base64 image bytes from a Gemini Interactions API response."""
    # Shape 1: top-level convenience field `output_image`
    out_img = payload.get("output_image")
    if isinstance(out_img, dict) and out_img.get("data"):
        return (
            base64.b64decode(out_img["data"]),
            str(out_img.get("mime_type") or "image/png"),
        )

    # Shape 2: canonical Interactions `steps[]` -> `model_output` -> `content[]`
    for step in payload.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if step.get("type") not in ("model_output", None):
            continue
        for block in step.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "image" and block.get("data"):
                return (
                    base64.b64decode(block["data"]),
                    str(block.get("mime_type") or "image/png"),
                )

    # Shape 3: `outputs[]` list of typed content blocks
    for block in payload.get("outputs") or []:
        if isinstance(block, dict) and block.get("type") == "image" and block.get("data"):
            return (
                base64.b64decode(block["data"]),
                str(block.get("mime_type") or "image/png"),
            )

    raise StudioGenerationError(
        "empty_model_output",
        "Nano Banana did not return an image. Please retry with a clearer photo or prompt.",
        status=502,
    )


def call_gemini_image_interaction(
    *,
    input_blocks: list[dict[str, Any]],
    response_format: dict[str, Any],
    feature: str,
    tenant: Tenant,
) -> tuple[bytes, str, str]:
    """Call Gemini ``POST /v1/interactions`` using ``gemini-nano-banana-2.1``.

    Returns ``(image_bytes, mime_type, model_used)``.
    """
    api_key = _gemini_api_key()
    if not api_key:
        raise StudioGenerationError(
            "not_configured",
            "Nano Banana Studio requires GEMINI_API_KEY to be configured on the server.",
            status=503,
        )
    if is_daily_spend_cap_exceeded():
        raise StudioGenerationError(
            "daily_cap_exceeded",
            "Spark's daily AI spend cap has been reached. Try again after the daily reset.",
            status=429,
        )

    model = _gemini_image_model()
    url = f"{_gemini_api_base_url()}/interactions"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
        "Api-Revision": GEMINI_API_REVISION,
    }
    body: dict[str, Any] = {
        "model": model,
        "store": False,
        "input": input_blocks,
        "response_format": response_format,
    }

    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=75.0) as client:
            resp = client.post(url, headers=headers, json=body)
            # Some model builds reject `background: "transparent"` with 400;
            # retry cleanly once without `background` so Pillow cutouts still work.
            if (
                resp.status_code == 400
                and isinstance(response_format, dict)
                and "background" in response_format
            ):
                retry_fmt = {
                    k: v for k, v in response_format.items() if k != "background"
                }
                body["response_format"] = retry_fmt
                resp = client.post(url, headers=headers, json=body)
    except httpx.TimeoutException as exc:
        record_ai_event(kind=feature, model=model, error=True)
        raise StudioGenerationError(
            "upstream_timeout",
            "Studio image generation timed out. Please try again.",
            status=504,
        ) from exc
    except httpx.HTTPError as exc:
        record_ai_event(kind=feature, model=model, error=True)
        raise StudioGenerationError(
            "upstream_network_error",
            "Could not reach Gemini image service. Please try again shortly.",
            status=502,
        ) from exc

    latency_ms = int((time.monotonic() - t0) * 1000)
    if resp.status_code >= 400:
        record_ai_event(kind=feature, model=model, error=True)
        logger.warning(
            "brand_kit_studio Gemini HTTP %s model=%s body=%s",
            resp.status_code,
            model,
            resp.text[:300],
        )
        raise StudioGenerationError(
            "upstream_error",
            f"Studio image generation failed (HTTP {resp.status_code}). Please try again.",
            status=502 if resp.status_code >= 500 else 422,
        )

    try:
        data = resp.json()
    except ValueError as exc:
        record_ai_event(kind=feature, model=model, error=True)
        raise StudioGenerationError(
            "invalid_upstream_json",
            "Received an unexpected response from Gemini image service.",
            status=502,
        ) from exc

    img_bytes, img_mime = _extract_image_bytes_from_interaction(data)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = int(usage.get("total_input_tokens") or usage.get("input_tokens") or 0)
    out_tok = int(usage.get("total_output_tokens") or usage.get("output_tokens") or 0)
    record_ai_usage(
        kind=feature,
        model=model,
        input_tokens=in_tok,
        output_tokens=out_tok,
        latency_ms=latency_ms,
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        cost_override_usd=ESTIMATED_IMAGE_COST_USD,
    )
    return img_bytes, img_mime, model


def generate_sku_studio_packshot(
    *,
    tenant: Tenant,
    product: Product,
    source_image_bytes: bytes | None,
    style_notes: str = "",
    actor: object | None = None,
) -> dict[str, Any]:
    """Generate and persist a transparent studio packshot onto ``Product.image``."""
    _check_tenant_studio_rate_limit(tenant.id)

    raw_source = source_image_bytes
    if not raw_source:
        existing_blob = getattr(product.image, "name", None) if product.image else None
        if not existing_blob:
            raise StudioGenerationError(
                "missing_source_image",
                "Upload a phone photo of this bottle or can to generate a studio packshot.",
                status=400,
            )
        clean_blob = extract_blob_name_from_url(existing_blob)
        raw_source = download_blob_bytes(clean_blob) if clean_blob else None
        if not raw_source:
            raise StudioGenerationError(
                "source_image_unavailable",
                "Could not read the existing SKU image. Please upload a fresh photo.",
                status=400,
            )

    ref_bytes, ref_mime = _prepare_reference_image(raw_source, max_side=1024)
    extra = " ".join((style_notes or "").split())[:220]
    prompt_parts = [
        f"Commercial CPG beverage studio packshot of the exact product '{product.name}' by '{tenant.name}' shown in the reference photo.",
        "Preserve the EXACT label typography, brand logo, colors, bottle/can silhouette, and packaging details verbatim — do not invent or misspell label text.",
        "Remove the messy real-world background, hands, glare, clutter, and shadows completely. Straighten the bottle/can upright, dead-center, shot straight-on at eye level with crisp studio softbox lighting, subtle realistic specular highlights, and clean isolated transparent background.",
        "Output ONLY the standalone isolated product with generous margin around all sides, no props, no text banners, no watermarks.",
    ]
    if extra:
        prompt_parts.append(f"Additional art direction: {extra}.")

    input_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": " ".join(prompt_parts)},
        {
            "type": "image",
            "data": base64.b64encode(ref_bytes).decode("ascii"),
            "mime_type": ref_mime,
        },
    ]
    generated_raw, _, model_used = call_gemini_image_interaction(
        input_blocks=input_blocks,
        response_format={
            "type": "image",
            "mime_type": "image/png",
            "aspect_ratio": "1:1",
            "image_size": "1K",
            "background": "transparent",
        },
        feature="brand_kit_sku_packshot",
        tenant=tenant,
    )

    clean_png = _normalize_studio_packshot_png(generated_raw)
    ts = int(time.time())
    blob_name = f"products/studio/{tenant.id}/sku_{product.id}_{ts}.png"
    upload_bytes(
        blob_name,
        clean_png,
        content_type="image/png",
        cache_control=IMAGE_CACHE_CONTROL,
    )

    product.image.name = blob_name
    update_fields = ["image"]
    if actor is not None and getattr(actor, "pk", None):
        product.updated_by = actor
        update_fields.append("updated_by")
    product.save(update_fields=update_fields)

    return {
        "ok": True,
        "productId": str(product.id),
        "productName": product.name,
        "blobName": blob_name,
        "imageUrl": public_url(blob_name, durable=True),
        "model": model_used,
        "estimatedCostUsd": ESTIMATED_IMAGE_COST_USD,
    }


def generate_ideal_tasting_setup(
    *,
    tenant: Tenant,
    setup_notes: str = "",
    table_style: str = "",
) -> dict[str, Any]:
    """Generate a brand-specific 4:3 Ideal Tasting Table Setup reference card."""
    _check_tenant_studio_rate_limit(tenant.id)

    products = list(
        Product.objects.filter(tenant_id=tenant.id, is_archived=False)
        .select_related("product_type")
        .order_by("product_type__name", "name", "id")[:12]
    )
    sku_names = [p.name.strip() for p in products if (p.name or "").strip()]

    # Attach up to 4 existing SKU images as multimodal reference assets so
    # Nano Banana 2.1 renders the brand's REAL bottles/cans on the tasting table.
    ref_blocks: list[dict[str, Any]] = []
    for p in products:
        if len(ref_blocks) >= 4:
            break
        blob = getattr(p.image, "name", None) if p.image else None
        if not blob:
            continue
        try:
            clean_blob = extract_blob_name_from_url(blob)
            raw = download_blob_bytes(clean_blob) if clean_blob else None
            if not raw:
                continue
            prep_bytes, prep_mime = _prepare_reference_image(raw, max_side=768)
            ref_blocks.append(
                {
                    "type": "image",
                    "data": base64.b64encode(prep_bytes).decode("ascii"),
                    "mime_type": prep_mime,
                }
            )
        except Exception:  # noqa: BLE001 — fail open if a single SKU image fails
            continue

    from tenants.brand_kit import _format_msrp, effective_target_msrp

    msrp = _format_msrp(effective_target_msrp(tenant))
    talking_points = " ".join((getattr(tenant, "ba_product_notes", "") or "").split())[
        :360
    ]
    custom_notes = " ".join((setup_notes or "").split())[:300]
    style_hint = " ".join((table_style or "").split())[:120]

    prompt_lines = [
        f"Photorealistic retail field-marketing training reference photograph showing the IDEAL in-store tasting table setup for CPG brand '{tenant.name}' inside a bright, upscale specialty grocery store aisle.",
        "Shot at a clear 3/4 eye-level merchandising angle (4:3 framing) so a brand ambassador can replicate the exact setup in 2 minutes.",
        "Table layout requirements: crisp pressed matte charcoal or linen tablecloth, neatly lined-up chilled product cans/bottles facing forward in clean rows, a stainless-steel ice bucket keeping backup units ice-cold, a tidy stack of clear 2oz tasting cups on a clean tray, a small framed tabletop brand display card, and zero clutter or personal bags.",
    ]
    if sku_names:
        prompt_lines.append(
            f"Featured SKUs on the table: {', '.join(sku_names[:6])}."
        )
    if ref_blocks:
        prompt_lines.append(
            "Use the attached SKU product reference photos verbatim so the cans/bottles on the tasting table match the exact real brand packaging."
        )
    if msrp:
        prompt_lines.append(
            f"Include a clean subtle tabletop price callout showing ${msrp}."
        )
    if style_hint:
        prompt_lines.append(f"Table aesthetic & setting: {style_hint}.")
    if custom_notes:
        prompt_lines.append(f"Mandatory merchandising details: {custom_notes}.")
    elif talking_points:
        prompt_lines.append(
            f"Brand positioning context (do not print long paragraphs): {talking_points[:200]}."
        )
    prompt_lines.append(
        "No people blocking the table, natural grocery store lighting, realistic depth of field, authentic documentary photography — not a 3D render or cartoon."
    )

    input_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": " ".join(prompt_lines)},
        *ref_blocks,
    ]
    generated_raw, _, model_used = call_gemini_image_interaction(
        input_blocks=input_blocks,
        response_format={
            "type": "image",
            "mime_type": "image/jpeg",
            "aspect_ratio": "4:3",
            "image_size": "1K",
        },
        feature="brand_kit_ideal_setup",
        tenant=tenant,
    )

    clean_jpg = _normalize_ideal_setup_jpeg(generated_raw)
    ts = int(time.time())
    blob_name = f"brand-kit/setup/{tenant.id}/ideal_setup_{ts}.jpg"
    upload_bytes(
        blob_name,
        clean_jpg,
        content_type="image/jpeg",
        cache_control=IMAGE_CACHE_CONTROL,
    )

    image_url = public_url(blob_name, durable=True) or ""
    note_text = (
        custom_notes[:140]
        if custom_notes
        else f"Chilled display, forward-facing SKUs{f', ${msrp} MSRP callout' if msrp else ''}, clean tasting cups & ice bucket."
    )
    upsert_ideal_setup_resource(tenant, image_url=image_url, note=note_text)

    return {
        "ok": True,
        "blobName": blob_name,
        "imageUrl": image_url,
        "note": note_text,
        "model": model_used,
        "skuCountReferenced": len(ref_blocks),
        "estimatedCostUsd": ESTIMATED_IMAGE_COST_USD,
    }


def _error_response(exc: StudioGenerationError) -> JsonResponse:
    resp = JsonResponse(
        {"ok": False, "error": exc.code, "message": exc.message},
        status=exc.status,
    )
    resp["Cache-Control"] = "no-store"
    return resp


@csrf_exempt
@require_GET
def brand_kit_studio_status_view(request: HttpRequest) -> JsonResponse:
    """GET `/api/brand-kit/studio/status?tenantId=<id>` — Nano Banana readiness."""
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )
    try:
        tenant = _resolve_tenant_for_user(user, request.GET.get("tenantId"))
    except StudioGenerationError as exc:
        return _error_response(exc)

    available, reason = _check_studio_availability()
    ideal_url, ideal_note = extract_ideal_setup_from_tenant(tenant)
    resp = JsonResponse(
        {
            "ok": True,
            "available": available,
            "configured": bool(_gemini_api_key()),
            "dailyCapExceeded": is_daily_spend_cap_exceeded(),
            "model": _gemini_image_model(),
            "idealSetupImageUrl": ideal_url,
            "idealSetupNote": ideal_note,
            "reason": reason,
        }
    )
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
def brand_kit_studio_sku_packshot_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/sku-packshot` — 1-click SKU studio packshot."""
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )

    content_type = (request.META.get("CONTENT_TYPE") or "").lower()
    source_bytes: bytes | None = None
    if content_type.startswith("multipart/form-data"):
        tenant_id_raw = request.POST.get("tenantId")
        product_id_raw = request.POST.get("productId")
        style_notes = request.POST.get("styleNotes") or ""
        uploaded = request.FILES.get("file")
        if uploaded is not None:
            if uploaded.size and uploaded.size > MAX_UPLOAD_BYTES:
                return _error_response(
                    StudioGenerationError(
                        "file_too_large",
                        "Image must be 10 MB or smaller.",
                        status=400,
                    )
                )
            mime = (getattr(uploaded, "content_type", "") or "").lower().strip()
            if mime and mime not in ALLOWED_IMAGE_MIMES and mime != "application/octet-stream":
                return _error_response(
                    StudioGenerationError(
                        "unsupported_media_type",
                        "Upload a JPG, PNG, or WebP bottle/can photo.",
                        status=400,
                    )
                )
            source_bytes = uploaded.read()
    else:
        try:
            body = json.loads((request.body or b"{}").decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        tenant_id_raw = body.get("tenantId")
        product_id_raw = body.get("productId")
        style_notes = str(body.get("styleNotes") or "")

    try:
        tenant = _resolve_tenant_for_user(user, tenant_id_raw)
        product = _resolve_product_for_tenant(tenant, product_id_raw)
        result = generate_sku_studio_packshot(
            tenant=tenant,
            product=product,
            source_image_bytes=source_bytes,
            style_notes=style_notes,
            actor=user,
        )
    except StudioGenerationError as exc:
        return _error_response(exc)

    resp = JsonResponse(result)
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
def brand_kit_studio_ideal_setup_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/ideal-setup` — Ideal Tasting Table Setup card."""
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {"ok": False, "error": "authentication_required", "message": "Sign in required."},
            status=401,
        )
    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    try:
        tenant = _resolve_tenant_for_user(user, body.get("tenantId"))
        result = generate_ideal_tasting_setup(
            tenant=tenant,
            setup_notes=str(body.get("setupNotes") or ""),
            table_style=str(body.get("tableStyle") or ""),
        )
    except StudioGenerationError as exc:
        return _error_response(exc)

    resp = JsonResponse(result)
    resp["Cache-Control"] = "private, no-store"
    return resp
