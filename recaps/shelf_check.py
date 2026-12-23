"""Read on-shelf photos from retail recaps: is the brand's product on the
shelf, roughly how many facings, is there a price tag, is there a gap.

A recap template has photo buckets (``FileRecapCategory``; see
``ambassadors.checkin_web.serialize_photo_buckets``). Photos an ambassador
filed under an on-shelf style bucket (the same words
:mod:`recaps.photo_check` uses) on a retail recap are read here, once each,
and the answer is stored as a :class:`recaps.models.ShelfReading`.

* Reading is a background job (:func:`read_pending_shelf_photos`, fired by
  the ``read-shelf-photos`` cron) or an explicit staff action for one recap
  (:func:`read_recap_shelf_photos`). Never on a page load.
* One reading per photo. ``unclear`` is a full answer; the model is told not
  to guess, and the code turns anything short of a confident answer into
  ``unclear`` or a blank. A call that failed outright is retried at most
  :data:`MAX_ATTEMPTS` times in total.
* The model is asked about the shelf and the product only. It is told to
  ignore people and it is sent the brand and product names, nothing else.
* A staff correction (:class:`recaps.models.ShelfReadingCorrection`) is stored
  separately and always wins (:func:`effective_answers`).
* Everything a brand sees (:func:`shelf_summary`) is counted here, in code,
  from stored answers on APPROVED recaps only.
* Out-of-stock and price alerts wait until the recap is approved, then go out
  once (:func:`send_held_shelf_alerts`).
* A photo filed in another section is read too when the photo library tagged
  it as a shelf display (:func:`tagged_shelf_q`).
"""

from __future__ import annotations

import gc
import logging
import re
import time as _stdlib_time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from recaps.photo_check import _KIND_WORDS
from recaps.receipt_reader import WAIT_KINDS
from utils.ai_telemetry import ai_telemetry_context, watch_failures
from utils.ai_text import AiUnavailable, generate_vision_json
from utils.private_media import media_url
from utils.stored_links import recap_file_key

time = SimpleNamespace(monotonic=_stdlib_time.monotonic)

logger = logging.getLogger(__name__)

YES, NO, UNCLEAR = "yes", "no", "unclear"
ANSWERS = (YES, NO, UNCLEAR)

# Bucket names that hold shelf photos: one vocabulary with the photo check.
SHELF_CATEGORY_IREGEX = "|".join(re.escape(word) for word in _KIND_WORDS["shelf"])

_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif")

# A call that failed (not an answer) is tried again, up to this many in all.
MAX_ATTEMPTS = 2
# The cron: at most this many photos and this long per run, and stop early
# when the model is clearly down.
DEFAULT_RUN_LIMIT = 40
MAX_RUN_LIMIT = 200
DEFAULT_RUN_SECONDS = 120
MAX_RUN_SECONDS = 240
MAX_CONSECUTIVE_FAILURES = 3
SHELF_MAX_IMAGE_BYTES = 25 * 1024 * 1024
SHELF_MAX_WORKERS = 2
# One staff click on one recap.
RECAP_RUN_LIMIT = 6
RECAP_RUN_SECONDS = 25
# Per HTTP attempt.
_MODEL_REQUEST_TIMEOUT = 20.0
_MODEL_MAX_TOKENS = 300
SHELF_MAX_DIM = 1400

MAX_FACINGS = 60
MAX_PLAUSIBLE_PRICE = Decimal("500")
_MAX_PRODUCT_NAMES = 40
# Stores listed under "not found" in the brand summary.
NOT_FOUND_LIST_MAX = 8

SHELF_LEVELS = (
    "eye_level",
    "top",
    "mid",
    "bottom",
    "endcap",
    "cooler",
    "unclear",
)

SHELF_SYSTEM = (
    "You look at one photo of a retail store shelf, cooler or display taken "
    "during a product sampling visit, and answer questions about one brand's "
    "product. Answer only from what is clearly visible. When you are not "
    "sure, answer unclear; do not guess. Do not identify, describe or "
    "mention any person; if people are in the frame, ignore them. "
    "productOnShelf: yes when at least one package of the named brand's "
    "product is on the shelf, no when the shelf is clearly visible and the "
    "product is not there, unclear otherwise. facings: the number of "
    "front-facing packages of that product in the front row, and "
    "facingsCountClear true only when they can be counted. priceTagVisible: "
    "yes when a shelf price tag for that product is visible. price: the "
    "price printed on that tag as a plain decimal, and priceLegible true "
    "only when every digit can be read. outOfStockGap: yes when there is an "
    "empty space on the shelf where that product belongs. "
    "shelfLevel: where the product sits ('eye_level', 'top', 'mid', 'bottom', "
    "'endcap', 'cooler', or 'unclear'). adjacentCompetitors: up to 6 competing "
    "brand names clearly readable on adjacent packages on the same shelf/cooler "
    "(empty list if none are clearly legible). promoTagVisible: yes if a sale "
    "or promo tag is clearly attached to the product's shelf slot."
)

_ANSWER_PROP = {"type": "string", "enum": list(ANSWERS)}
SHELF_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "isShelfPhoto",
        "productOnShelf",
        "facings",
        "facingsCountClear",
        "priceTagVisible",
        "price",
        "priceLegible",
        "outOfStockGap",
        "shelfLevel",
        "adjacentCompetitors",
        "promoTagVisible",
    ],
    "properties": {
        "isShelfPhoto": {"type": "boolean"},
        "productOnShelf": _ANSWER_PROP,
        "facings": {"type": "integer"},
        "facingsCountClear": {"type": "boolean"},
        "priceTagVisible": _ANSWER_PROP,
        # e.g. "3.49"; "" when there is no legible price.
        "price": {"type": "string"},
        "priceLegible": {"type": "boolean"},
        "outOfStockGap": _ANSWER_PROP,
        "shelfLevel": {"type": "string", "enum": list(SHELF_LEVELS)},
        "adjacentCompetitors": {
            "type": "array",
            "items": {"type": "string"},
        },
        "promoTagVisible": _ANSWER_PROP,
    },
}


# ─── Interpreting one answer ────────────────────────────────────────


def _answer(raw: object) -> str:
    return raw if raw in ANSWERS else UNCLEAR


def parse_price(raw: object) -> Decimal | None:
    text = str(raw if raw is not None else "").replace(",", "").replace("$", "").strip()
    if not re.fullmatch(r"\d{1,3}(\.\d{1,2})?", text):
        return None
    try:
        value = Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    if value <= 0 or value > MAX_PLAUSIBLE_PRICE:
        return None
    return value


def parse_facings(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 1 <= raw <= MAX_FACINGS else None


def interpret_shelf(parsed: dict | None) -> dict:
    """Model output → the fields of a ``ShelfReading``. Pure.

    ``None`` (the call failed) is ``failed``. A photo that is not a shelf is
    ``unreadable``. Otherwise ``read``, with every doubtful part ``unclear``
    or blank: a facing count only with the product on the shelf and a clear
    count, a price only with a visible tag and a legible, plausible amount.
    """
    blank = {
        "product_on_shelf": UNCLEAR,
        "facings": None,
        "price_tag_visible": UNCLEAR,
        "price": None,
        "out_of_stock_gap": UNCLEAR,
    }
    if not isinstance(parsed, dict):
        return {"status": "failed", **blank}
    if parsed.get("isShelfPhoto") is not True:
        return {"status": "unreadable", **blank}
    on_shelf = _answer(parsed.get("productOnShelf"))
    tag = _answer(parsed.get("priceTagVisible"))
    facings = None
    if on_shelf == YES and parsed.get("facingsCountClear") is True:
        facings = parse_facings(parsed.get("facings"))
    price = None
    if tag == YES and parsed.get("priceLegible") is True:
        price = parse_price(parsed.get("price"))
    return {
        "status": "read",
        "product_on_shelf": on_shelf,
        "facings": facings,
        "price_tag_visible": tag,
        "price": price,
        "out_of_stock_gap": _answer(parsed.get("outOfStockGap")),
    }


def interpret_shelf_telemetry(parsed: dict | None) -> dict:
    """Extract extended visual shelf telemetry (shelf level, adjacent
    competitors, promo tag) separately so :func:`interpret_shelf` keeps its
    exact 6-field ``ShelfReading`` contract."""
    if not isinstance(parsed, dict) or parsed.get("isShelfPhoto") is not True:
        return {
            "shelf_level": UNCLEAR,
            "adjacent_competitors": [],
            "promo_tag_visible": UNCLEAR,
        }
    shelf_level = str(parsed.get("shelfLevel") or UNCLEAR).strip().lower()
    if shelf_level not in SHELF_LEVELS:
        shelf_level = UNCLEAR
    raw_comps = parsed.get("adjacentCompetitors")
    comps: list[str] = []
    seen_c: set[str] = set()
    if isinstance(raw_comps, list):
        for item in raw_comps:
            clean = " ".join(str(item or "").split())[:60]
            if clean and clean.lower() not in seen_c:
                seen_c.add(clean.lower())
                comps.append(clean)
            if len(comps) >= 6:
                break
    return {
        "shelf_level": shelf_level,
        "adjacent_competitors": comps,
        "promo_tag_visible": _answer(parsed.get("promoTagVisible")),
    }


_SHELF_TEL_CACHE_PREFIX = "shelf:tel:v1:"


def save_shelf_telemetry(tenant_id: int | None, file_id: int, telemetry: dict | None) -> None:
    """Zero-migration persistence for extended visual shelf telemetry."""
    if not file_id or not isinstance(telemetry, dict):
        return
    has_data = (
        telemetry.get("shelf_level") not in (None, "", UNCLEAR)
        or bool(telemetry.get("adjacent_competitors"))
        or telemetry.get("promo_tag_visible") in (YES, NO)
    )
    if not has_data:
        return
    try:
        from django.core.cache import cache

        cache.set(f"{_SHELF_TEL_CACHE_PREFIX}{file_id}", telemetry, timeout=7 * 86400)
    except Exception:  # noqa: BLE001
        pass
    if not tenant_id:
        return
    try:
        from pilot.models import WorkspaceAuditLog

        WorkspaceAuditLog.objects.create(
            tenant_id=tenant_id,
            category="shelf_telemetry",
            action="reading",
            target_type="custom_recap_file",
            target_id=str(file_id),
            summary=f"Shelf telemetry: {telemetry.get('shelf_level') or 'unclear'}",
            metadata=telemetry,
        )
    except Exception:  # noqa: BLE001
        logger.debug("shelf telemetry audit write skipped file=%s", file_id, exc_info=True)


def load_shelf_telemetry_map(file_ids: list[int]) -> dict[int, dict]:
    """Batch-load extended shelf telemetry from cache + WorkspaceAuditLog."""
    ids = [int(fid) for fid in file_ids if fid]
    if not ids:
        return {}
    out: dict[int, dict] = {}
    try:
        from django.core.cache import cache

        key_map = {f"{_SHELF_TEL_CACHE_PREFIX}{fid}": fid for fid in ids}
        cached = cache.get_many(list(key_map.keys())) or {}
        for k, val in cached.items():
            if isinstance(val, dict) and k in key_map:
                out[key_map[k]] = val
    except Exception:  # noqa: BLE001
        pass
    missing = [fid for fid in ids if fid not in out]
    if not missing:
        return out
    try:
        from pilot.models import WorkspaceAuditLog

        rows = (
            WorkspaceAuditLog.objects.filter(
                category="shelf_telemetry",
                target_type="custom_recap_file",
                target_id__in=[str(fid) for fid in missing],
            )
            .order_by("-created_at", "-id")
            .values_list("target_id", "metadata")
        )
        to_cache: dict[str, dict] = {}
        for tid_str, meta in rows:
            try:
                fid = int(tid_str)
            except (TypeError, ValueError):
                continue
            if fid not in out and isinstance(meta, dict):
                out[fid] = meta
                to_cache[f"{_SHELF_TEL_CACHE_PREFIX}{fid}"] = meta
        if to_cache:
            try:
                from django.core.cache import cache

                cache.set_many(to_cache, timeout=7 * 86400)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        logger.debug("shelf telemetry bulk read skipped", exc_info=True)
    return out


def compose_prompt(brand: str, product_names: list[str]) -> str:
    lines = [f"Brand: {' '.join((brand or '').split())[:80] or 'not given'}"]
    names = [" ".join(n.split())[:80] for n in product_names if n and n.strip()]
    if names:
        lines.append("Its products:")
        lines.extend(f"- {name}" for name in names[:_MAX_PRODUCT_NAMES])
    lines.append("Answer for this brand's product. Ignore any people in the photo.")
    return "\n".join(lines)


def read_shelf_image(
    image_bytes: bytes,
    *,
    brand: str,
    product_names: list[str],
    service_tier: str | None = "flex",
    tenant_id: int | None = None,
) -> dict:
    """One shelf photo → interpreted answer. Raises only ``AiUnavailable``
    (no key), like the receipt reader."""
    if not image_bytes:
        return interpret_shelf(None)
    try:
        parsed = generate_vision_json(
            SHELF_SYSTEM,
            compose_prompt(brand, product_names),
            image_bytes=image_bytes,
            content_type="image/jpeg",
            schema=SHELF_SCHEMA,
            max_tokens=_MODEL_MAX_TOKENS,
            detail="high",
            reasoning_effort="low",
            service_tier=service_tier,
            prompt_cache_key=f"spark:shelf:t{tenant_id or 0}",
            timeout=_MODEL_REQUEST_TIMEOUT,
        )
    except AiUnavailable:
        raise
    except Exception:  # noqa: BLE001
        parsed = None
    out = interpret_shelf(parsed)
    if out.get("status") == "read":
        out["telemetry"] = interpret_shelf_telemetry(parsed)
    return out


# ─── Which photos ───────────────────────────────────────────────────


def retail_recap_q(prefix: str = "") -> Q:
    """Custom recaps that are a retail visit: the event type, the request
    type or the recap template says "retail". ``prefix`` is the ORM path to
    the ``CustomRecap`` (``""`` on it, ``"custom_recap__"`` on its files)."""
    return (
        Q(**{f"{prefix}event__event_type__name__icontains": "retail"})
        | Q(**{f"{prefix}event__request__request_type__name__icontains": "retail"})
        | Q(**{f"{prefix}custom_recap_template__name__icontains": "retail"})
    )


def _image_q() -> Q:
    images = Q()
    for suffix in _IMAGE_SUFFIXES:
        images |= Q(url__iendswith=suffix)
    return images


def tagged_shelf_q() -> Q:
    """Files the photo library tagged as a shelf display, whatever section
    they were filed in. Receipts are never tagged, so never included."""
    from photo_library.models import RecapPhotoTag

    return Q(
        library_tag__status=RecapPhotoTag.STATUS_TAGGED,
        library_tag__shows__contains=["shelf_display"],
    )


def counted_shelf_q() -> Q:
    """Everything in an on-shelf style section, plus tagged photos from other
    sections once they have an answer (so one that is not read yet never adds
    an unread visit).

    Client figures still count the shelf section only. They must all move to
    this together, or two pages would show different numbers."""
    answered = Q(shelf_reading__status="read") | Q(shelf_correction__isnull=False)
    return Q(file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX) | (
        tagged_shelf_q() & answered
    )


def shelf_files(*, recap_id: int | None = None):
    """Shelf photos on retail custom recaps: see :func:`counted_shelf_q`, plus
    tagged photos still waiting to be read, if they were added on or after
    ``settings.TAGGED_SHELF_FROM``. Older ones are read only by
    ``manage.py read_tagged_shelf_photos --apply``."""
    from recaps.models import CustomRecapFile

    qs = (
        CustomRecapFile.objects.filter(
            counted_shelf_q()
            | (tagged_shelf_q() & Q(created_at__gte=settings.TAGGED_SHELF_FROM)),
            custom_recap__isnull=False,
        )
        .filter(retail_recap_q("custom_recap__"))
        .filter(_image_q())
    )
    if recap_id is not None:
        qs = qs.filter(custom_recap_id=recap_id)
    return qs.distinct()


def _unanswered_q() -> Q:
    """Never read, or a failed call with attempts left."""
    from recaps.models import ShelfReading

    return Q(shelf_reading__isnull=True) | Q(
        shelf_reading__status=ShelfReading.STATUS_FAILED,
        shelf_reading__attempts__lt=MAX_ATTEMPTS,
    )


def old_tagged_shelf_files(*, tenant_id: int | None = None):
    """Unread tagged shelf photos from before
    ``settings.TAGGED_SHELF_FROM`` that sit in another section, on retail
    recaps that are not archived."""
    from recaps.models import CustomRecapFile

    qs = (
        CustomRecapFile.objects.filter(
            tagged_shelf_q(),
            _unanswered_q(),
            retail_recap_q("custom_recap__"),
            _image_q(),
            created_at__lt=settings.TAGGED_SHELF_FROM,
            custom_recap__archived_at__isnull=True,
        )
        .exclude(file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX)
    )
    if tenant_id:
        qs = qs.filter(custom_recap__tenant_id=tenant_id)
    return qs


# Photos never tried come first, newest first. Then the ones a try left
# without an answer, the longest ago first.
_READING_ORDER = (F("shelf_reading__read_at").asc(nulls_first=True), "-id")


def pending_shelf_files(
    *, tenant_id: int | None = None, since_days: int = 45, recap_id: int | None = None
):
    """Shelf photos with no answer yet (never read, or a failed call with
    attempts left), in the order to read them. Archived recaps are skipped. With
    ``recap_id``, staff asked for it, so used-up attempts don't count."""
    from recaps.models import ShelfReading

    unanswered = _unanswered_q()
    if recap_id is not None:
        unanswered |= Q(shelf_reading__status=ShelfReading.STATUS_FAILED)
    qs = shelf_files(recap_id=recap_id).filter(
        unanswered, custom_recap__archived_at__isnull=True
    )
    if recap_id is None:
        qs = qs.filter(
            custom_recap__created_at__gte=timezone.now() - timedelta(days=since_days)
        )
    if tenant_id:
        qs = qs.filter(custom_recap__tenant_id=tenant_id)
    return qs.select_related("custom_recap__tenant").order_by(*_READING_ORDER)


def _product_names(tenant_id: int, cache: dict) -> list[str]:
    if tenant_id not in cache:
        from events.models import Product

        cache[tenant_id] = list(
            Product.objects.filter(tenant_id=tenant_id)
            .order_by("name", "id")
            .values_list("name", flat=True)[:_MAX_PRODUCT_NAMES]
        )
    return cache[tenant_id]


def _read_files(
    files,
    *,
    limit: int,
    max_seconds: float,
    service_tier: str | None = "flex",
    alerts: bool = True,
    background: bool = True,
) -> dict:
    """Read up to ``limit`` files within ``max_seconds`` and store each answer.
    With ``alerts=False`` these photos never send an alert, now or later.
    ``background=False`` is for staff who are waiting: background runs pause at
    the daily AI spending warning, and theirs goes on until the daily stop.

    GCS download, downscaling, and vision API calls run concurrently across up to
    3 worker threads while every Django ORM read/write stays on the caller thread.
    """
    from PIL import Image as PilImage
    from PIL import UnidentifiedImageError

    from recaps.heic_conversion import display_blob_name, is_heic_blob
    from recaps.models import ShelfReading
    from recaps.pdf import ImageOversizedError, downscale_image_bytes
    from utils.gcs import BlobTooLargeError, download_blob_bytes

    counts = {"read": 0, "unreadable": 0, "failed": 0, "skipped": 0, "errors": 0}
    started = time.monotonic()
    consecutive_failures = 0
    products: dict[int, list[str]] = {}
    stopped = ""
    waiting = False

    pending_list = list(files[:limit])

    def _download_bounded(source_blob: str) -> bytes | None:
        try:
            data = download_blob_bytes(source_blob, max_bytes=SHELF_MAX_IMAGE_BYTES)
        except TypeError:
            # Test doubles that mock `download_blob_bytes` with a 1-arg callable.
            data = download_blob_bytes(source_blob)
        if data and len(data) > SHELF_MAX_IMAGE_BYTES:
            raise BlobTooLargeError(
                f"Shelf blob {source_blob} exceeds {SHELF_MAX_IMAGE_BYTES} byte cap"
            )
        return data

    def _downscale_bounded(raw_bytes: bytes) -> bytes:
        try:
            return downscale_image_bytes(
                raw_bytes, max_dim=SHELF_MAX_DIM, strict_limits=True
            )
        except TypeError:
            return downscale_image_bytes(raw_bytes, max_dim=SHELF_MAX_DIM) or raw_bytes

    def _fetch_and_read(
        source_blob: str, brand: str, prod_names: list[str], tenant_id: int | None
    ) -> tuple[str, object]:
        try:
            data = _download_bounded(source_blob)
            if not data:
                return ("error", None)
            data = _downscale_bounded(data)
            # Set here because a thread pool does not carry it over.
            with (
                ai_telemetry_context(catch_up=background),
                watch_failures() as reasons,
            ):
                ans = read_shelf_image(
                    data,
                    brand=brand,
                    product_names=prod_names,
                    service_tier=service_tier,
                    tenant_id=tenant_id,
                )
            if ans["status"] == "failed" and reasons and reasons[-1] in WAIT_KINDS:
                return ("no_answer" if reasons[-1] == "outage" else "wait", None)
            return ("ok", ans)
        except AiUnavailable:
            return ("unavailable", None)
        except (
            BlobTooLargeError,
            ImageOversizedError,
            UnidentifiedImageError,
            PilImage.DecompressionBombError,
        ) as exc:
            return ("unreadable", exc)
        except Exception as exc:  # noqa: BLE001
            return ("exc", exc)

    idx = 0
    n_files = len(pending_list)
    with ThreadPoolExecutor(max_workers=SHELF_MAX_WORKERS) as pool:
        while idx < n_files:
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                stopped = "failures"
                break
            batch_cap = min(
                SHELF_MAX_WORKERS, MAX_CONSECUTIVE_FAILURES - consecutive_failures
            )
            batch: list[tuple[object, object, str, str, list[str], int]] = []
            while idx < n_files and len(batch) < batch_cap:
                if time.monotonic() - started > max_seconds:
                    stopped = "time"
                    break
                recap_file = pending_list[idx]
                idx += 1
                blob = recap_file_key(str(recap_file.url)) or ""
                if not blob:
                    counts["skipped"] += 1
                    continue
                recap = recap_file.custom_recap
                source = display_blob_name(blob) if is_heic_blob(blob) else blob
                brand = getattr(recap.tenant, "name", "") or ""
                prod_names = list(_product_names(recap.tenant_id, products))
                existing = ShelfReading.objects.filter(
                    custom_recap_file=recap_file
                ).first()
                attempts = (existing.attempts if existing else 0) + 1
                # Pre-decode crash-quarantine checkpoint: if Pillow/libheif
                # crashes or OOMs the container, this file already records the
                # failed attempt and stops looping after MAX_ATTEMPTS.
                ShelfReading.objects.update_or_create(
                    custom_recap_file=recap_file,
                    defaults={
                        "status": ShelfReading.STATUS_FAILED,
                        "attempts": attempts,
                    },
                )
                batch.append((recap_file, recap, source, brand, prod_names, attempts))
            if not batch:
                break

            futures = [
                pool.submit(_fetch_and_read, src, brand, pnames, rec.tenant_id)
                for (_rf, rec, src, brand, pnames, _att) in batch
            ]
            results = [f.result() for f in futures]

            for (recap_file, recap, _src, _brand, _pnames, attempts), (kind, payload) in zip(
                batch, results
            ):
                if kind in ("unavailable", "wait", "no_answer"):
                    # No key, a daily limit, or OpenAI can't answer now: roll
                    # back the pre-decode checkpoint, so the photo keeps its
                    # tries and is read when AI returns. A call that got no
                    # answer in time can be down to the photo, so its row
                    # stays and the next run reads the others first.
                    waiting = True
                    consecutive_failures += 1
                    if kind == "unavailable":
                        stopped = "unavailable"
                    elif consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        stopped = stopped or "failures"
                    if attempts <= 1 and kind != "no_answer":
                        ShelfReading.objects.filter(
                            custom_recap_file=recap_file,
                            status=ShelfReading.STATUS_FAILED,
                            attempts=1,
                        ).delete()
                    else:
                        ShelfReading.objects.filter(
                            custom_recap_file=recap_file
                        ).update(attempts=attempts - 1)
                    continue
                if kind == "unreadable":
                    logger.warning(
                        "shelf photo unreadable/oversized for file %s: %s",
                        recap_file.id,
                        payload,
                    )
                    ShelfReading.objects.update_or_create(
                        custom_recap_file=recap_file,
                        defaults={
                            "status": ShelfReading.STATUS_UNREADABLE,
                            "attempts": attempts,
                        },
                    )
                    counts["unreadable"] += 1
                    consecutive_failures = 0
                    continue
                if kind == "error":
                    counts["errors"] += 1
                    continue
                if kind == "exc":
                    logger.warning(
                        "shelf read failed for file %s: %s", recap_file.id, payload
                    )
                    counts["errors"] += 1
                    continue

                answer = dict(payload)  # type: ignore[arg-type]
                status = answer.pop("status")
                telemetry = answer.pop("telemetry", None)
                if status == "read" and not alerts:
                    _set_alert_state(recap_file, _ALERT_NEVER)
                ShelfReading.objects.update_or_create(
                    custom_recap_file=recap_file,
                    defaults={"status": status, "attempts": attempts, **answer},
                )
                if status == "read" and isinstance(telemetry, dict):
                    save_shelf_telemetry(
                        getattr(recap, "tenant_id", None), recap_file.id, telemetry
                    )
                if status == "read" and alerts:
                    hold_shelf_alert(recap_file)
                counts[status] += 1
                consecutive_failures = (
                    consecutive_failures + 1 if status == "failed" else 0
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    stopped = stopped or "failures"
            if stopped:
                break
            gc.collect()
    return {**counts, "ai_unavailable": waiting, "stopped": stopped}


def read_pending_shelf_photos(
    *,
    tenant_id: int | None = None,
    since_days: int = 45,
    limit: int = DEFAULT_RUN_LIMIT,
    max_seconds: float = DEFAULT_RUN_SECONDS,
) -> dict:
    """The cron: read unread shelf photos, within a count and time budget."""
    from digest.cron_views import cron_advisory_lock

    limit = max(1, min(int(limit or DEFAULT_RUN_LIMIT), MAX_RUN_LIMIT))
    max_seconds = max(5.0, min(float(max_seconds or DEFAULT_RUN_SECONDS), MAX_RUN_SECONDS))
    with cron_advisory_lock("recaps.read_pending_shelf_photos") as acquired:
        if not acquired:
            return {
                "read": 0,
                "unreadable": 0,
                "failed": 0,
                "skipped": 0,
                "errors": 0,
                "ai_unavailable": False,
                "stopped": "locked",
                "locked": True,
                "skipped_reason": "locked",
                "remaining": pending_shelf_files(
                    tenant_id=tenant_id, since_days=since_days
                ).count(),
            }
        files = pending_shelf_files(tenant_id=tenant_id, since_days=since_days)
        report = _read_files(
            files, limit=limit, max_seconds=max_seconds, service_tier="flex"
        )
        report["remaining"] = pending_shelf_files(
            tenant_id=tenant_id, since_days=since_days
        ).count()
        return report


def read_old_tagged_shelf_photos(*, limit: int, tenant_id: int | None = None) -> dict:
    """Read up to ``limit`` old tagged shelf photos (see
    :func:`old_tagged_shelf_files`). They never send an alert."""
    from digest.cron_views import cron_advisory_lock

    with cron_advisory_lock("recaps.read_pending_shelf_photos") as acquired:
        if not acquired:
            return {"locked": True}
        return _read_files(
            old_tagged_shelf_files(tenant_id=tenant_id)
            .select_related("custom_recap__tenant")
            .order_by(*_READING_ORDER),
            limit=max(1, min(int(limit), MAX_RUN_LIMIT)),
            max_seconds=MAX_RUN_SECONDS,
            alerts=False,
        )


def read_recap_shelf_photos(recap_id: int) -> dict:
    """Staff asked for one recap: read its unread shelf photos now."""
    files = pending_shelf_files(recap_id=recap_id)
    return _read_files(
        files,
        limit=RECAP_RUN_LIMIT,
        max_seconds=RECAP_RUN_SECONDS,
        service_tier=None,
        background=False,
    )


# ─── Answers, with the staff correction on top ──────────────────────


def _answers_of(row) -> dict:
    return {
        "product_on_shelf": _answer(row.product_on_shelf),
        "facings": row.facings,
        "price_tag_visible": _answer(row.price_tag_visible),
        "price": row.price,
        "out_of_stock_gap": _answer(row.out_of_stock_gap),
    }


def effective_answers(reading, correction) -> dict | None:
    """The answer to use for one photo: the staff correction when there is
    one, else what was read. ``None`` when there is neither (not read yet,
    not a shelf photo, or a failed call)."""
    if correction is not None:
        return _answers_of(correction)
    if reading is not None and reading.status == "read":
        return _answers_of(reading)
    return None


def save_correction(
    recap_file,
    *,
    product_on_shelf: str,
    facings: int | None,
    price_tag_visible: str,
    price,
    out_of_stock_gap: str,
    note: str = "",
    user=None,
):
    """Store a staff member's answers for one photo. The reading is untouched."""
    from recaps.models import ShelfReadingCorrection

    for value in (product_on_shelf, price_tag_visible, out_of_stock_gap):
        if value not in ANSWERS:
            raise ValueError("Answers must be yes, no or unclear.")
    if facings is not None and not 0 <= int(facings) <= 999:
        raise ValueError("Facings must be a small whole number.")
    amount = None
    if price not in (None, ""):
        amount = parse_price(price)
        if amount is None:
            raise ValueError("Price must be an amount like 3.49.")
    row, _ = ShelfReadingCorrection.objects.update_or_create(
        custom_recap_file=recap_file,
        defaults={
            "product_on_shelf": product_on_shelf,
            "facings": int(facings) if facings is not None and product_on_shelf == YES else None,
            "price_tag_visible": price_tag_visible,
            "price": amount if price_tag_visible == YES else None,
            "out_of_stock_gap": out_of_stock_gap,
            "note": (note or "").strip()[:2000],
            "corrected_by": user if getattr(user, "pk", None) else None,
        },
    )
    hold_shelf_alert(recap_file)
    return row


# ─── Alerts: held until the recap is approved, then sent once ───────

# One row per photo in the internal audit log (staff only, no reading in it).
# ``detail`` is the state; ``params["sent"]`` lists what already went out.
_ALERT_LOG_KIND = "shelf_alert"
_ALERT_HELD, _ALERT_DONE, _ALERT_NEVER = "held", "done", "never"
# The brand webhook, next to the regional alert kinds.
_ALERT_OOS_WEBHOOK = "oos_webhook"


def _alert_log_key(file_id: int) -> str:
    return f"shelf_photo:{file_id}"


def _set_alert_state(recap_file, state: str) -> None:
    """Record ``state`` for one photo. A photo marked never stays never."""
    from recaps.models import CustomRecapFile
    from utils.abuse.models import AuditLogEntry

    with transaction.atomic():
        # One writer per photo at a time: the log has no unique key.
        CustomRecapFile.objects.select_for_update().filter(id=recap_file.id).first()
        log = AuditLogEntry.objects.filter(
            kind=_ALERT_LOG_KIND, operation=_alert_log_key(recap_file.id)
        ).first()
        if log is None:
            AuditLogEntry.objects.create(
                kind=_ALERT_LOG_KIND,
                operation=_alert_log_key(recap_file.id),
                tenant_id=getattr(
                    getattr(recap_file, "custom_recap", None), "tenant_id", None
                ),
                detail=state,
                params={"sent": []},
            )
        elif log.detail not in (state, _ALERT_NEVER):
            log.detail = state
            log.save(update_fields=["detail"])


def hold_shelf_alert(recap_file) -> None:
    """A photo was just read or corrected: hold its alert. If the recap is
    approved already there is nothing to wait for, so send it. Never raises."""
    try:
        _set_alert_state(recap_file, _ALERT_HELD)
        _send_held_alert(recap_file.id)
    except Exception:  # noqa: BLE001
        logger.warning("shelf alert not held for file %s", recap_file.id, exc_info=True)


def send_held_shelf_alerts(recap_id: int) -> int:
    """The recap was approved: send the alerts its shelf photos were holding,
    each once, from the answers as they stand now (a staff correction wins,
    and one that clears the problem sends nothing). Returns how many photos
    alerted. Never raises, so it can never fail an approval."""
    from recaps.models import CustomRecapFile
    from utils.abuse.models import AuditLogEntry

    sent = 0
    try:
        file_ids = {
            _alert_log_key(pk): pk
            for pk in CustomRecapFile.objects.filter(custom_recap_id=recap_id)
            .filter(Q(shelf_reading__isnull=False) | Q(shelf_correction__isnull=False))
            .values_list("id", flat=True)
        }
        if not file_ids:
            return 0
        held = AuditLogEntry.objects.filter(
            kind=_ALERT_LOG_KIND, detail=_ALERT_HELD, operation__in=list(file_ids)
        ).values_list("operation", flat=True)
        for key in list(held):
            sent += int(_send_held_alert(file_ids[key]))
    except Exception:  # noqa: BLE001
        logger.warning("held shelf alerts not sent for recap %s", recap_id, exc_info=True)
    return sent


def _send_held_alert(file_id: int) -> bool:
    """Send one photo's held alert if its recap is approved. What is about to
    go out is written down first, under a lock, so two callers can never both
    send it."""
    from pilot.regional_alerts import matching_alert_kinds
    from recaps.models import CustomRecapFile
    from utils.abuse.models import AuditLogEntry

    with transaction.atomic():
        recap_file = (
            CustomRecapFile.objects.select_for_update(of=("self",))
            .select_related(
                "shelf_reading",
                "shelf_correction",
                "custom_recap__event__retailer",
                "custom_recap__event__request__retailer",
                "custom_recap__event__state",
                "custom_recap__event__location__state",
            )
            .filter(
                id=file_id,
                custom_recap__approved=True,
                custom_recap__archived_at__isnull=True,
            )
            .first()
        )
        if recap_file is None:
            return False
        log = AuditLogEntry.objects.filter(
            kind=_ALERT_LOG_KIND, operation=_alert_log_key(file_id), detail=_ALERT_HELD
        ).first()
        if log is None:
            return False
        correction = getattr(recap_file, "shelf_correction", None)
        answers = effective_answers(
            getattr(recap_file, "shelf_reading", None), correction
        )
        recap = recap_file.custom_recap
        event = recap.event
        place: dict[str, Any] = {
            "tenant_id": recap.tenant_id,
            "store_name": _store_name(event),
            "state_code": _event_state_code(event),
        }
        kinds: set[str] = set()
        if answers is not None:
            kinds = matching_alert_kinds(**place, **_alert_answers(answers))
            if answers["product_on_shelf"] == NO or answers["out_of_stock_gap"] == YES:
                kinds.add(_ALERT_OOS_WEBHOOK)
        already = set((log.params or {}).get("sent") or [])
        new = kinds - already
        log.detail = _ALERT_DONE
        log.params = {"sent": sorted(already | new)}
        log.save(update_fields=["detail", "params"])
    if answers is None or not new:
        return False
    _dispatch_shelf_alerts(
        recap_file, answers, new, already, place, corrected=correction is not None
    )
    return True


def _alert_answers(answers: dict, *, skip: frozenset | set = frozenset()) -> dict:
    """The answers a regional alert is judged on, without what was sent."""
    from pilot.models import RegionalAlertDelivery as Delivery

    out_of_stock = Delivery.TRIGGER_OOS not in skip
    return {
        "product_on_shelf": answers["product_on_shelf"] if out_of_stock else None,
        "out_of_stock_gap": answers["out_of_stock_gap"] if out_of_stock else None,
        "price_tag_visible": (
            answers["price_tag_visible"]
            if Delivery.TRIGGER_MISSING_TAG not in skip
            else None
        ),
        "observed_price": (
            answers["price"] if Delivery.TRIGGER_PRICE_DRIFT not in skip else None
        ),
    }


def _dispatch_shelf_alerts(
    recap_file, answers: dict, new: set, already: set, place: dict, *, corrected: bool
) -> None:
    from pilot.regional_alerts import dispatch_regional_shelf_alerts
    from pilot.webhooks import dispatch_webhook_event

    recap = recap_file.custom_recap
    event_day = _event_day(recap.event)
    if _ALERT_OOS_WEBHOOK in new:
        price = answers["price"]
        data = {
            "fileId": str(recap_file.id),
            "recapUuid": str(recap.uuid),
            "storeName": place["store_name"],
            "eventDate": event_day,
            "productOnShelf": answers["product_on_shelf"],
            "outOfStockGap": answers["out_of_stock_gap"],
            "priceTagVisible": answers["price_tag_visible"],
            "price": f"{price:.2f}" if price is not None else None,
            "facings": answers["facings"],
        }
        if corrected:
            data["source"] = "staff_correction"
        try:
            dispatch_webhook_event(
                tenant_id=recap.tenant_id, event_type="shelf.oos_detected", data=data
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "shelf.oos_detected webhook failed for file %s", recap_file.id, exc_info=True
            )
    if new - {_ALERT_OOS_WEBHOOK}:
        try:
            dispatch_regional_shelf_alerts(
                **place,
                event_date=event_day,
                **_alert_answers(answers, skip=already),
                photo_url=str(recap_file.url or ""),
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "regional shelf alert failed for file %s", recap_file.id, exc_info=True
            )


def recap_shelf_photos(recap_id: int) -> list[dict]:
    """Every shelf photo on one recap with its reading and correction, for
    the staff review page."""
    from recaps.heic_conversion import display_blob_name

    rows = []
    files = (
        shelf_files(recap_id=recap_id)
        .select_related(
            "file_recap_category",
            "shelf_reading",
            "shelf_correction",
            "shelf_correction__corrected_by",
        )
        .order_by("id")
    )
    for recap_file in files:
        reading = getattr(recap_file, "shelf_reading", None)
        correction = getattr(recap_file, "shelf_correction", None)
        url = media_url(display_blob_name(recap_file_key(str(recap_file.url)))) or ""
        rows.append(
            {
                "file_id": recap_file.id,
                "file_url": url,
                "bucket_name": getattr(recap_file.file_recap_category, "name", "") or "",
                "reading": reading,
                "correction": correction,
            }
        )
    return rows


# ─── Brand summary ──────────────────────────────────────────────────


def visit_answer(photo_answers: list[dict]) -> dict:
    """Several photos from one visit → one answer for the visit. Pure.

    On shelf: yes when any photo shows the product; no only when every photo
    says no; otherwise unclear. Price tag: yes when any photo shows one.
    Gap on the shelf: yes when any photo shows one; no only when every photo
    says no; otherwise unclear.
    """
    on_shelf = [a["product_on_shelf"] for a in photo_answers]
    if YES in on_shelf:
        product = YES
    elif on_shelf and all(a == NO for a in on_shelf):
        product = NO
    else:
        product = UNCLEAR
    gaps = [a.get("out_of_stock_gap") for a in photo_answers]
    if YES in gaps:
        gap = YES
    elif gaps and all(g == NO for g in gaps):
        gap = NO
    else:
        gap = UNCLEAR
    return {
        "product_on_shelf": product,
        "price_tag_visible": YES
        if any(a["price_tag_visible"] == YES for a in photo_answers)
        else UNCLEAR,
        "out_of_stock_gap": gap,
    }


def _store_name(event) -> str:
    retailer = getattr(event, "retailer", None)
    request = getattr(event, "request", None)
    for name in (
        getattr(retailer, "name", None),
        getattr(getattr(request, "retailer", None), "name", None) if request else None,
        getattr(request, "retailer_name", None) if request else None,
        getattr(event, "name", None),
    ):
        if name and str(name).strip():
            return str(name).strip()[:120]
    return "Store not named"


def _event_day(event) -> str:
    for value in (
        getattr(event, "date", None),
        getattr(event, "start_time", None),
        getattr(getattr(event, "request", None), "date", None),
    ):
        if value:
            try:
                return value.date().isoformat() if hasattr(value, "date") else value.isoformat()
            except Exception:  # noqa: BLE001
                continue
    return ""


def _event_state_code(event) -> str:
    if event is None:
        return ""
    loc = getattr(event, "location", None)
    for code in (
        getattr(getattr(event, "state", None), "code", None),
        getattr(getattr(loc, "state", None), "code", None) if loc else None,
    ):
        if code and str(code).strip():
            return str(code).strip().upper()
    req = getattr(event, "request", None)
    address = (
        getattr(event, "address", None)
        or (getattr(req, "address", None) if req else None)
        or ""
    ).strip()
    if address:
        try:
            from events.market import parse_address_geo

            geo = parse_address_geo(address)
            if geo and geo.state_code:
                return str(geo.state_code).strip().upper()
        except Exception:  # noqa: BLE001
            pass
    return ""


_SHELF_SUMMARY_FILE_ONLY_FIELDS = (
    "id",
    "custom_recap_id",
    "shelf_reading__id",
    "shelf_reading__custom_recap_file_id",
    "shelf_reading__status",
    "shelf_reading__product_on_shelf",
    "shelf_reading__facings",
    "shelf_reading__price_tag_visible",
    "shelf_reading__price",
    "shelf_reading__out_of_stock_gap",
    "shelf_correction__id",
    "shelf_correction__custom_recap_file_id",
    "shelf_correction__product_on_shelf",
    "shelf_correction__facings",
    "shelf_correction__price_tag_visible",
    "shelf_correction__price",
    "shelf_correction__out_of_stock_gap",
)


def shelf_summary(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """On-shelf figures for one brand from APPROVED retail recaps in the
    window (by event date). Counted here from stored answers.

    The base is retail visits with at least one shelf photo that has an
    answer. ``unread_visits`` are visits whose shelf photos have none yet.
    No ambassador, no staff note.
    """
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    return cached_tenant_report(
        "shelf_summary",
        tenant_id,
        cache_params,
        lambda: _shelf_summary_uncached(
            tenant_id,
            start,
            end,
            states=norm_states or None,
            chains=norm_chains or None,
            distributor_ids=norm_dist or None,
        ),
        domain="shelf_readings",
    )


def _shelf_summary_uncached(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    from events.distributor_scope import recap_distributor_q
    from recaps.models import CustomRecap, CustomRecapFile
    from recaps.tenant_overview import (
        _approved_only,
        _filter_event_window,
        _inclusive_dates_to_window,
    )
    from utils.graphql.territory import recap_chains_q, recap_states_q

    window = _inclusive_dates_to_window(start, end)
    recaps = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(tenant_id=tenant_id).filter(retail_recap_q()),
            "event__",
            window,
        ),
        "",
    ).filter(archived_at__isnull=True)
    st_q = recap_states_q(states)
    if st_q is not None:
        recaps = recaps.filter(st_q)
    ch_q = recap_chains_q(chains, is_custom=True)
    if ch_q is not None:
        recaps = recaps.filter(ch_q)
    if distributor_ids:
        recaps = recaps.filter(recap_distributor_q(distributor_ids))
    recap_ids = list(recaps.values_list("id", flat=True).distinct())

    counts = {"visits": 0, "on_shelf": 0, "not_found": 0, "unclear": 0, "price_tag": 0}
    if not recap_ids:
        return {
            **counts,
            "unread_visits": 0,
            "not_found_stores": [],
            "not_found_more": 0,
        }

    by_recap: dict[int, list[dict | None]] = {}
    files = (
        CustomRecapFile.objects.filter(
            custom_recap_id__in=recap_ids,
            file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
        )
        .filter(_image_q())
        .select_related("shelf_reading", "shelf_correction")
        .only(*_SHELF_SUMMARY_FILE_ONLY_FIELDS)
    )
    for recap_file in files:
        by_recap.setdefault(recap_file.custom_recap_id, []).append(
            effective_answers(
                getattr(recap_file, "shelf_reading", None),
                getattr(recap_file, "shelf_correction", None),
            )
        )

    unread_visits = 0
    not_found_ids: list[int] = []
    for recap_id, answers in by_recap.items():
        known = [a for a in answers if a is not None]
        if not known:
            unread_visits += 1
            continue
        visit = visit_answer(known)
        counts["visits"] += 1
        if visit["product_on_shelf"] == YES:
            counts["on_shelf"] += 1
        elif visit["product_on_shelf"] == NO:
            counts["not_found"] += 1
            not_found_ids.append(recap_id)
        else:
            counts["unclear"] += 1
        if visit["price_tag_visible"] == YES:
            counts["price_tag"] += 1

    stores = []
    if not_found_ids:
        rows = (
            CustomRecap.objects.filter(id__in=not_found_ids)
            .select_related("event__retailer", "event__request__retailer")
            .order_by("-event__date", "-id")
        )
        for recap in rows[:NOT_FOUND_LIST_MAX]:
            stores.append(
                {"store_name": _store_name(recap.event), "event_date": _event_day(recap.event)}
            )
    return {
        **counts,
        "unread_visits": unread_visits,
        "not_found_stores": stores,
        "not_found_more": max(0, len(not_found_ids) - len(stores)),
    }
