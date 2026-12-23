"""On-demand image thumbnails for recap photos.

List surfaces in the admin web app were loading FULL-RESOLUTION photos
straight from GCS (multi-MB each on photo-heavy weeks). This endpoint
materializes a resized copy on first request and serves it from GCS
afterwards, so:

  * no upload-path changes (uploads go browser → GCS via signed URLs and
    never touch Django), and
  * no backfill — thumbs appear lazily for any existing photo the first
    time a list renders it.

`GET /api/public/img/thumb?path=<blob-or-public-url>&w=<width>`

  1. Resolve the blob name (accepts a raw blob path or the public
     storage.googleapis.com URL the API already hands out).
  2. If `thumbs/w{w}/{blob}.jpg` exists → 302 to its public URL.
  3. Non-image blobs (recap PDFs, guessed non-image content-type, `%PDF`
     magic) → 404. Recap PDFs are documents, not gallery photos; Pillow
     cannot identify them and used to fire a backend-error alert.
  4. Else download the original, Pillow-resize to `w` wide, store the
     JPEG thumb back in GCS, then 302.
  5. Anything unexpected (missing blob, oversized original, Pillow
     failure on a real photo) → 302 to the ORIGINAL public URL, so the
     UI degrades to exactly today's behavior rather than a broken image.

No login is asked for: the link itself is the pass. With
``PRIVATE_MEDIA_ENABLED`` on, as in production, the ``path`` must be an app media URL carrying a valid token (or a public
catalog key) and the redirect goes to a short-lived signed URL; a bare
private key is refused (403). The same resolution backs
``/api/public/media/o/<token>?w=`` (utils/media_views.py). Width is
whitelisted and the path is pinned to this bucket, so the endpoint can't be
used as a generic proxy.
"""

from __future__ import annotations

import hashlib
import io
import itertools
import logging
import mimetypes

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.views.decorators.http import require_GET
from PIL import UnidentifiedImageError

from utils import private_media, security_log
from utils.gcs import (
    IMMUTABLE_CACHE_CONTROL,
    blob_exists,
    download_blob_bytes,
    extract_blob_name_from_url,
    public_url,
    upload_bytes,
)
from utils.private_media import serve_url
from recaps.heic_conversion import (
    convert_heic_bytes_to_jpg,
    find_heic_source_for_jpg,
    is_heic_blob,
    jpg_blob_name_for,
)

logger = logging.getLogger(__name__)

# Sentinel reference so production uses deterministic cross-worker cache keys
# while unit tests that monkeypatch ``blob_exists`` stay isolated per fixture.
_DEFAULT_BLOB_EXISTS = blob_exists
_MOCK_EXISTS_SEQ = itertools.count(1)

# Whitelisted widths — one for list/grid cells, one for larger previews.
ALLOWED_WIDTHS = (400, 800)
# Don't try to resize originals beyond this size (pathological uploads).
_MAX_ORIGINAL_BYTES = 40 * 1024 * 1024
_WEBP_QUALITY = 80
_JPEG_QUALITY = 78
# Positive existence cache TTL for immutable ``thumbs/w<W>/<key>`` objects (6h).
_THUMB_EXISTS_CACHE_TTL_SECONDS = 6 * 60 * 60
# Browsers may cache the redirect itself; the thumb object is immutable.
_REDIRECT_CACHE = "public, max-age=86400"
_PUBLIC_IMMUTABLE_CACHE = IMMUTABLE_CACHE_CONTROL
_PDF_MAGIC = b"%PDF"
# Not enough signal to skip Pillow — some uploads have no useful type.
_UNKNOWN_CONTENT_TYPES = frozenset({"", "application/octet-stream"})


def _thumb_exists_cache_key(thumb_blob: str) -> str:
    digest = hashlib.sha256(thumb_blob.encode("utf-8")).hexdigest()[:32]
    if blob_exists is _DEFAULT_BLOB_EXISTS:
        bucket = getattr(settings, "GS_BUCKET_NAME", "") or "default"
        return f"thumb:exists:v1:{bucket}:{digest}"
    tok = getattr(blob_exists, "_thumb_cache_tok", None)
    if tok is None:
        tok = next(_MOCK_EXISTS_SEQ)
        try:
            setattr(blob_exists, "_thumb_cache_tok", tok)
        except Exception:  # noqa: BLE001
            tok = id(blob_exists)
    return f"thumb:exists:v1:m{tok}:{digest}"


def _mark_thumb_exists(thumb_blob: str) -> None:
    if not thumb_blob or not thumb_blob.startswith("thumbs/"):
        return
    try:
        cache.set(
            _thumb_exists_cache_key(thumb_blob),
            1,
            timeout=_THUMB_EXISTS_CACHE_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001
        pass


def _cached_thumb_exists(thumb_blob: str) -> bool:
    """Check immutable ``thumbs/`` existence with positive 6-hour cache."""
    if not thumb_blob.startswith("thumbs/"):
        return bool(blob_exists(thumb_blob))
    key = _thumb_exists_cache_key(thumb_blob)
    try:
        if cache.get(key):
            return True
    except Exception:  # noqa: BLE001
        pass
    exists = bool(blob_exists(thumb_blob))
    if exists:
        _mark_thumb_exists(thumb_blob)
    return exists


def _thumb_blob_name(blob: str, width: int, ext: str = "webp") -> str:
    # Keeping the original path inside the key makes the mapping auditable.
    return f"thumbs/w{width}/{blob}.{ext}"


def _jpg_thumb_blob_name(blob: str, width: int) -> str:
    return _thumb_blob_name(blob, width, ext="jpg")


def request_prefers_webp(request: HttpRequest) -> bool:
    """Return True unless the caller asks for JPEG or sends a non-WebP Accept."""
    fmt = (request.GET.get("format") or "").strip().lower()
    if fmt in ("jpg", "jpeg"):
        return False
    if fmt == "webp":
        return True
    accept = (request.headers.get("accept") or "").strip().lower()
    if (
        accept
        and "image/webp" not in accept
        and "*/*" not in accept
        and "image/*" not in accept
    ):
        return False
    return True


def _redirect(url: str, *, cache_control: str = _REDIRECT_CACHE, vary_accept: bool = False) -> HttpResponse:
    resp = HttpResponseRedirect(url)
    resp["Cache-Control"] = cache_control
    if vary_accept:
        resp["Vary"] = "Accept"
    return resp


def _not_an_image() -> HttpResponse:
    """Quiet skip for documents. Do not logger.exception — that alerts."""
    resp = HttpResponse(status=404)
    resp["Cache-Control"] = _REDIRECT_CACHE
    return resp


def _guessed_content_type(blob: str) -> str:
    guessed, _ = mimetypes.guess_type(blob)
    return (guessed or "").lower()


def _is_non_image_blob(blob: str, data: bytes | None = None) -> bool:
    """True for PDFs and other documents that must never reach Pillow."""
    name = blob.split("?", 1)[0].lower()
    if name.startswith("recaps/pdfs/") or name.endswith(".pdf"):
        return True
    content_type = _guessed_content_type(name)
    if (
        content_type
        and content_type not in _UNKNOWN_CONTENT_TYPES
        and not content_type.startswith("image/")
    ):
        return True
    if data is not None and data.startswith(_PDF_MAGIC):
        return True
    return False


class _NotImage:
    pass


NOT_IMAGE = _NotImage()


def _encode_webp(img) -> bytes:
    if img.mode not in ("RGB", "RGBA", "L", "LA"):
        has_alpha = "A" in img.mode or "transparency" in img.info
        img = img.convert("RGBA" if has_alpha else "RGB")
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=_WEBP_QUALITY, method=4)
    return out.getvalue()


def _encode_jpeg(img) -> bytes:
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
    return out.getvalue()


def _upload_thumb_bytes(thumb_blob: str, data: bytes, content_type: str) -> None:
    if private_media.enabled() and not private_media.is_public_blob(thumb_blob):
        upload_bytes(
            thumb_blob,
            data,
            content_type=content_type,
            cache_control="private, no-store",
        )
    else:
        upload_bytes(thumb_blob, data, content_type=content_type)
    _mark_thumb_exists(thumb_blob)


def _heal_missing_jpg_from_heic(
    blob: str, *, skip_exists_check: bool = False
) -> bool:
    """Self-heal a missing `.jpg` sibling on demand when a `.heic`/`.heif` original exists.

    `display_blob_name` rewrites `.heic`/`.HEIC`/`.heif`/`.HEIF` → `.jpg` without
    HEADing GCS. If a historic upload or dropped task never materialized the
    `.jpg` sibling, requesting `/api/public/img/thumb?path=.../photo.jpg` used to
    302 straight to a 404 `.jpg`. When we detect a missing `.jpg` whose HEIC
    source exists in GCS, convert it once, upload the `.jpg` + `w400`/`w800`
    thumbs, and return True so the very first viewer gets a valid photo.
    """
    if not blob or not blob.lower().endswith((".jpg", ".jpeg")):
        return False
    try:
        if not skip_exists_check and blob_exists(blob):
            return False
        heic_src = find_heic_source_for_jpg(blob, exists_fn=blob_exists)
        if not heic_src:
            return False
        heic_bytes = download_blob_bytes(heic_src)
        if not heic_bytes or len(heic_bytes) > _MAX_ORIGINAL_BYTES:
            return False
        jpg_bytes = convert_heic_bytes_to_jpg(heic_bytes)
        if not jpg_bytes:
            return False
        jpg_blob = jpg_blob_name_for(heic_src)
        upload_bytes(jpg_blob, jpg_bytes, content_type="image/jpeg")
        materialize_thumbs_from_bytes(jpg_blob, jpg_bytes)
        return True
    except Exception:  # noqa: BLE001 — degrade gracefully if GCS/HEIC unavailable
        logger.warning(
            "On-demand HEIC→JPG sibling heal failed for blob=%r",
            blob,
            exc_info=True,
        )
        return False


def _resolve_thumb_blob(blob: str, width: int, *, prefer_webp: bool = True):
    """Internal thumbnail resolver supporting WebP primary + JPEG fallback."""
    webp_thumb = _thumb_blob_name(blob, width, ext="webp")
    jpg_thumb = _jpg_thumb_blob_name(blob, width)
    thumb_blob = webp_thumb if prefer_webp else jpg_thumb

    if _is_non_image_blob(blob):
        return NOT_IMAGE

    # HEIC/HEIF: never hand the original to Pillow (and never 302 to a
    # multi-MB HEIC as the first choice). Prefer the JPG sibling's thumb,
    # else the sibling. Conversion is scheduled at upload (and re-enqueued
    # in production if a historic HEIC still lacks its sibling).
    if is_heic_blob(blob):
        sibling = jpg_blob_name_for(blob)
        sibling_webp = _thumb_blob_name(sibling, width, ext="webp")
        sibling_jpg = _jpg_thumb_blob_name(sibling, width)
        try:
            if prefer_webp and _cached_thumb_exists(sibling_webp):
                return sibling_webp
            if _cached_thumb_exists(sibling_jpg):
                return sibling_jpg
            if blob_exists(sibling):
                return sibling
            from utils import cloud_tasks

            if cloud_tasks._is_enabled():
                enq_key = f"heic:enq:{blob}"
                if cache.add(enq_key, 1, timeout=120):
                    cloud_tasks.enqueue(
                        "/api/tasks/heic-convert",
                        {"kind": "blob", "heic_blob_name": blob},
                    )
        except Exception:  # noqa: BLE001 — degrade without Pillow on HEIC
            logger.exception(
                "HEIC sibling thumb lookup failed for blob=%r", blob
            )
        return blob

    try:
        if _cached_thumb_exists(thumb_blob):
            return thumb_blob

        # In production (Cloud Tasks configured), never block a live Cloud Run
        # GET worker downloading up to 40 MB + running Pillow resize inline.
        # First check if this `.jpg` path is an unconverted HEIC sibling that
        # needs immediate on-demand healing (otherwise 302ing to `.jpg` 404s).
        from utils import cloud_tasks

        if cloud_tasks._is_enabled():
            if _heal_missing_jpg_from_heic(blob):
                if _cached_thumb_exists(thumb_blob):
                    return thumb_blob
                if prefer_webp and _cached_thumb_exists(jpg_thumb):
                    return jpg_thumb
                return blob
            try:
                enq_key = f"thumb:enq:{int(prefer_webp)}:{blob}"
                if cache.add(enq_key, 1, timeout=120):
                    cloud_tasks.enqueue(
                        "/api/tasks/generate-thumbs",
                        {
                            "blobs": [blob],
                            "widths": list(ALLOWED_WIDTHS),
                            "prefer_webp": prefer_webp,
                        },
                    )
            except Exception:  # noqa: BLE001 — best-effort enqueue
                logger.warning(
                    "Thumb Cloud Task enqueue failed for blob=%r",
                    blob,
                    exc_info=True,
                )
            if prefer_webp:
                try:
                    if _cached_thumb_exists(jpg_thumb):
                        return jpg_thumb
                except Exception:  # noqa: BLE001
                    pass
            return blob

        data = download_blob_bytes(blob)
        if data is None and _heal_missing_jpg_from_heic(blob, skip_exists_check=True):
            if _cached_thumb_exists(thumb_blob):
                return thumb_blob
            if prefer_webp and _cached_thumb_exists(jpg_thumb):
                return jpg_thumb
            data = download_blob_bytes(blob)
        if data is None or len(data) > _MAX_ORIGINAL_BYTES:
            if prefer_webp and _cached_thumb_exists(jpg_thumb):
                return jpg_thumb
            return blob
        if _is_non_image_blob(blob, data):
            return NOT_IMAGE

        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(data))
        img.load()
        # Bake in the photo's EXIF rotation before resizing. Phones store a
        # sideways shot as raw landscape pixels + an orientation tag; Pillow's
        # resize + save drops that tag, so without this the thumbnail shows the
        # un-rotated (sideways) pixels, while the full-res original still
        # carries the tag and the browser displays it correctly — the "sideways
        # in the grid, right when opened" bug. Mirrors the recap PDF path.
        img = ImageOps.exif_transpose(img) or img
        # Never upscale — a photo narrower than the target is fine as-is.
        if img.width <= width:
            return blob
        ratio = width / float(img.width)
        img = img.resize((width, max(1, int(img.height * ratio))))

        if prefer_webp:
            encoded = _encode_webp(img)
            _upload_thumb_bytes(thumb_blob, encoded, "image/webp")
        else:
            encoded = _encode_jpeg(img)
            _upload_thumb_bytes(thumb_blob, encoded, "image/jpeg")
        return thumb_blob
    except UnidentifiedImageError:
        # Bytes that looked like they might be a photo but aren't. Quiet 404
        # so a stray CSV/PDF-without-extension does not fire an alert.
        return NOT_IMAGE
    except Exception:  # noqa: BLE001 — degrade to legacy jpg thumb or original
        logger.exception("Thumb generation failed for blob=%r", blob)
        if prefer_webp:
            try:
                if _cached_thumb_exists(jpg_thumb):
                    return jpg_thumb
            except Exception:  # noqa: BLE001
                pass
        return blob


def resolve_thumb_blob(blob: str, width: int):
    """The blob to serve for a ``width`` thumbnail of ``blob``.

    Preserves the 2-positional-arg signature for callers and test monkeypatches.
    """
    return _resolve_thumb_blob(blob, width, prefer_webp=True)


def resolve_thumb_blob_for_format(blob: str, width: int, *, prefer_webp: bool = True):
    """Format-negotiated variant of :func:`resolve_thumb_blob`."""
    return _resolve_thumb_blob(blob, width, prefer_webp=prefer_webp)


def materialize_thumbs_from_bytes(
    blob: str,
    data: bytes,
    widths: tuple[int, ...] = ALLOWED_WIDTHS,
    *,
    prefer_webp: bool = True,
) -> list[str]:
    """Decode ``data`` once and upload resized WebP (or JPEG) thumbs for all ``widths``.

    Used both by background upload pre-warming and single-width thumb creation
    so both ``w400`` and ``w800`` exist in GCS before any gallery opens.
    Returns the list of generated thumb blob keys. Never raises.
    """
    if not blob or not data or len(data) > _MAX_ORIGINAL_BYTES:
        return []
    if _is_non_image_blob(blob, data):
        return []
    try:
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(data))
        img.load()
        img = ImageOps.exif_transpose(img) or img

        written: list[str] = []
        for width in widths:
            if img.width <= width:
                continue
            ratio = width / float(img.width)
            resized = img.resize((width, max(1, int(img.height * ratio))))
            if prefer_webp:
                thumb_blob = _thumb_blob_name(blob, width, ext="webp")
                encoded = _encode_webp(resized)
                _upload_thumb_bytes(thumb_blob, encoded, "image/webp")
            else:
                thumb_blob = _jpg_thumb_blob_name(blob, width)
                encoded = _encode_jpeg(resized)
                _upload_thumb_bytes(thumb_blob, encoded, "image/jpeg")
            written.append(thumb_blob)
        return written
    except Exception:  # noqa: BLE001
        logger.warning("Pre-generating thumbs failed for blob=%r", blob, exc_info=True)
        return []


def ensure_photo_thumbs(
    blob: str,
    widths: tuple[int, ...] = ALLOWED_WIDTHS,
    *,
    prefer_webp: bool = True,
) -> list[str]:
    """Ensure ``thumbs/w{w}/{blob}.{webp|jpg}`` exist in GCS for a renderable image blob."""
    clean = (blob or "").split("?", 1)[0].lstrip("/")
    if not clean or clean.startswith("thumbs/") or is_heic_blob(clean) or _is_non_image_blob(clean):
        return []
    try:
        missing = [
            w
            for w in widths
            if not _cached_thumb_exists(
                _thumb_blob_name(clean, w, ext="webp")
                if prefer_webp
                else _jpg_thumb_blob_name(clean, w)
            )
        ]
        if not missing:
            return []
        data = download_blob_bytes(clean)
        if not data:
            if _heal_missing_jpg_from_heic(clean, skip_exists_check=True):
                data = download_blob_bytes(clean)
            if not data:
                return []
        return materialize_thumbs_from_bytes(
            clean, data, tuple(missing), prefer_webp=prefer_webp
        )
    except Exception:  # noqa: BLE001
        logger.warning("ensure_photo_thumbs failed for blob=%.200r", clean, exc_info=True)
        return []


def _dispatch_photo_thumbs(candidates: list[str]) -> None:
    """Enqueue thumbnail pre-warming via Cloud Tasks, falling back to a daemon thread."""
    import threading

    from utils import cloud_tasks

    unique_blobs = list(dict.fromkeys(candidates))
    if not unique_blobs:
        return
    if cloud_tasks.enqueue(
        "/api/tasks/generate-thumbs",
        {"blobs": unique_blobs, "widths": list(ALLOWED_WIDTHS), "prefer_webp": True},
    ):
        return

    def _worker() -> None:
        for item in unique_blobs:
            ensure_photo_thumbs(item)

    threading.Thread(target=_worker, daemon=True).start()


def schedule_photo_thumbs(blobs: list[str] | tuple[str, ...]) -> None:
    """Pre-warm w400 + w800 GCS thumbnails after DB commit in production.

    Enqueues a single batched Cloud Task (`/api/tasks/generate-thumbs`) on
    commit when Cloud Tasks is configured (so Cloud Run request workers don't
    run throttled daemon threads), falling back to a daemon thread in dev.
    Skips when no GCS bucket is configured or under pytest so unit tests never
    spawn background threads.
    """
    import sys
    from django.conf import settings
    from django.db import transaction

    if not getattr(settings, "GS_BUCKET_NAME", "") or "pytest" in sys.modules:
        return
    candidates = [
        (b or "").split("?", 1)[0].lstrip("/")
        for b in blobs
        if b and not is_heic_blob(b) and not _is_non_image_blob(b)
    ]
    if not candidates:
        return

    transaction.on_commit(lambda: _dispatch_photo_thumbs(candidates))


def parse_width(raw) -> int:
    try:
        width = int(raw or 400)
    except (TypeError, ValueError):
        width = 400
    return width if width in ALLOWED_WIDTHS else 400


def redirect_to_blob(blob: str, *, vary_accept: bool = False) -> HttpResponse:
    """302 to ``blob`` — public URL when that still works, else signed."""
    cache_val = (
        _PUBLIC_IMMUTABLE_CACHE if blob.startswith("thumbs/") else _REDIRECT_CACHE
    )
    if not private_media.enabled():
        url = public_url(blob)
        return (
            _redirect(url, cache_control=cache_val, vary_accept=vary_accept)
            if url
            else HttpResponse(status=404)
        )
    try:
        url, max_age = serve_url(blob)
    except Exception:  # noqa: BLE001 — signing outage: fail closed, quietly
        logger.exception("media redirect signing failed blob=%r", blob)
        return HttpResponse(status=503)
    if not url:
        return HttpResponse(status=404)
    if max_age is None:
        return _redirect(url, cache_control=cache_val, vary_accept=vary_accept)
    resp = HttpResponseRedirect(url)
    resp["Cache-Control"] = (
        f"private, max-age={max_age}" if max_age > 0 else "private, no-store"
    )
    resp["Referrer-Policy"] = "no-referrer"
    if vary_accept:
        resp["Vary"] = "Accept"
    return resp


def resolve_requested_blob(raw_path: str) -> tuple[str | None, int]:
    """Blob for a legacy ``?path=`` argument, or ``(None, status)``.

    Flag off (local work, tests): any key/address in this bucket. Flag on:
    an app media URL with a valid, unexpired token, or a raw key under a
    public catalog prefix. A bare private key is refused — otherwise this
    endpoint would re-open the private bucket to anyone holding a key.
    """
    raw_path = (raw_path or "").strip()
    if private_media.is_media_url(raw_path):
        token = private_media.token_from_url(raw_path) or ""
        try:
            return private_media.verify_token(token), 200
        except private_media.TokenExpired:
            return None, 410
        except private_media.TokenError:
            return None, 404
    blob = (extract_blob_name_from_url(raw_path) or "").lstrip("/")
    if not blob:
        return None, 400
    if private_media.enabled() and not private_media.is_public_blob(blob):
        return None, 403
    return blob, 200


@require_GET
async def thumb(request: HttpRequest) -> HttpResponse:
    blob, status = resolve_requested_blob(request.GET.get("path") or "")
    if blob is None:
        return HttpResponse(status=status)
    security_log.note_file(blob)
    if blob.startswith("thumbs/"):
        return HttpResponse(status=400)

    width = parse_width(request.GET.get("w"))
    prefer_webp = request_prefers_webp(request)

    def _resolve_and_redirect() -> HttpResponse:
        target = (
            resolve_thumb_blob(blob, width)
            if prefer_webp
            else resolve_thumb_blob_for_format(blob, width, prefer_webp=False)
        )
        if target is NOT_IMAGE:
            return _not_an_image()
        return redirect_to_blob(target, vary_accept=True)

    return await sync_to_async(_resolve_and_redirect, thread_sensitive=False)()
