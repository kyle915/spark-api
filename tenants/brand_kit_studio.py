"""Live in-app OpenAI Brand Kit Visual Studio endpoints (zero DB migrations).

Two visual workflows powered by OpenAI's Images REST API
(``gpt-image-2.6-sunburst`` with automatic ``gpt-image-2.6-flare`` and
legacy ``gpt-image-1.5`` / ``gpt-image-1`` fallback via
``POST /v1/images/edits`` and ``POST /v1/images/generations``) reusing Spark's
existing ``OPENAI_API_KEY``, tenant-level JWT authorization, per-tenant hourly
rate limiting, and shared daily AI spend cap:

1. **1-Click SKU Studio Packshots** (``POST /api/brand-kit/studio/sku-packshot``)
   Takes a rough phone bottle/can upload (or regenerates from an existing
   ``Product.image``), calls OpenAI ``/v1/images/edits`` with
   ``background="transparent"`` and ``output_format="png"``, normalizes to a
   centered 640x640 RGBA transparent PNG, uploads to GCS, and updates
   ``events.Product.image`` directly — so Brand Kit, SKU Launch Scorecards,
   Store Dossiers, Buyer QBR Decks, and ``/training/:code`` all upgrade at once.

2. **Ideal Tasting Table Setup Reference Card**
   (``POST /api/brand-kit/studio/ideal-setup``)
   Generates a brand-specific 4:3 visual merchandising reference card using the
   brand's active SKUs (passing up to 4 existing SKU packshots to
   ``/v1/images/edits`` via ``image[]`` when available, or ``/v1/images/generations``
   when no SKU photos exist yet), target MSRP, talking points, and custom setup
   notes. Uploads to GCS and upserts a ``kind="image"`` entry labeled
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
    Role,
    Tenant,
    TenantCommentInsight,
    TenantedUser,
    User,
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
    public_url,
    upload_bytes,
)
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import user_grants_ignite_admin
from utils.stored_links import (
    BRAND_HELP_FOLDERS,
    BRAND_PICTURE_FOLDERS,
    CATALOG_PICTURE_FOLDERS,
    healed_link,
    saved_file_key,
    saved_file_url,
)

logger = logging.getLogger(__name__)

IDEAL_SETUP_RESOURCE_LABEL = "Ideal Tasting Table Setup"
SKU_PREV_INSIGHT_KIND = "studio_sku_prev"
PITCH_COVER_INSIGHT_KIND = "studio_pitch_cover"
PITCH_COVER_SOURCE_HASH = "active"
SHELF_CONCEPT_INSIGHT_KIND = "studio_shelf_concept"
SHELF_CONCEPT_SOURCE_HASH = "active"
DEFAULT_IMAGE_MODEL = "gpt-image-2.6-sunburst"
DEFAULT_IMAGE_FALLBACK_MODEL = "gpt-image-2.6-flare"
_LEGACY_IMAGE_FALLBACK_MODELS = ("gpt-image-1.5", "gpt-image-1")
DEFAULT_OPENAI_API_BASE_URL = "https://api.openai.com/v1"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
STUDIO_PER_TENANT_HOURLY_LIMIT = 20
ESTIMATED_PACKSHOT_COST_USD = 0.08
ESTIMATED_SETUP_COST_USD = 0.06
ESTIMATED_PITCH_COVER_COST_USD = 0.08
ESTIMATED_SHELF_CONCEPT_COST_USD = 0.08
PACKSHOT_CANVAS_PX = 640
IDEAL_SETUP_SIZE = (1024, 768)
PITCH_COVER_SIZE = (1600, 900)
SHELF_CONCEPT_SIZE = (1600, 900)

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


def _openai_api_key() -> str:
    return (getattr(settings, "OPENAI_API_KEY", "") or "").strip()


def _openai_image_model() -> str:
    return (
        getattr(settings, "OPENAI_IMAGE_MODEL", "") or DEFAULT_IMAGE_MODEL
    ).strip()


def _openai_image_fallback_model() -> str:
    return (
        getattr(settings, "OPENAI_IMAGE_FALLBACK_MODEL", "")
        or DEFAULT_IMAGE_FALLBACK_MODEL
    ).strip()


def _openai_api_base_url() -> str:
    return (
        getattr(settings, "OPENAI_API_BASE_URL", "")
        or DEFAULT_OPENAI_API_BASE_URL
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
        if (
            jwt_user is not None
            and getattr(jwt_user, "is_authenticated", False)
            and getattr(jwt_user, "is_active", True)
        ):
            return jwt_user
    except Exception:  # noqa: BLE001
        logger.debug("brand_kit_studio JWT resolution fallback", exc_info=True)

    req_user = getattr(request, "user", None)
    if (
        req_user is not None
        and getattr(req_user, "is_authenticated", False)
        and getattr(req_user, "is_active", True)
    ):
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


def _resolve_tenant_to_change(user, raw_tenant_id: Any) -> Tenant:
    """The same, for a call that replaces the brand's images. An ambassador is
    a member of every brand they are booked by, so that is not enough here."""
    from events.distributor_scope import brand_memberships

    tenant = _resolve_tenant_for_user(user, raw_tenant_id)
    if (
        User.objects.filter(pk=user.pk, role__slug=Role.AMBASSADOR_SLUG).exists()
        and not user_grants_ignite_admin(user)
        and not brand_memberships(user).filter(tenant_id=tenant.id).exists()
    ):
        raise StudioGenerationError(
            "forbidden", "Ambassador accounts can't make this change.", status=403
        )
    return tenant


def _resolve_product_for_tenant(tenant: Tenant, raw_product_id: Any) -> Product:
    if raw_product_id is None or str(raw_product_id).strip() == "":
        raise StudioGenerationError(
            "missing_product",
            "Select a SKU (productId) to generate a packshot.",
            status=400,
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
    if not _openai_api_key():
        return (
            False,
            "Brand Visual Studio requires OPENAI_API_KEY to be configured on the server.",
        )
    if is_daily_spend_cap_exceeded():
        return (
            False,
            "Spark's daily AI spend cap has been reached. Generation resets automatically in the next UTC window.",
        )
    return True, None


def _saved_picture_url(payload: dict[str, Any]) -> str:
    """A lasting link for a saved studio picture, built from its file key.

    The saved ``imageUrl`` is used only when there is no key: it may be a plain
    address in our bucket, which does not open any more.
    """
    url = saved_file_url(
        payload.get("blobName"), CATALOG_PICTURE_FOLDERS, durable=True
    )
    return url or healed_link(
        str(payload.get("imageUrl") or "").strip(), BRAND_PICTURE_FOLDERS
    )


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
            url = healed_link((row.get("url") or "").strip(), BRAND_HELP_FOLDERS)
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
        kept = kept[: MAX_CHECKIN_RESOURCES - 1]

    updated = normalize_checkin_resources([entry, *kept])
    tenant.checkin_resources = updated
    tenant.save(update_fields=["checkin_resources"])
    return updated


def _record_previous_sku_blob(
    tenant: Tenant, *, product_id: int, previous_blob: str
) -> None:
    """Persist previous SKU blob in ``TenantCommentInsight`` for 1-click Undo/Revert."""
    clean = (previous_blob or "").strip()
    if not clean:
        return
    try:
        TenantCommentInsight.objects.update_or_create(
            tenant=tenant,
            kind=SKU_PREV_INSIGHT_KIND,
            source_hash=f"sku:{int(product_id)}",
            defaults={
                "payload": {
                    "blobName": clean,
                    "imageUrl": saved_file_url(
                        clean, CATALOG_PICTURE_FOLDERS, durable=True
                    )
                    or "",
                    "savedAt": int(time.time()),
                }
            },
        )
    except Exception:  # noqa: BLE001 — undo history must never block packshot save
        logger.debug("brand_kit_studio previous SKU record skipped", exc_info=True)


def extract_previous_sku_blob(
    tenant: Tenant, *, product_id: int
) -> tuple[str | None, str]:
    """Return ``(blob_name, image_url)`` for a SKU's prior photo, if stored."""
    try:
        row = TenantCommentInsight.objects.filter(
            tenant_id=tenant.id,
            kind=SKU_PREV_INSIGHT_KIND,
            source_hash=f"sku:{int(product_id)}",
        ).first()
        if row and isinstance(row.payload, dict):
            blob = str(row.payload.get("blobName") or "").strip()
            if blob:
                return blob, _saved_picture_url(row.payload)
    except Exception:  # noqa: BLE001
        logger.debug("brand_kit_studio previous SKU lookup skipped", exc_info=True)
    return None, ""


def extract_pitch_cover_from_tenant(tenant: Tenant) -> tuple[str | None, str]:
    """Return ``(image_url, note)`` for the tenant's Buyer Proof Pack / Pitch Cover."""
    try:
        row = TenantCommentInsight.objects.filter(
            tenant_id=tenant.id,
            kind=PITCH_COVER_INSIGHT_KIND,
            source_hash=PITCH_COVER_SOURCE_HASH,
        ).first()
        if row and isinstance(row.payload, dict):
            url = _saved_picture_url(row.payload)
            if url:
                return url, str(row.payload.get("note") or "").strip()
    except Exception:  # noqa: BLE001
        logger.debug("brand_kit_studio pitch cover lookup skipped", exc_info=True)
    return None, ""


def upsert_pitch_cover_asset(
    tenant: Tenant, *, image_url: str, blob_name: str, note: str, style: str = ""
) -> dict[str, Any]:
    """Persist the active 16:9 Buyer Proof Pack / Pitch Cover (zero migrations)."""
    clean_note = " ".join((note or "").split())[:180]
    clean_style = " ".join((style or "").split())[:120]
    payload = {
        "imageUrl": image_url.strip(),
        "blobName": blob_name.strip(),
        "note": clean_note,
        "style": clean_style,
        "updatedAt": int(time.time()),
    }
    TenantCommentInsight.objects.update_or_create(
        tenant=tenant,
        kind=PITCH_COVER_INSIGHT_KIND,
        source_hash=PITCH_COVER_SOURCE_HASH,
        defaults={"payload": payload},
    )
    return payload


def extract_shelf_concept_from_tenant(tenant: Tenant) -> tuple[str | None, str, str]:
    """Return ``(image_url, note, retail_format)`` for the tenant's Retailer Shelf Concept."""
    try:
        row = TenantCommentInsight.objects.filter(
            tenant_id=tenant.id,
            kind=SHELF_CONCEPT_INSIGHT_KIND,
            source_hash=SHELF_CONCEPT_SOURCE_HASH,
        ).first()
        if row and isinstance(row.payload, dict):
            url = _saved_picture_url(row.payload)
            if url:
                return (
                    url,
                    str(row.payload.get("note") or "").strip(),
                    str(row.payload.get("retailFormat") or "").strip(),
                )
    except Exception:  # noqa: BLE001
        logger.debug("brand_kit_studio shelf concept lookup skipped", exc_info=True)
    return None, "", ""


def upsert_shelf_concept_asset(
    tenant: Tenant,
    *,
    image_url: str,
    blob_name: str,
    note: str,
    retail_format: str = "",
) -> dict[str, Any]:
    """Persist the active 16:9 Retailer Endcap / Cold-Box Concept (zero migrations)."""
    clean_note = " ".join((note or "").split())[:180]
    clean_format = " ".join((retail_format or "").split())[:140]
    payload = {
        "imageUrl": image_url.strip(),
        "blobName": blob_name.strip(),
        "note": clean_note,
        "retailFormat": clean_format,
        "updatedAt": int(time.time()),
    }
    TenantCommentInsight.objects.update_or_create(
        tenant=tenant,
        kind=SHELF_CONCEPT_INSIGHT_KIND,
        source_hash=SHELF_CONCEPT_SOURCE_HASH,
        defaults={"payload": payload},
    )
    return payload


def _prepare_reference_image(
    raw_bytes: bytes, *, max_side: int = 1024
) -> tuple[bytes, str, str]:
    """Validate and resize an input image to clean PNG/JPEG bytes for OpenAI."""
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
                return buf.getvalue(), "image/png", "png"
            img.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
            return buf.getvalue(), "image/jpeg", "jpg"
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


def _flood_remove_uniform_backdrop(
    rgba: Image.Image, tolerance: int = 34
) -> Image.Image:
    """Border flood-fill cutout if an image model returns an opaque studio backdrop."""
    w, h = rgba.size
    pixels = rgba.load()
    corners = [
        pixels[0, 0],
        pixels[w - 1, 0],
        pixels[0, h - 1],
        pixels[w - 1, h - 1],
    ]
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
        canvas = Image.new(
            "RGBA", (PACKSHOT_CANVAS_PX, PACKSHOT_CANVAS_PX), (0, 0, 0, 0)
        )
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


def _normalize_pitch_cover_jpeg(raw_bytes: bytes) -> bytes:
    """Normalize a generated Buyer Proof Pack / Pitch Cover into a crisp 16:9 JPEG."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        rgb = ImageOps.fit(
            img.convert("RGB"),
            PITCH_COVER_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=90, optimize=True, progressive=True)
        return buf.getvalue()


def _extract_openai_image_bytes(payload: dict[str, Any]) -> bytes:
    items = payload.get("data")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("b64_json"):
                return base64.b64decode(item["b64_json"])
    raise StudioGenerationError(
        "empty_model_output",
        "OpenAI image studio did not return an image. Please retry with a clearer photo or prompt.",
        status=502,
    )


def _candidate_models() -> list[str]:
    primary = _openai_image_model()
    fallback = _openai_image_fallback_model()
    candidates = [primary, fallback, *_LEGACY_IMAGE_FALLBACK_MODELS]
    out: list[str] = []
    for m in candidates:
        clean = (m or "").strip()
        if clean and clean not in out:
            out.append(clean)
    return out


def _should_fallback_model(status_code: int, body_text: str) -> bool:
    if status_code == 404:
        return True
    if status_code in (400, 403):
        low = (body_text or "").lower()
        return any(
            token in low
            for token in (
                "model_not_found",
                "does not exist",
                "not verified",
                "invalid model",
                "must be verified",
                "unknown parameter",
                "unsupported",
            )
        )
    return False


def call_openai_image_studio(
    *,
    prompt: str,
    reference_images: list[tuple[str, bytes, str]],
    size: str,
    quality: str,
    output_format: str,
    background: str | None,
    input_fidelity: str | None,
    feature: str,
    tenant: Tenant,
    estimated_cost_usd: float,
) -> tuple[bytes, str]:
    """Call OpenAI ``/v1/images/edits`` (with refs) or ``/v1/images/generations``.

    Tries ``OPENAI_IMAGE_MODEL`` (default ``gpt-image-2.6-sunburst``) first,
    automatically stripping optional parameters like ``input_fidelity`` or
    falling back through ``OPENAI_IMAGE_FALLBACK_MODEL``
    (``gpt-image-2.6-flare``) and legacy ``gpt-image-1.5`` / ``gpt-image-1``
    if rejected by the OpenAI account.
    """
    api_key = _openai_api_key()
    if not api_key:
        raise StudioGenerationError(
            "not_configured",
            "Brand Visual Studio requires OPENAI_API_KEY to be configured on the server.",
            status=503,
        )
    if is_daily_spend_cap_exceeded():
        raise StudioGenerationError(
            "daily_cap_exceeded",
            "Spark's daily AI spend cap has been reached. Try again after the daily reset.",
            status=429,
        )

    base_url = _openai_api_base_url()
    headers = {"Authorization": f"Bearer {api_key}"}
    models = _candidate_models()
    last_status = 502
    last_body = ""
    t0 = time.monotonic()

    try:
        with httpx.Client(timeout=90.0) as client:
            for idx, model in enumerate(models):
                if reference_images:
                    url = f"{base_url}/images/edits"
                    form_data: dict[str, str] = {
                        "model": model,
                        "prompt": prompt,
                        "size": size,
                        "quality": quality,
                        "output_format": output_format,
                    }
                    if background:
                        form_data["background"] = background
                    if input_fidelity:
                        form_data["input_fidelity"] = input_fidelity

                    files = [
                        ("image[]", (fname, fbytes, fmime))
                        for fname, fbytes, fmime in reference_images
                    ]
                    resp = client.post(
                        url, headers=headers, data=form_data, files=files
                    )
                    # Retry cleanly once without `input_fidelity` if rejected on a model build
                    if (
                        resp.status_code == 400
                        and "input_fidelity" in form_data
                        and "input_fidelity" in (resp.text or "").lower()
                    ):
                        form_data.pop("input_fidelity", None)
                        resp = client.post(
                            url, headers=headers, data=form_data, files=files
                        )
                else:
                    url = f"{base_url}/images/generations"
                    json_body: dict[str, Any] = {
                        "model": model,
                        "prompt": prompt,
                        "size": size,
                        "quality": quality,
                        "output_format": output_format,
                        "n": 1,
                    }
                    if background:
                        json_body["background"] = background
                    resp = client.post(url, headers=headers, json=json_body)

                if resp.status_code < 400:
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    try:
                        data = resp.json()
                    except ValueError as exc:
                        record_ai_event(kind=feature, model=model, error=True)
                        raise StudioGenerationError(
                            "invalid_upstream_json",
                            "Received an unexpected response from OpenAI image service.",
                            status=502,
                        ) from exc

                    img_bytes = _extract_openai_image_bytes(data)
                    usage = (
                        data.get("usage")
                        if isinstance(data.get("usage"), dict)
                        else {}
                    )
                    in_tok = int(usage.get("input_tokens") or 0)
                    out_tok = int(usage.get("output_tokens") or 0)
                    if idx > 0:
                        record_ai_event(kind=feature, model=model, fallback=True)
                    record_ai_usage(
                        kind=feature,
                        model=model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        latency_ms=latency_ms,
                        tenant_id=tenant.id,
                        tenant_name=tenant.name,
                        cost_override_usd=(
                            None if (in_tok or out_tok) else estimated_cost_usd
                        ),
                    )
                    return img_bytes, model

                last_status = resp.status_code
                last_body = (resp.text or "")[:300]
                if idx + 1 < len(models) and _should_fallback_model(
                    resp.status_code, last_body
                ):
                    logger.info(
                        "brand_kit_studio falling back from %s to %s (HTTP %s)",
                        model,
                        models[idx + 1],
                        resp.status_code,
                    )
                    continue
                break
    except httpx.TimeoutException as exc:
        record_ai_event(kind=feature, model=models[0], error=True)
        raise StudioGenerationError(
            "upstream_timeout",
            "Studio image generation timed out. Please try again.",
            status=504,
        ) from exc
    except httpx.HTTPError as exc:
        record_ai_event(kind=feature, model=models[0], error=True)
        raise StudioGenerationError(
            "upstream_network_error",
            "Could not reach OpenAI image service. Please try again shortly.",
            status=502,
        ) from exc

    record_ai_event(kind=feature, model=models[-1], error=True)
    logger.warning(
        "brand_kit_studio OpenAI HTTP %s model=%s body=%s",
        last_status,
        models[-1],
        last_body,
    )
    raise StudioGenerationError(
        "upstream_error",
        f"Studio image generation failed (HTTP {last_status}). Please try again.",
        status=502 if last_status >= 500 else 422,
    )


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
        clean_blob = saved_file_key(existing_blob, CATALOG_PICTURE_FOLDERS)
        raw_source = download_blob_bytes(clean_blob) if clean_blob else None
        if not raw_source:
            raise StudioGenerationError(
                "source_image_unavailable",
                "Could not read the existing SKU image. Please upload a fresh photo.",
                status=400,
            )

    ref_bytes, ref_mime, ref_ext = _prepare_reference_image(raw_source, max_side=1024)
    extra = " ".join((style_notes or "").split())[:220]
    prompt_parts = [
        f"Commercial CPG beverage studio packshot of the exact product '{product.name}' by '{tenant.name}' shown in the reference photo.",
        "Preserve the EXACT label typography, brand logo, colors, bottle/can silhouette, and packaging details verbatim — do not invent or misspell label text.",
        "Remove the messy real-world background, hands, glare, clutter, and shadows completely. Straighten the bottle/can upright, dead-center, shot straight-on at eye level with crisp studio softbox lighting, subtle realistic specular highlights, and a completely transparent background.",
        "Output ONLY the standalone isolated product with generous transparent margin around all sides, no props, no text banners, no watermarks.",
    ]
    if extra:
        prompt_parts.append(f"Additional art direction: {extra}.")

    generated_raw, model_used = call_openai_image_studio(
        prompt=" ".join(prompt_parts),
        reference_images=[(f"sku_source.{ref_ext}", ref_bytes, ref_mime)],
        size="1024x1024",
        quality="high",
        output_format="png",
        background="transparent",
        input_fidelity="high",
        feature="brand_kit_sku_packshot",
        tenant=tenant,
        estimated_cost_usd=ESTIMATED_PACKSHOT_COST_USD,
    )

    previous_blob = (getattr(product.image, "name", None) or "").strip() if product.image else ""
    previous_key = saved_file_key(previous_blob, CATALOG_PICTURE_FOLDERS)
    previous_image_url = public_url(previous_key, durable=True) if previous_key else None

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

    if previous_blob and previous_blob != blob_name:
        _record_previous_sku_blob(
            tenant, product_id=product.id, previous_blob=previous_blob
        )

    return {
        "ok": True,
        "productId": str(product.id),
        "productName": product.name,
        "blobName": blob_name,
        "imageUrl": public_url(blob_name, durable=True),
        "previousBlobName": previous_blob or None,
        "previousImageUrl": previous_image_url,
        "model": model_used,
        "estimatedCostUsd": ESTIMATED_PACKSHOT_COST_USD,
    }


def revert_sku_studio_packshot(
    *,
    tenant: Tenant,
    product: Product,
    previous_blob_name: str | None = None,
    actor: Any = None,
) -> dict[str, Any]:
    """Restore a SKU's previous ``Product.image`` recorded before its last studio run."""
    stored_blob, _stored_url = extract_previous_sku_blob(tenant, product_id=product.id)
    requested = (previous_blob_name or "").strip()

    if not stored_blob:
        raise StudioGenerationError(
            "no_previous_image",
            "No previous SKU photo is saved to restore for this product.",
            status=404,
        )
    if requested and requested != stored_blob:
        raise StudioGenerationError(
            "invalid_previous_image",
            "Requested revert snapshot does not match this product's saved previous photo.",
            status=400,
        )

    current_blob = (getattr(product.image, "name", None) or "").strip() if product.image else ""
    product.image.name = stored_blob
    update_fields = ["image"]
    if actor is not None and getattr(actor, "pk", None):
        product.updated_by = actor
        update_fields.append("updated_by")
    product.save(update_fields=update_fields)

    # Swap stored revert pointer to the replaced studio cutout so staff can toggle back if desired.
    if current_blob and current_blob != stored_blob:
        _record_previous_sku_blob(
            tenant, product_id=product.id, previous_blob=current_blob
        )

    return {
        "ok": True,
        "productId": str(product.id),
        "productName": product.name,
        "blobName": stored_blob,
        "imageUrl": saved_file_url(
            stored_blob, CATALOG_PICTURE_FOLDERS, durable=True
        ),
        "replacedBlobName": current_blob or None,
    }


def _load_sku_reference_images(
    products: list[Any], *, max_refs: int = 4
) -> list[tuple[str, bytes, str]]:
    """Pre-read SKU blob names on the caller thread, then fetch & resize in parallel."""
    from concurrent.futures import ThreadPoolExecutor

    candidates: list[tuple[int, str]] = []
    for idx, p in enumerate(products):
        if len(candidates) >= max_refs:
            break
        blob = getattr(p.image, "name", None) if p.image else None
        if not blob:
            continue
        clean_blob = saved_file_key(blob, CATALOG_PICTURE_FOLDERS)
        if not clean_blob:
            continue
        candidates.append((idx + 1, clean_blob))

    if not candidates:
        return []

    def _fetch_one(item: tuple[int, str]) -> tuple[str, bytes, str] | None:
        slot, clean_blob = item
        try:
            raw = download_blob_bytes(clean_blob)
            if not raw:
                return None
            prep_bytes, prep_mime, prep_ext = _prepare_reference_image(
                raw, max_side=768
            )
            return (f"sku_{slot}.{prep_ext}", prep_bytes, prep_mime)
        except Exception:  # noqa: BLE001 — fail open if a single SKU image fails
            return None

    if len(candidates) == 1:
        one = _fetch_one(candidates[0])
        return [one] if one is not None else []

    out: list[tuple[str, bytes, str]] = []
    with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
        for res in pool.map(_fetch_one, candidates):
            if res is not None:
                out.append(res)
    return out


def generate_pitch_cover_banner(
    *,
    tenant: Tenant,
    cover_style: str = "",
    cover_notes: str = "",
) -> dict[str, Any]:
    """Generate a branded 16:9 editorial Buyer Proof Pack / Pitch Cover visual."""
    _check_tenant_studio_rate_limit(tenant.id)

    products = list(
        Product.objects.filter(tenant_id=tenant.id, is_archived=False)
        .select_related("product_type")
        .order_by("product_type__name", "name", "id")[:12]
    )
    sku_names = [p.name.strip() for p in products if (p.name or "").strip()]
    ref_images = _load_sku_reference_images(products, max_refs=4)

    style_hint = " ".join((cover_style or "").split())[:140]
    custom_notes = " ".join((cover_notes or "").split())[:300]

    prompt_lines = [
        f"Editorial commercial 16:9 widescreen hero photography banner for retail buyer pitch decks representing CPG brand '{tenant.name}'.",
        "Composition: hero lineup of the brand's real bottles/cans positioned cleanly in crisp commercial lighting on a refined minimalist surface with tasteful architectural depth and subtle natural condensation, leaving balanced visual breathing room across the widescreen frame.",
    ]
    if sku_names:
        prompt_lines.append(f"Featured hero lineup SKUs: {', '.join(sku_names[:6])}.")
    if ref_images:
        prompt_lines.append(
            "Use the attached SKU product reference photos verbatim so every label, logo, color, and container silhouette matches the exact real brand packaging without hallucinated text."
        )
    if style_hint:
        prompt_lines.append(f"Visual direction & backdrop: {style_hint}.")
    if custom_notes:
        prompt_lines.append(f"Additional creative notes: {custom_notes}.")
    prompt_lines.append(
        "Absolutely NO overlaid headlines, NO typography banners, NO badges, NO watermarks, NO cartoon look — pure magazine-grade CPG product photography."
    )

    generated_raw, model_used = call_openai_image_studio(
        prompt=" ".join(prompt_lines),
        reference_images=ref_images,
        size="1536x1024",
        quality="high",
        output_format="jpeg",
        background="opaque",
        input_fidelity="high" if ref_images else None,
        feature="brand_kit_pitch_cover",
        tenant=tenant,
        estimated_cost_usd=ESTIMATED_PITCH_COVER_COST_USD,
    )

    clean_jpg = _normalize_pitch_cover_jpeg(generated_raw)
    ts = int(time.time())
    blob_name = f"brand-kit/pitch-cover/{tenant.id}/pitch_cover_{ts}.jpg"
    upload_bytes(
        blob_name,
        clean_jpg,
        content_type="image/jpeg",
        cache_control=IMAGE_CACHE_CONTROL,
    )

    image_url = public_url(blob_name, durable=True) or ""
    note_text = (
        custom_notes[:160]
        if custom_notes
        else (style_hint[:160] or f"Editorial 16:9 Buyer Proof Pack cover featuring {tenant.name} lineup.")
    )
    upsert_pitch_cover_asset(
        tenant,
        image_url=image_url,
        blob_name=blob_name,
        note=note_text,
        style=style_hint,
    )

    return {
        "ok": True,
        "blobName": blob_name,
        "imageUrl": image_url,
        "note": note_text,
        "style": style_hint,
        "model": model_used,
        "skuCountReferenced": len(ref_images),
        "estimatedCostUsd": ESTIMATED_PITCH_COVER_COST_USD,
    }


def generate_retail_shelf_concept(
    *,
    tenant: Tenant,
    retail_format: str = "",
    target_retailer: str = "",
    concept_notes: str = "",
) -> dict[str, Any]:
    """Generate a 16:9 Retailer Endcap / Cold-Box shelf placement concept mockup."""
    _check_tenant_studio_rate_limit(tenant.id)

    products = list(
        Product.objects.filter(tenant_id=tenant.id, is_archived=False)
        .select_related("product_type")
        .order_by("product_type__name", "name", "id")[:12]
    )
    sku_names = [p.name.strip() for p in products if (p.name or "").strip()]
    ref_images = _load_sku_reference_images(products, max_refs=4)

    from tenants.brand_kit import _format_msrp, effective_target_msrp

    msrp = _format_msrp(effective_target_msrp(tenant))
    clean_format = " ".join((retail_format or "").split())[:140]
    clean_retailer = " ".join((target_retailer or "").split())[:80]
    custom_notes = " ".join((concept_notes or "").split())[:300]

    prompt_lines = [
        f"Photorealistic 16:9 widescreen retail merchandising concept photograph showing how CPG brand '{tenant.name}' looks stocked in-store for a buyer line-review presentation.",
        "Shot straight-on at eye level with clean commercial grocery lighting, realistic reflections, crisp front-facing rows (brand block of 3–4 facings per SKU), and natural depth down the aisle.",
    ]
    if clean_format:
        prompt_lines.append(f"Retail fixture & placement format: {clean_format}.")
    else:
        prompt_lines.append(
            "Retail fixture & placement format: natural grocer chilled grab-and-go cold box at eye level with crisp LED cooler lighting."
        )
    if clean_retailer:
        prompt_lines.append(
            f"Match the architectural fixture vibe, shelving materials, and ambient lighting typical of stores like {clean_retailer}, WITHOUT printing any third-party retailer name or trademarked store logo."
        )
    if sku_names:
        prompt_lines.append(
            f"Featured SKUs in the brand block: {', '.join(sku_names[:6])}."
        )
    if ref_images:
        prompt_lines.append(
            "Use the attached SKU product reference photos verbatim so every bottle/can label, logo, colorway, and silhouette matches the exact real brand packaging with zero misspelled text."
        )
    if msrp:
        prompt_lines.append(
            f"Include a subtle, realistic white shelf-rail price tag displaying ${msrp} directly under the brand block."
        )
    if custom_notes:
        prompt_lines.append(f"Additional merchandising direction: {custom_notes}.")
    prompt_lines.append(
        "No people blocking the display, no overlaid graphic banners, no watermarks, no third-party retailer logos — pure documentary retail merchandising photography."
    )

    generated_raw, model_used = call_openai_image_studio(
        prompt=" ".join(prompt_lines),
        reference_images=ref_images,
        size="1536x1024",
        quality="high",
        output_format="jpeg",
        background="opaque",
        input_fidelity="high" if ref_images else None,
        feature="brand_kit_shelf_concept",
        tenant=tenant,
        estimated_cost_usd=ESTIMATED_SHELF_CONCEPT_COST_USD,
    )

    clean_jpg = _normalize_pitch_cover_jpeg(generated_raw)
    ts = int(time.time())
    blob_name = f"brand-kit/shelf-concept/{tenant.id}/shelf_concept_{ts}.jpg"
    upload_bytes(
        blob_name,
        clean_jpg,
        content_type="image/jpeg",
        cache_control=IMAGE_CACHE_CONTROL,
    )

    image_url = public_url(blob_name, durable=True) or ""
    note_parts = [p for p in (clean_retailer, custom_notes or clean_format) if p]
    note_text = (
        " · ".join(note_parts)[:160]
        if note_parts
        else f"16:9 retail shelf placement concept for {tenant.name}."
    )
    upsert_shelf_concept_asset(
        tenant,
        image_url=image_url,
        blob_name=blob_name,
        note=note_text,
        retail_format=clean_format,
    )

    return {
        "ok": True,
        "blobName": blob_name,
        "imageUrl": image_url,
        "note": note_text,
        "retailFormat": clean_format,
        "model": model_used,
        "skuCountReferenced": len(ref_images),
        "estimatedCostUsd": ESTIMATED_SHELF_CONCEPT_COST_USD,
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

    # Attach up to 4 existing SKU images via /v1/images/edits so OpenAI renders
    # the brand's REAL bottles/cans directly on the tasting table.
    ref_images = _load_sku_reference_images(products, max_refs=4)

    from tenants.brand_kit import _format_msrp, effective_target_msrp

    msrp = _format_msrp(effective_target_msrp(tenant))
    talking_points = " ".join((getattr(tenant, "ba_product_notes", "") or "").split())[
        :360
    ]
    custom_notes = " ".join((setup_notes or "").split())[:300]
    style_hint = " ".join((table_style or "").split())[:120]

    prompt_lines = [
        f"Photorealistic retail field-marketing training reference photograph showing the IDEAL in-store tasting table setup for CPG brand '{tenant.name}' inside a bright, upscale specialty grocery store aisle.",
        "Shot at a clear 3/4 eye-level merchandising angle (landscape framing) so a brand ambassador can replicate the exact setup in 2 minutes.",
        "Table layout requirements: crisp pressed matte charcoal or linen tablecloth, neatly lined-up chilled product cans/bottles facing forward in clean rows, a stainless-steel ice bucket keeping backup units ice-cold, a tidy stack of clear 2oz tasting cups on a clean tray, a small framed tabletop brand display card, and zero clutter or personal bags.",
    ]
    if sku_names:
        prompt_lines.append(
            f"Featured SKUs on the table: {', '.join(sku_names[:6])}."
        )
    if ref_images:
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

    generated_raw, model_used = call_openai_image_studio(
        prompt=" ".join(prompt_lines),
        reference_images=ref_images,
        size="1536x1024",
        quality="medium",
        output_format="jpeg",
        background="opaque",
        input_fidelity="high" if ref_images else None,
        feature="brand_kit_ideal_setup",
        tenant=tenant,
        estimated_cost_usd=ESTIMATED_SETUP_COST_USD,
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
        "skuCountReferenced": len(ref_images),
        "estimatedCostUsd": ESTIMATED_SETUP_COST_USD,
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
    """GET `/api/brand-kit/studio/status?tenantId=<id>` — Visual Studio readiness."""
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
    try:
        tenant = _resolve_tenant_for_user(user, request.GET.get("tenantId"))
    except StudioGenerationError as exc:
        return _error_response(exc)

    available, reason = _check_studio_availability()
    ideal_url, ideal_note = extract_ideal_setup_from_tenant(tenant)
    pitch_cover_url, pitch_cover_note = extract_pitch_cover_from_tenant(tenant)
    shelf_concept_url, shelf_concept_note, shelf_concept_format = (
        extract_shelf_concept_from_tenant(tenant)
    )
    resp = JsonResponse(
        {
            "ok": True,
            "available": available,
            "configured": bool(_openai_api_key()),
            "dailyCapExceeded": is_daily_spend_cap_exceeded(),
            "model": _openai_image_model(),
            "idealSetupImageUrl": ideal_url,
            "idealSetupNote": ideal_note,
            "pitchCoverImageUrl": pitch_cover_url,
            "pitchCoverNote": pitch_cover_note,
            "shelfConceptImageUrl": shelf_concept_url,
            "shelfConceptNote": shelf_concept_note,
            "shelfConceptFormat": shelf_concept_format,
            "reason": reason,
        }
    )
    resp["Cache-Control"] = "private, no-store"
    return resp


def _handle_sku_packshot(request: HttpRequest) -> JsonResponse:
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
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
            if (
                mime
                and mime not in ALLOWED_IMAGE_MIMES
                and mime != "application/octet-stream"
            ):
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
        tenant = _resolve_tenant_to_change(user, tenant_id_raw)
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
async def brand_kit_studio_sku_packshot_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/sku-packshot` — 1-click SKU studio packshot."""
    from utils.db import run_offthread

    return await run_offthread(_handle_sku_packshot, request)


def _handle_revert_sku_packshot(request: HttpRequest) -> JsonResponse:
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    try:
        tenant = _resolve_tenant_to_change(user, body.get("tenantId"))
        product = _resolve_product_for_tenant(tenant, body.get("productId"))
        result = revert_sku_studio_packshot(
            tenant=tenant,
            product=product,
            previous_blob_name=body.get("previousBlobName"),
            actor=user,
        )
    except StudioGenerationError as exc:
        return _error_response(exc)

    resp = JsonResponse(result)
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
async def brand_kit_studio_revert_sku_packshot_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/sku-packshot/revert` — restore previous SKU image."""
    from utils.db import run_offthread

    return await run_offthread(_handle_revert_sku_packshot, request)


def _handle_pitch_cover(request: HttpRequest) -> JsonResponse:
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    try:
        tenant = _resolve_tenant_to_change(user, body.get("tenantId"))
        result = generate_pitch_cover_banner(
            tenant=tenant,
            cover_style=str(body.get("coverStyle") or ""),
            cover_notes=str(body.get("coverNotes") or ""),
        )
    except StudioGenerationError as exc:
        return _error_response(exc)

    resp = JsonResponse(result)
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
async def brand_kit_studio_pitch_cover_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/pitch-cover` — 16:9 Buyer Proof Pack / Pitch Cover."""
    from utils.db import run_offthread

    return await run_offthread(_handle_pitch_cover, request)


def _handle_ideal_setup(request: HttpRequest) -> JsonResponse:
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    try:
        tenant = _resolve_tenant_to_change(user, body.get("tenantId"))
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


@csrf_exempt
@require_POST
async def brand_kit_studio_ideal_setup_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/ideal-setup` — Ideal Tasting Table Setup card."""
    from utils.db import run_offthread

    return await run_offthread(_handle_ideal_setup, request)


def _handle_shelf_concept(request: HttpRequest) -> JsonResponse:
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}

    try:
        tenant = _resolve_tenant_to_change(user, body.get("tenantId"))
        result = generate_retail_shelf_concept(
            tenant=tenant,
            retail_format=str(body.get("retailFormat") or ""),
            target_retailer=str(body.get("targetRetailer") or ""),
            concept_notes=str(body.get("conceptNotes") or ""),
        )
    except StudioGenerationError as exc:
        return _error_response(exc)

    resp = JsonResponse(result)
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
async def brand_kit_studio_shelf_concept_view(request: HttpRequest) -> JsonResponse:
    """POST `/api/brand-kit/studio/shelf-concept` — 16:9 Retailer Shelf / Endcap Concept."""
    from utils.db import run_offthread

    return await run_offthread(_handle_shelf_concept, request)
