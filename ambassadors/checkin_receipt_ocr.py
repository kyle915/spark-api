"""Pre-submit receipt OCR, brand-spend proposal, and mismatch advisories for walk-up check-in.

When an ambassador drops a receipt photo into an expense/receipt bucket on the
public check-in recap form, ``POST /api/public/checkin/<code>/receipt-read``
calls :func:`read_checkin_receipt`:

1. **Itemized brand spend proposal** — reuses :mod:`recaps.receipt_reader` +
   :func:`recaps.receipt_spend.summarize_receipt` (with automatic fallback to
   Google Cloud Vision :func:`receipts.ocr.run_ocr` when ``OPENAI_API_KEY`` is
   unset or unavailable) to read the printed total and line items, excluding
   non-brand items when both brand and non-brand lines are detected.
2. **Non-blocking pre-submit advisories** — checks:
   * ``store_mismatch``: receipt merchant / store # vs shift venue;
   * ``date_mismatch``: printed receipt date vs shift calendar date;
   * ``multiple_receipts``: more than one paper receipt in a single photo;
   * ``duplicate_receipt``: image SHA-256 or OCR duplicate hashes
     (``fingerprint``, ``ticket_key``, ``loose_key``) against prior submissions.

Advisory only: nothing is written to storage or the database, ambassador PII is
never sent to any model or echoed in public messages, and any missing
credential, timeout, or unreadable image degrades cleanly without blocking
recap submission.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from datetime import date, datetime
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q

from ambassadors import checkin_web
from events.models import Retailer
from recaps.models import (
    CustomRecap,
    CustomRecapFile,
    Recap,
    RecapFile,
    ReceiptReading,
)
from recaps.pdf import downscale_image_bytes
from recaps.photo_reuse import _family_ids, normalize_content_sha256
from recaps.recap_location import (
    ChainIndex,
    chain_in_text,
    is_house_number,
    parse_address_geo,
    printed_state,
    same_street_address,
    street_in_text,
    title_store_text,
)
from recaps.receipt_reader import (
    READ_MAX_DIM,
    RECEIPT_SYSTEM_V3,
    RECEIPT_USER_V3,
    _RECEIPT_SCHEMA_V3,
    brand_hint_for_tenant,
    interpret_detail,
    interpret_reading,
    is_brand_line,
    normalize_ticket,
    parse_signed_money,
    parse_store_number,
    parse_total,
    receipt_keys,
    scrub_card_numbers,
)
from recaps.receipt_spend import summarize_receipt
from receipts.models import ConsumerReceipt
from receipts.ocr import OcrResult, run_ocr
from utils.ai_text import AiUnavailable, generate_vision_json

logger = logging.getLogger(__name__)

RECEIPT_UNREADABLE = "Could not read that receipt. Enter the spend amount by hand."

# Bounded well inside the mobile page's 12-second fetch timeout (and 9-second
# submit wait).
MODEL_DEADLINE_SECONDS = 8.0
_MODEL_REQUEST_TIMEOUT = 7.0
_MODEL_MAX_TOKENS = 1200
_MIN_REMAINING_SECONDS = 0.05
_MAX_INFLIGHT_READS = 8

MAX_IMAGE_BYTES = 4_000_000
RESULT_CACHE_SECONDS = 15 * 60
VERDICT_CACHE_SECONDS = 24 * 60 * 60
SUBMIT_RECEIPT_CHECK_BUDGET_SECONDS = 5.0
SUBMIT_RECEIPT_CHECK_MAX_UNCACHED = 4
_FAST_COUNT_MAX_DIM = 768
_FAST_COUNT_TIMEOUT = 3.5

_FAST_COUNT_SYSTEM = (
    "You inspect a photo uploaded as a retail receipt and count how many "
    "separate physical paper receipts appear in the frame. Two receipts side by "
    "side or overlapping count as 2 (never 1). One long receipt folded or "
    "photographed once counts as 1. A banking/card-app screenshot counts as 1. "
    "If the image is not a receipt at all, set isReceipt to false and receiptCount to 1."
)
_FAST_COUNT_USER = (
    "Is this a receipt photo, and how many separate physical paper receipts are "
    "visible in the frame? Return JSON with isReceipt and receiptCount."
)
_FAST_COUNT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["isReceipt", "receiptCount"],
    "properties": {
        "isReceipt": {"type": "boolean"},
        "receiptCount": {"type": "integer"},
    },
}

_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")

# Non-blocking admission cap: sheds load immediately instead of queueing behind
# slow upstream calls if all slots are busy during an outage.
_INFLIGHT_SEMAPHORE = threading.BoundedSemaphore(_MAX_INFLIGHT_READS)

_TICKET_RE = re.compile(
    r"(?:ticket|trans(?:action)?|rcpt|receipt|check|order|ref)\s*(?:no\.?|num(?:ber)?|id|#|:)?\s*#?\s*([0-9A-Za-z-]{3,24})",
    re.IGNORECASE,
)
_OCR_LINE_AMOUNT_RE = re.compile(
    r"^(?P<label>.*?S?.*?)\s+\$?(?P<amount>-?\d{1,4}[.,]\d{2})\s*[A-Za-z]?\s*$"
)
_OCR_SUMMARY_LINE_RE = re.compile(
    r"\b(sub\s*total|subtotal|grand\s*total|total|tax|sales\s*tax|balance|amount\s*due|"
    r"amount\s*paid|change|cash|credit|debit|visa|mastercard|amex|discover|tender|"
    r"approved|auth|card|tip|gratuity|fee|bag\s*fee|deposit|crv|bottle\s*dep|"
    r"savings|you\s*saved)\b",
    re.IGNORECASE,
)
_GENERIC_VENUE_WORDS = frozenset(
    """
    the and for at in of on by to store stores market markets mart shop shops
    supermarket grocery groceries food foods fresh farmers wine wines spirits
    liquor liquors beer beers beverage beverages company co inc llc ltd corp
    center plaza square village north south east west
    """.split()
)
_NON_RETAIL_PROGRAM_RE = re.compile(
    r"\b(event|activation|seeding|guerilla|festival|sampling\s+tour)\b",
    re.IGNORECASE,
)


def _d(value: object) -> Decimal:
    if value is None or value == "":
        return _ZERO
    try:
        return Decimal(str(value)).quantize(_CENT)
    except (InvalidOperation, ValueError):
        return _ZERO


def _money_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return f"{value.quantize(_CENT):.2f}"


def _day_label(day: date | None) -> str:
    if day is None:
        return ""
    return f"{day.strftime('%b')} {day.day}, {day.year}"


def _parse_iso_day(text: str | None) -> date | None:
    raw = (text or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _venue_tokens(text: str | None) -> set[str]:
    out: set[str] = set()
    for word in re.findall(r"[a-z]+", (text or "").lower()):
        if len(word) >= 3 and word not in _GENERIC_VENUE_WORDS:
            out.add(word)
    return out


def _unreadable_payload(
    *, advisories: list[dict] | None = None, sha256: str = ""
) -> dict:
    return {
        "available": False,
        "proposedSpend": None,
        "receiptTotal": None,
        "brandProductSubtotal": None,
        "excludedNonBrandTotal": None,
        "excludedNonBrandCount": 0,
        "merchant": "",
        "storeNumber": "",
        "receiptDate": "",
        "dedupeKey": sha256,
        "advisories": advisories or [],
        "message": RECEIPT_UNREADABLE,
    }


# ─── OCR / Vision extraction ────────────────────────────────────────


def _parse_ocr_items(text: str, tokens: set[str]) -> list[dict]:
    """Best-effort itemization over plain Vision OCR text lines."""
    items: list[dict] = []
    for raw_line in (text or "").splitlines():
        line = " ".join(raw_line.strip().split())
        if not line or _OCR_SUMMARY_LINE_RE.search(line):
            continue
        m = _OCR_LINE_AMOUNT_RE.match(line)
        if not m:
            continue
        name = m.group("label").strip(" .:-#*")
        if len(name) < 2 or not any(ch.isalpha() for ch in name):
            continue
        amt = parse_signed_money(m.group("amount").replace(",", "."))
        if amt is None or amt == _ZERO:
            continue
        items.append(
            {
                "name": name[:120],
                "qty": None,
                "unitPrice": None,
                "amount": str(amt),
                "isBrand": is_brand_line(name, tokens, False),
            }
        )
    return items


_OCR_SUBTOTAL_RE = re.compile(r"\bsub\s*-?\s*total\b", re.IGNORECASE)
_OCR_GRAND_TOTAL_AMOUNT_RE = re.compile(
    r"(?<![a-z])(?<!sub\s)(?<!sub-)(?:grand\s+)?total\b"
    r"(?!\s*(?:savings?|saved?|tax|items?|qty|units?|points?|rewards?|disc(?:ount)?s?|number\s+of))"
    r"\s*[:#]?\s*\$?\s*(\d{1,5}(?:,\d{3})*[.,]\d{2})",
    re.IGNORECASE,
)
_OCR_PREFIXED_ID_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "auth",
        re.compile(
            r"\b(?:auth(?:orization)?|appr(?:oval)?)\s*(?:code|no\.?|num(?:ber)?|id|#|:)\s*#?\s*([0-9A-Za-z]{4,12})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "tran",
        re.compile(
            r"\b(?:tran(?:saction)?|trxn)\s*(?:no\.?|num(?:ber)?|id|#|:)\s*#?\s*([0-9A-Za-z-]{4,24})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "invoice",
        re.compile(
            r"\b(?:invoice|inv|ticket|rcpt|receipt|order|check)\s*(?:no\.?|num(?:ber)?|id|#|:)\s*#?\s*([0-9A-Za-z-]{4,24})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "stan",
        re.compile(r"\bstan\s*(?:no\.?|#|:)\s*#?\s*([0-9A-Za-z]{4,16})\b", re.IGNORECASE),
    ),
)
_OCR_BOUNDARY_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bwelcome\s+to\b", re.IGNORECASE),
    re.compile(r"\bthank\s+you\b", re.IGNORECASE),
    re.compile(r"\bcustomer\s+copy\b", re.IGNORECASE),
    re.compile(r"\bsale\s+receipt\b", re.IGNORECASE),
)
_OCR_TIME_RE = re.compile(r"\b(\d{1,2}:\d{2})(?::\d{2})?\s*(?:am|pm)?\b", re.IGNORECASE)


def estimate_ocr_receipt_count(text: str | None) -> int:
    """Conservative heuristic counting separate paper receipts in plain OCR text.

    Requires corroborated multi-receipt evidence (two independent signals) so
    a single receipt with multiple tax/savings/tender lines never false-positives.
    """
    raw = (text or "").strip()
    if not raw:
        return 1

    # 1. Distinct printed totals (excluding Subtotal / Total Savings / Total Tax / Total Items).
    distinct_totals: set[Decimal] = set()
    for match in _OCR_GRAND_TOTAL_AMOUNT_RE.finditer(raw):
        amt = parse_total(match.group(1).replace(",", ""))
        if amt is not None and amt > _ZERO:
            distinct_totals.add(amt.quantize(_CENT))
    total_count = len(distinct_totals)

    # 2. Repeated Subtotal markers.
    subtotal_count = len(_OCR_SUBTOTAL_RE.findall(raw))

    # 3. Same-prefix distinct transaction/invoice/auth/STAN identifiers.
    max_prefixed_ids = 0
    for _family, pattern in _OCR_PREFIXED_ID_PATTERNS:
        vals = {
            re.sub(r"[^0-9A-Z]", "", m.group(1).upper())
            for m in pattern.finditer(raw)
        }
        vals.discard("")
        if len(vals) > max_prefixed_ids:
            max_prefixed_ids = len(vals)

    # 4. Repeated receipt boundary headers/footers (WELCOME TO, THANK YOU, CUSTOMER COPY, SALE RECEIPT).
    max_boundary = max((len(p.findall(raw)) for p in _OCR_BOUNDARY_MARKERS), default=0)

    # 5. Distinct HH:MM timestamps (e.g. 11:41 AM and 11:43 AM on two sequential tickets).
    distinct_minutes = {m.group(1) for m in _OCR_TIME_RE.finditer(raw)}
    time_count = len(distinct_minutes)

    if max_prefixed_ids >= 2 and (
        total_count >= 2 or subtotal_count >= 2 or max_boundary >= 2 or time_count >= 2
    ):
        return max(2, min(max(max_prefixed_ids, total_count, subtotal_count), 10))
    if subtotal_count >= 2 and total_count >= 2:
        return max(2, min(max(subtotal_count, total_count), 10))
    if total_count >= 2 and max_boundary >= 2:
        return max(2, min(max(total_count, max_boundary), 10))
    return 1


def _reading_from_ocr_fallback(ocr: OcrResult, tokens: set[str]) -> dict | None:
    """Convert :class:`receipts.ocr.OcrResult` into the same dict shape as
    :mod:`recaps.receipt_reader`."""
    if not ocr.ok or not ocr.text.strip():
        return None
    ocr_receipt_count = estimate_ocr_receipt_count(ocr.text)
    total = parse_total(str(ocr.amount)) if ocr.amount is not None else None
    if total is None:
        if ocr_receipt_count >= 2:
            return {
                "status": "unreadable",
                "total": None,
                "merchant": (ocr.store or "").strip()[:120],
                "store_number": "",
                "receipt_date": ocr.purchase_date.isoformat() if ocr.purchase_date else "",
                "address": "",
                "city": "",
                "state_code": "",
                "ticket_number": "",
                "purchase_time": "",
                "line_items": [],
                "subtotal": None,
                "fees": None,
                "tax": None,
                "fingerprint": "",
                "ticket_key": "",
                "loose_key": "",
                "receipt_count": ocr_receipt_count,
            }
        return None
    merchant = (ocr.store or "").strip()[:120]
    chain_name, chain_num = chain_in_text(merchant)
    if not chain_name:
        for line in ocr.text.splitlines()[:6]:
            c_name, c_num = chain_in_text(line)
            if c_name:
                merchant = merchant or c_name
                chain_num = chain_num or c_num
                break
    store_number = chain_num or ""
    if not store_number:
        store_match = re.search(
            r"(?:\bstore\s*(?:no\.?|num(?:ber)?|#)?|#)\s*0*(\d{1,5})\b",
            ocr.text,
            re.IGNORECASE,
        )
        if store_match:
            store_number = parse_store_number(store_match.group(1))
    ticket = ""
    ticket_match = _TICKET_RE.search(ocr.text)
    if ticket_match:
        ticket = normalize_ticket(ticket_match.group(1))
    receipt_date = ocr.purchase_date.isoformat() if ocr.purchase_date else ""
    line_items = _parse_ocr_items(ocr.text, tokens)
    keys = receipt_keys(
        store_number=store_number,
        merchant=merchant,
        ticket=ticket,
        receipt_date=receipt_date,
        total=total,
    )
    return {
        "status": "read",
        "total": total,
        "merchant": merchant,
        "store_number": store_number,
        "receipt_date": receipt_date,
        "address": "",
        "city": "",
        "state_code": "",
        "ticket_number": ticket,
        "purchase_time": "",
        "line_items": line_items,
        "subtotal": None,
        "fees": None,
        "tax": None,
        "receipt_count": ocr_receipt_count,
        **keys,
    }


def _run_ocr_with_timeout(image_bytes: bytes, *, timeout: float) -> OcrResult:
    try:
        return run_ocr(image_bytes, timeout=timeout, prefer_openai=False)
    except TypeError:
        try:
            return run_ocr(image_bytes, timeout=timeout)
        except TypeError:
            return run_ocr(image_bytes)


def _ask_vision_or_ocr(
    image_bytes: bytes,
    *,
    content_type: str,
    brand_hint: str,
    tokens: set[str],
    deadline: float,
) -> dict | None:
    """Try structured vision reader first; fall back to ``receipts.ocr.run_ocr``
    only while time remains inside ``deadline``."""
    remaining = deadline - time.monotonic()
    if remaining <= _MIN_REMAINING_SECONDS:
        return None

    user_prompt = RECEIPT_USER_V3
    if brand_hint:
        user_prompt += "\nThe brand and its products: " + brand_hint[:600]
    parsed = None
    try:
        parsed = generate_vision_json(
            RECEIPT_SYSTEM_V3,
            user_prompt,
            image_bytes=image_bytes,
            content_type=content_type,
            schema=_RECEIPT_SCHEMA_V3,
            max_tokens=_MODEL_MAX_TOKENS,
            small=bool(getattr(settings, "RECEIPT_READER_USE_SMALL_MODEL", False)),
            detail="high",
            reasoning_effort="low",
            timeout=min(_MODEL_REQUEST_TIMEOUT, remaining),
            deadline=deadline,
        )
    except AiUnavailable:
        parsed = None
    except Exception:  # noqa: BLE001
        logger.info(
            "checkin receipt vision call failed; trying OCR fallback", exc_info=True
        )
        parsed = None

    if isinstance(parsed, dict):
        scrubbed = scrub_card_numbers(parsed)
        if scrubbed.get("isReceipt") is not True:
            return {"status": "not_a_receipt"}
        base = interpret_reading(scrubbed)
        detail = interpret_detail(scrubbed, tokens)
        merged = {**base, **detail}
        # Even if the total was cut off, merchant/date/ticket or a multi-receipt
        # detection can still power pre-submit advisories and blockers.
        if (
            merged.get("status") == "read"
            or merged.get("merchant")
            or merged.get("receipt_date")
            or merged.get("ticket_number")
            or int(merged.get("receipt_count") or 1) >= 2
        ):
            return merged

    remaining = deadline - time.monotonic()
    if remaining <= _MIN_REMAINING_SECONDS:
        return None
    ocr = _run_ocr_with_timeout(image_bytes, timeout=remaining)
    return _reading_from_ocr_fallback(ocr, tokens)


def _reading_cache_key(
    image_sha256: str, tenant_id: int | None, tokens: set[str]
) -> str:
    tok_part = ",".join(sorted(tokens))
    digest = hashlib.sha256(
        f"{image_sha256}|{tenant_id or 0}|{tok_part}".encode("utf-8")
    ).hexdigest()
    return f"checkin-receipt-read:{digest}"


def _verdict_blob_key(scope: str, blob_name: str) -> str:
    clean = (blob_name or "").strip()
    if not scope or not clean:
        return ""
    digest = hashlib.sha256(f"{scope}|{clean}".encode("utf-8")).hexdigest()
    return f"checkin-receipt-verdict:blob:{digest}"


def _verdict_sha_key(scope: str, sha256: str) -> str:
    clean = normalize_content_sha256(sha256)
    if not scope or not clean:
        return ""
    return f"checkin-receipt-verdict:sha:{scope}:{clean}"


def _verdict_scopes(event_id: int | None, user_id: int | None = None) -> list[str]:
    scopes: list[str] = []
    if event_id:
        scopes.append(f"e:{event_id}")
    if user_id:
        scopes.append(f"u:{user_id}")
    return scopes


def _scoped_receipt_blob(
    event, blob_name: str | None, *, allow_any_recap_blob: bool = False
) -> str:
    clean = (blob_name or "").strip().lstrip("/")
    if not clean or ".." in clean:
        return ""
    event_uuid = getattr(event, "uuid", None)
    if event_uuid:
        prefix = f"recap_files/checkin/{event_uuid}/"
        if clean.startswith(prefix):
            return clean
    if allow_any_recap_blob and clean.startswith("recap_files/"):
        return clean
    return ""


def record_receipt_count_verdict(
    *,
    event_id: int | None = None,
    user_id: int | None = None,
    blob_name: str = "",
    sha256: str = "",
    receipt_count: int = 1,
) -> None:
    """Persist a 24-hour receipt-count verdict keyed by both blobName and SHA-256
    so draft reloads, rapid submits, and server-side submit validation stay in sync."""
    scopes = _verdict_scopes(event_id, user_id)
    if not scopes:
        return
    try:
        count = max(1, min(int(receipt_count), 20))
    except (TypeError, ValueError):
        return
    for scope in scopes:
        for key in (
            _verdict_blob_key(scope, blob_name),
            _verdict_sha_key(scope, sha256),
        ):
            if not key:
                continue
            try:
                cache.set(key, count, timeout=VERDICT_CACHE_SECONDS)
            except Exception:  # noqa: BLE001
                pass


def lookup_receipt_count_verdict(
    *,
    event_id: int | None = None,
    user_id: int | None = None,
    blob_name: str = "",
    sha256: str = "",
) -> int | None:
    """Return cached receipt count (>= 1) for this photo if known, else None.
    When both blobName and SHA-256 (or event/user scopes) are cached, the higher
    count wins so a multi-receipt flag can never be shadowed."""
    scopes = _verdict_scopes(event_id, user_id)
    if not scopes:
        return None
    found: int | None = None
    for scope in scopes:
        for key in (
            _verdict_blob_key(scope, blob_name),
            _verdict_sha_key(scope, sha256),
        ):
            if not key:
                continue
            try:
                val = cache.get(key)
            except Exception:  # noqa: BLE001
                val = None
            if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                found = val if found is None else max(found, val)
    return found


def _download_blob_bytes(blob_name: str) -> bytes | None:
    """Download uploaded check-in photo bytes from GCS, failing open to None."""
    if not blob_name or not getattr(settings, "GS_BUCKET_NAME", ""):
        return None
    try:
        from utils.gcs import download_blob_bytes

        return download_blob_bytes(blob_name)
    except Exception:  # noqa: BLE001
        logger.debug("checkin submit receipt download skipped blob=%s", blob_name, exc_info=True)
        return None


def _detect_image_content_type(image_bytes: bytes, blob_name: str = "") -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    low = (blob_name or "").lower()
    if low.endswith(".png"):
        return "image/png"
    if low.endswith(".webp"):
        return "image/webp"
    return "image/jpeg"


def check_receipt_image_count(
    image_bytes: bytes,
    *,
    content_type: str = "image/jpeg",
    deadline: float,
) -> int | None:
    """Fast low-detail receipt count check for uncached receipt blobs on submit.

    Returns an integer count (>= 1) when determinable, or None on timeout/outage
    so legitimate submissions fail open instead of stranding a BA.
    """
    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES * 3:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= _MIN_REMAINING_SECONDS:
        return None
    prepared = downscale_image_bytes(image_bytes, max_dim=_FAST_COUNT_MAX_DIM) or image_bytes
    effective_ct = "image/jpeg" if prepared is not image_bytes else content_type
    parsed = None
    try:
        parsed = generate_vision_json(
            _FAST_COUNT_SYSTEM,
            _FAST_COUNT_USER,
            image_bytes=prepared,
            content_type=effective_ct,
            schema=_FAST_COUNT_SCHEMA,
            max_tokens=80,
            small=True,
            detail="low",
            timeout=min(_FAST_COUNT_TIMEOUT, remaining),
            deadline=deadline,
        )
    except AiUnavailable:
        parsed = None
    except Exception:  # noqa: BLE001
        logger.info("fast receipt count vision failed; trying OCR heuristic", exc_info=True)
        parsed = None

    if isinstance(parsed, dict):
        if parsed.get("isReceipt") is False:
            return 1
        raw = parsed.get("receiptCount")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return max(1, min(raw, 20))
        try:
            return max(1, min(int(raw), 20))
        except (TypeError, ValueError):
            pass

    remaining = deadline - time.monotonic()
    if remaining <= _MIN_REMAINING_SECONDS:
        return None
    ocr = _run_ocr_with_timeout(prepared, timeout=remaining)
    if ocr.ok and ocr.text.strip():
        return estimate_ocr_receipt_count(ocr.text)
    return None


def find_multiple_receipt_blobs(
    *,
    event,
    file_entries: list[dict],
    user_id: int | None = None,
    budget_seconds: float = SUBMIT_RECEIPT_CHECK_BUDGET_SECONDS,
    max_uncached: int = SUBMIT_RECEIPT_CHECK_MAX_UNCACHED,
) -> list[str]:
    """Server-side guard for ``public_checkin_recap`` and logged-in
    ``createCustomRecap`` / ``updateCustomRecap``.

    1. Checks the 24h verdict cache (blobName + SHA-256) for EVERY attached file
       in O(1) — catches flagged photos even after refresh, offline queue, or
       bucket moves with zero added latency.
    2. For uncached receipt-bucket photos (e.g. BA tapped Submit before
       ``/receipt-read`` finished, or bypassed it), downloads the blob from GCS
       and runs :func:`check_receipt_image_count` within ``budget_seconds``.
       Fails open if GCS/AI/OCR are unreachable.
    """
    event_id = getattr(event, "id", None)
    if (not event_id and not user_id) or not file_entries:
        return []

    blocked: list[str] = []
    uncached_receipts: list[dict] = []
    seen_blobs: set[str] = set()

    for entry in file_entries:
        blob_name = str(entry.get("blob_name") or "").strip()
        if not blob_name or blob_name in seen_blobs:
            continue
        seen_blobs.add(blob_name)
        sha = normalize_content_sha256(entry.get("sha256") or "")
        verdict = lookup_receipt_count_verdict(
            event_id=event_id, user_id=user_id, blob_name=blob_name, sha256=sha
        )
        if verdict is not None:
            if verdict >= 2:
                blocked.append(blob_name)
            continue
        if entry.get("is_receipt"):
            uncached_receipts.append({"blob_name": blob_name, "sha256": sha})

    if not uncached_receipts:
        return blocked

    to_check = uncached_receipts[: max(0, int(max_uncached))]
    if not to_check:
        return blocked

    deadline = time.monotonic() + max(0.1, float(budget_seconds))

    def _check_one(entry: dict) -> tuple[str, bool]:
        blob_name = entry["blob_name"]
        client_sha = entry["sha256"]
        if time.monotonic() >= deadline - _MIN_REMAINING_SECONDS:
            return blob_name, False
        raw = _download_blob_bytes(blob_name)
        if not raw:
            return blob_name, False
        blob_sha = hashlib.sha256(raw).hexdigest()
        # Re-check cache against true downloaded bytes SHA (catches a prior
        # /receipt-read that ran before blobName was sent).
        verdict = lookup_receipt_count_verdict(
            event_id=event_id, user_id=user_id, blob_name=blob_name, sha256=blob_sha
        )
        if verdict is None:
            verdict = check_receipt_image_count(
                raw,
                content_type=_detect_image_content_type(raw, blob_name),
                deadline=deadline,
            )
            if verdict is not None:
                record_receipt_count_verdict(
                    event_id=event_id,
                    user_id=user_id,
                    blob_name=blob_name,
                    sha256=blob_sha,
                    receipt_count=verdict,
                )
                if client_sha and client_sha != blob_sha:
                    record_receipt_count_verdict(
                        event_id=event_id,
                        user_id=user_id,
                        blob_name=blob_name,
                        sha256=client_sha,
                        receipt_count=verdict,
                    )
        else:
            # Bind the blobName key too so future retries hit immediately.
            record_receipt_count_verdict(
                event_id=event_id,
                user_id=user_id,
                blob_name=blob_name,
                sha256=blob_sha,
                receipt_count=verdict,
            )
        return blob_name, bool(verdict is not None and verdict >= 2)

    pool = ThreadPoolExecutor(max_workers=min(4, len(to_check)))
    try:
        futures = [
            (entry["blob_name"], pool.submit(_check_one, entry))
            for entry in to_check
        ]
        remaining = max(0.05, deadline - time.monotonic())
        cf_wait([fut for _, fut in futures], timeout=remaining)
        for blob_name, fut in futures:
            if not fut.done():
                fut.cancel()
                continue
            try:
                _bn, is_multi = fut.result(timeout=0)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "checkin submit receipt check worker failed blob=%s",
                    blob_name,
                    exc_info=True,
                )
                continue
            if is_multi:
                blocked.append(blob_name)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return blocked


def _extract_reading(
    image_bytes: bytes,
    *,
    image_sha256: str,
    content_type: str,
    tenant_id: int | None,
) -> dict | None:
    hint, tokens = ("", set())
    if tenant_id:
        try:
            hint, tokens = brand_hint_for_tenant(tenant_id)
        except Exception:  # noqa: BLE001
            hint, tokens = ("", set())

    key = _reading_cache_key(image_sha256, tenant_id, tokens)
    try:
        cached = cache.get(key)
    except Exception:  # noqa: BLE001
        cached = None
    if isinstance(cached, dict):
        return cached

    if not _INFLIGHT_SEMAPHORE.acquire(blocking=False):
        return None

    prepared = downscale_image_bytes(image_bytes, max_dim=READ_MAX_DIM) or image_bytes
    effective_ct = (
        "image/jpeg"
        if prepared is not image_bytes or prepared.startswith(b"\xff\xd8\xff")
        else content_type
    )
    deadline = time.monotonic() + MODEL_DEADLINE_SECONDS
    box: dict[str, dict | None] = {"reading": None}
    done = threading.Event()

    def _worker() -> None:
        try:
            box["reading"] = _ask_vision_or_ocr(
                prepared,
                content_type=effective_ct,
                brand_hint=hint,
                tokens=tokens,
                deadline=deadline,
            )
        except Exception:  # noqa: BLE001 — deadline or runtime error degrades cleanly
            box["reading"] = None
        finally:
            done.set()
            _INFLIGHT_SEMAPHORE.release()

    try:
        worker = threading.Thread(
            target=_worker, name="checkin-receipt-ocr", daemon=True
        )
        worker.start()
    except Exception:  # noqa: BLE001
        _INFLIGHT_SEMAPHORE.release()
        return None

    if not done.wait(timeout=max(0.01, deadline - time.monotonic())):
        return None
    reading = box["reading"]
    if isinstance(reading, dict):
        try:
            cache.set(key, reading, timeout=RESULT_CACHE_SECONDS)
        except Exception:  # noqa: BLE001
            pass
    return reading


# ─── Spend proposal from recaps.receipt_spend ───────────────────────


def propose_brand_spend(reading: dict) -> dict:
    """Use :func:`recaps.receipt_spend.summarize_receipt` to split brand spend
    from non-brand items and compute the proposed dollar figure."""
    line_items = reading.get("line_items") or []
    row = SimpleNamespace(
        id=0,
        custom_recap_file_id=0,
        custom_recap_file=SimpleNamespace(custom_recap_id=0, created_at=None),
        status=reading.get("status") or "unreadable",
        total=reading.get("total"),
        line_items=line_items,
        fees=reading.get("fees"),
        tax=reading.get("tax"),
        ticket_number=reading.get("ticket_number") or "",
        receipt_date=reading.get("receipt_date") or "",
        purchase_time=reading.get("purchase_time") or "",
        merchant=reading.get("merchant") or "",
        store_number=reading.get("store_number") or "",
        city=reading.get("city") or "",
    )
    summary = summarize_receipt([row])
    total: Decimal | None = summary.get("total")
    if not summary.get("counted") or total is None or total <= _ZERO:
        return {
            "proposed_spend": None,
            "receipt_total": total if total is not None and total > _ZERO else None,
            "brand_product": _ZERO,
            "excluded_non_brand_total": _ZERO,
            "excluded_non_brand_count": 0,
        }

    receipt_total = total.quantize(_CENT)
    brand_product: Decimal = summary["product"]
    # Net signed non-brand total from summarize_receipt includes negative
    # coupons/discounts/refunds on non-brand items (e.g. $5 item + -$2 coupon = $3).
    net_other: Decimal = summary["other"].quantize(_CENT)
    positive_non_brand_lines = [
        item
        for item in line_items
        if isinstance(item, dict)
        and not item.get("isBrand")
        and _d(item.get("amount")) > _ZERO
    ]

    # Exclude non-brand items when the receipt itemizes BOTH brand product(s)
    # and a positive net non-brand amount, so supply-only receipts (ice/cups)
    # or unitemized store codes still propose the receipt total rather than $0.00.
    if brand_product > _ZERO and _ZERO < net_other < receipt_total:
        proposed = (receipt_total - net_other).quantize(_CENT)
        return {
            "proposed_spend": proposed if proposed > _ZERO else None,
            "receipt_total": receipt_total,
            "brand_product": brand_product,
            "excluded_non_brand_total": net_other,
            "excluded_non_brand_count": max(1, len(positive_non_brand_lines)),
        }

    return {
        "proposed_spend": receipt_total,
        "receipt_total": receipt_total,
        "brand_product": brand_product,
        "excluded_non_brand_total": _ZERO,
        "excluded_non_brand_count": 0,
    }


# ─── Pre-submit advisory checks ─────────────────────────────────────


def _shift_date_for(event) -> date | None:
    cal = checkin_web.event_calendar_date(event)
    if cal is not None:
        return cal
    start = getattr(event, "start_time", None)
    if isinstance(start, datetime):
        if start.tzinfo is not None:
            return start.astimezone(dt_timezone.utc).date()
        return start.date()
    return None


def _store_display(name: str, store_number: str = "") -> str:
    clean = (name or "").strip() or "Store"
    num = (store_number or "").strip().lstrip("#").lstrip("0")
    if num and not re.search(rf"#\s*0*{re.escape(num)}\b", clean):
        return f"{clean} #{num}"
    return clean


def check_store_mismatch(
    reading: dict,
    *,
    event,
    store_name_override: str = "",
    store_number_override: str = "",
) -> dict | None:
    """Compare receipt merchant / store # against the shift's venue."""
    merchant = (reading.get("merchant") or "").strip()
    r_num = parse_store_number(reading.get("store_number"))
    if not merchant and not r_num:
        return None

    tenant = getattr(event, "tenant", None)
    tenant_id = getattr(event, "tenant_id", None)
    if (
        tenant is not None
        and checkin_web.tenant_location_mode(tenant) == "market"
        and not (store_name_override or "").strip()
    ):
        return None

    r_address = (reading.get("address") or "").strip()
    req = getattr(event, "request", None)
    s_address = (
        getattr(event, "address", None)
        or getattr(req, "address", None)
        or getattr(req, "retailer_address", None)
        or ""
    ).strip()
    if same_street_address(r_address, s_address):
        return None

    retailers: list[tuple[int, str]] = []
    if tenant_id:
        retailers = list(
            Retailer.objects.filter(tenant_id=tenant_id)
            .exclude(name="")
            .order_by("id")
            .values_list("id", "name")[:500]
        )
    index = ChainIndex.for_tenant(tenant_id, retailers)

    r_chain, r_num_in_merchant = chain_in_text(merchant, index)
    if not r_chain and merchant:
        r_chain = index.canonical(merchant)
    r_num = r_num or r_num_in_merchant

    prefill = (
        checkin_web.store_identity_prefill(event)
        if event is not None
        else {"name": "", "number": ""}
    )
    event_retailer = getattr(getattr(event, "retailer", None), "name", "") or ""
    req_retailer = (
        getattr(getattr(req, "retailer", None), "name", "")
        or getattr(req, "retailer_name", "")
        or ""
    )
    event_name = (getattr(event, "name", "") or "").strip()
    typed_override = (store_name_override or "").strip()
    shift_store_name = (
        typed_override
        or event_retailer.strip()
        or req_retailer.strip()
        or (prefill.get("name") or "").strip()
        or title_store_text(event_name)
    )
    s_chain, s_num_in_name = chain_in_text(shift_store_name, index)
    if not (event_retailer or req_retailer) and is_house_number(
        s_num_in_name, shift_store_name, s_address
    ):
        s_num_in_name = ""
    if not s_chain and shift_store_name:
        s_chain = index.canonical(shift_store_name)
    if (not s_chain or not s_num_in_name) and event_name:
        e_chain, e_num = chain_in_text(event_name, index, builtin_only=True)
        if not s_chain:
            s_chain = e_chain
        if not s_num_in_name and (not s_chain or e_chain == s_chain):
            s_num_in_name = "" if is_house_number(e_num, event_name, s_address) else e_num

    s_num = (
        parse_store_number(store_number_override)
        or parse_store_number(prefill.get("number"))
        or s_num_in_name
    )

    etype_name = (getattr(getattr(event, "event_type", None), "name", "") or "").strip()
    non_retail_program = bool(_NON_RETAIL_PROGRAM_RE.search(etype_name))

    receipt_label = _store_display(r_chain or merchant, r_num)
    shift_label = _store_display(s_chain or shift_store_name or event_name, s_num)

    # 1. Both sides name known chains and they differ (e.g. Target vs Sprouts).
    if r_chain and s_chain and r_chain.casefold() != s_chain.casefold():
        return {
            "kind": "store_mismatch",
            "message": (
                f"This receipt says {receipt_label} — make sure it's from your "
                f"{shift_label} shift."
            ),
            "receiptStore": receipt_label,
            "shiftStore": shift_label,
        }

    # The receipt's street is on the shift, after the store's name or in the title.
    s_state = parse_address_geo(s_address).state_code or getattr(
        getattr(event, "state", None), "code", ""
    )
    r_state = printed_state(reading.get("state_code"), r_address)
    if not (r_state and s_state and r_state != s_state) and street_in_text(
        r_address, s_address, event_name
    ):
        return None

    # 2. Both sides carry a store # (without conflicting chains) and the # differs.
    if r_num and s_num and r_num != s_num:
        return {
            "kind": "store_mismatch",
            "message": (
                f"This receipt says {receipt_label} — make sure it's from your "
                f"{shift_label} shift."
            ),
            "receiptStore": receipt_label,
            "shiftStore": shift_label,
        }

    # 3. One side is a known retail chain (or BA explicitly typed the store name)
    # and the other side is a legible store name with zero shared venue words.
    # Skip non-retail event activations when no chain/typed store is on the shift
    # (buying ice at Target for a festival is normal).
    if non_retail_program and not s_chain and not typed_override:
        return None
    if not shift_store_name or not merchant:
        return None
    if r_chain or s_chain or typed_override:
        r_tokens = _venue_tokens(r_chain or merchant)
        s_tokens = _venue_tokens(s_chain or shift_store_name)
        if r_tokens and s_tokens and not (r_tokens & s_tokens):
            r_compact = re.sub(r"[^a-z0-9]", "", (r_chain or merchant).lower())
            s_compact = re.sub(r"[^a-z0-9]", "", (s_chain or shift_store_name).lower())
            if r_compact not in s_compact and s_compact not in r_compact:
                return {
                    "kind": "store_mismatch",
                    "message": (
                        f"This receipt says {receipt_label} — make sure it's from your "
                        f"{shift_label} shift."
                    ),
                    "receiptStore": receipt_label,
                    "shiftStore": shift_label,
                }
    return None


def check_date_mismatch(reading: dict, *, event) -> dict | None:
    """Compare printed receipt date against the shift's calendar date."""
    receipt_day = _parse_iso_day(reading.get("receipt_date"))
    shift_day = _shift_date_for(event)
    if receipt_day is None or shift_day is None or receipt_day == shift_day:
        return None
    return {
        "kind": "date_mismatch",
        "message": (
            f"This receipt is dated {_day_label(receipt_day)} — make sure it's from "
            f"your {_day_label(shift_day)} shift."
        ),
        "receiptDate": receipt_day.isoformat(),
        "shiftDate": shift_day.isoformat(),
    }


def check_multiple_receipts(reading: dict) -> dict | None:
    """Several paper receipts in one photo: only one of them gets read, so ask
    for one photo per receipt."""
    try:
        count = int((reading or {}).get("receipt_count") or 1)
    except (TypeError, ValueError):
        count = 1
    if count < 2:
        return None
    return {
        "kind": "multiple_receipts",
        "message": (
            f"This photo shows {count} receipts. Spark can only read one per "
            "photo — remove this shot and upload a separate photo for each receipt."
        ),
        "receiptCount": count,
    }


def _own_shift_recap_ids(event, ambassador) -> tuple[set[int], set[int]]:
    """``(custom_recap_ids, legacy_recap_ids)`` already attached to this BA's
    current shift (plus co-activation slices), so re-uploads never self-flag."""
    event_id = getattr(event, "id", None)
    amb_id = getattr(ambassador, "id", None)
    if not event_id:
        return set(), set()

    custom_qs = CustomRecap.objects.filter(event_id=event_id)
    legacy_qs = Recap.objects.filter(event_id=event_id)
    if amb_id:
        custom_qs = custom_qs.filter(ambassador_id=amb_id)
        legacy_qs = legacy_qs.filter(ambassador_id=amb_id)

    custom_ids: set[int] = set()
    for recap in custom_qs[:20]:
        try:
            custom_ids |= _family_ids(recap)
        except Exception:  # noqa: BLE001
            custom_ids.add(recap.id)
    legacy_ids = set(legacy_qs.values_list("id", flat=True)[:20])
    return custom_ids, legacy_ids


def check_duplicate_receipt(
    reading: dict | None,
    *,
    digests: set[str],
    event,
    ambassador,
) -> dict | None:
    """Check SHA-256 file hashes and OCR receipt keys against prior submissions."""
    own_custom_ids, own_legacy_ids = _own_shift_recap_ids(event, ambassador)
    clean_digests = {d for d in (normalize_content_sha256(x) for x in digests) if d}

    # 1. Exact SHA-256 match against prior custom recaps, legacy recaps, or consumer receipts.
    if clean_digests:
        prior_custom = (
            CustomRecapFile.objects.filter(
                content_sha256__in=clean_digests,
                custom_recap__isnull=False,
            )
            .exclude(custom_recap_id__in=own_custom_ids)
            .select_related("custom_recap__event")
            .order_by("created_at", "id")
            .first()
        )
        if prior_custom is not None:
            prior_day = _shift_date_for(
                getattr(prior_custom.custom_recap, "event", None)
            )
            when = f" ({_day_label(prior_day)})" if prior_day else ""
            return {
                "kind": "duplicate_receipt",
                "message": (
                    f"This receipt photo matches one already submitted on another recap{when} "
                    "— make sure it wasn't uploaded twice."
                ),
                "matchedOn": "sha256",
            }

        prior_legacy = (
            RecapFile.objects.filter(
                content_sha256__in=clean_digests,
                recap__isnull=False,
            )
            .exclude(recap_id__in=own_legacy_ids)
            .select_related("recap__event")
            .order_by("created_at", "id")
            .first()
        )
        if prior_legacy is not None:
            prior_day = _shift_date_for(getattr(prior_legacy.recap, "event", None))
            when = f" ({_day_label(prior_day)})" if prior_day else ""
            return {
                "kind": "duplicate_receipt",
                "message": (
                    f"This receipt photo matches one already submitted on another recap{when} "
                    "— make sure it wasn't uploaded twice."
                ),
                "matchedOn": "sha256",
            }

        prior_consumer = (
            ConsumerReceipt.objects.filter(image_sha256__in=clean_digests)
            .order_by("submitted_at", "id")
            .first()
        )
        if prior_consumer is not None:
            return {
                "kind": "duplicate_receipt",
                "message": (
                    "This receipt photo matches an earlier submission "
                    "— make sure it wasn't uploaded twice."
                ),
                "matchedOn": "sha256",
            }

    # 2. OCR duplicate keys (fingerprint / ticket_key / loose_key) against ReceiptReading.
    if isinstance(reading, dict):
        keys_q = Q()
        has_key = False
        for field in ("fingerprint", "ticket_key", "loose_key"):
            val = (reading.get(field) or "").strip()
            if val:
                keys_q |= Q(**{field: val})
                has_key = True
        if has_key:
            twin = (
                ReceiptReading.objects.filter(
                    keys_q,
                    custom_recap_file__custom_recap__isnull=False,
                )
                .exclude(custom_recap_file__custom_recap_id__in=own_custom_ids)
                .select_related("custom_recap_file__custom_recap__event")
                .order_by("custom_recap_file__created_at", "custom_recap_file_id")
                .first()
            )
            if twin is not None:
                other_recap = twin.custom_recap_file.custom_recap
                prior_day = _shift_date_for(getattr(other_recap, "event", None))
                when = f" ({_day_label(prior_day)})" if prior_day else ""
                return {
                    "kind": "duplicate_receipt",
                    "message": (
                        f"This receipt matches a ticket already submitted on another recap{when} "
                        "— make sure it's from this shift."
                    ),
                    "matchedOn": "ocr_key",
                }
    return None


# ─── Public entry point ─────────────────────────────────────────────


def read_checkin_receipt(
    image_bytes: bytes,
    *,
    content_type: str = "image/jpeg",
    event,
    ambassador=None,
    client_sha256: str = "",
    blob_name: str = "",
    allow_any_recap_blob: bool = False,
    user_id: int | None = None,
    store_name: str = "",
    store_number: str = "",
) -> dict:
    """Read one check-in receipt photo, propose brand spend, and build advisories.

    Never raises: any error returns a clean ``available: False`` payload so the
    check-in recap form keeps working offline or without AI/OCR credentials.
    """
    try:
        clean_client_sha = normalize_content_sha256(client_sha256)
        scoped_blob = _scoped_receipt_blob(
            event, blob_name, allow_any_recap_blob=allow_any_recap_blob
        )
        event_id = getattr(event, "id", None)
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            dup = (
                check_duplicate_receipt(
                    None, digests={clean_client_sha}, event=event, ambassador=ambassador
                )
                if clean_client_sha
                else None
            )
            return _unreadable_payload(
                advisories=[dup] if dup else [],
                sha256=clean_client_sha,
            )
        if content_type and not content_type.lower().startswith("image/"):
            return _unreadable_payload(sha256=clean_client_sha)

        image_sha = hashlib.sha256(image_bytes).hexdigest()
        digests = {h for h in (image_sha, clean_client_sha) if h}
        tenant_id = getattr(event, "tenant_id", None)

        reading = _extract_reading(
            image_bytes,
            image_sha256=image_sha,
            content_type=content_type,
            tenant_id=tenant_id,
        )

        advisories: list[dict] = []
        dup = check_duplicate_receipt(
            reading, digests=digests, event=event, ambassador=ambassador
        )
        if dup is not None:
            advisories.append(dup)

        if not isinstance(reading, dict) or reading.get("status") == "not_a_receipt":
            if isinstance(reading, dict) and reading.get("status") == "not_a_receipt":
                for sha in digests or {""}:
                    record_receipt_count_verdict(
                        event_id=event_id,
                        user_id=user_id,
                        blob_name=scoped_blob,
                        sha256=sha,
                        receipt_count=1,
                    )
            return _unreadable_payload(advisories=advisories, sha256=image_sha)

        multi_adv = check_multiple_receipts(reading)
        try:
            verdict_count = max(1, int(reading.get("receipt_count") or 1))
        except (TypeError, ValueError):
            verdict_count = 1
        if reading.get("status") == "read" or verdict_count >= 2:
            for sha in digests or {""}:
                record_receipt_count_verdict(
                    event_id=event_id,
                    user_id=user_id,
                    blob_name=scoped_blob,
                    sha256=sha,
                    receipt_count=verdict_count,
                )
        if multi_adv is not None:
            advisories.append(multi_adv)

        store_adv = check_store_mismatch(
            reading,
            event=event,
            store_name_override=store_name,
            store_number_override=store_number,
        )
        if store_adv is not None:
            advisories.append(store_adv)

        date_adv = check_date_mismatch(reading, event=event)
        if date_adv is not None:
            advisories.append(date_adv)

        spend = propose_brand_spend(reading)
        dedupe_key = (
            reading.get("fingerprint")
            or reading.get("ticket_key")
            or reading.get("loose_key")
            or image_sha
        )
        proposed_str = _money_str(spend["proposed_spend"])
        if proposed_str is None:
            return {
                **_unreadable_payload(advisories=advisories, sha256=dedupe_key),
                "merchant": reading.get("merchant") or "",
                "storeNumber": reading.get("store_number") or "",
                "receiptDate": reading.get("receipt_date") or "",
            }

        excluded_str = (
            _money_str(spend["excluded_non_brand_total"])
            if spend["excluded_non_brand_count"] > 0
            else None
        )
        return {
            "available": True,
            "proposedSpend": proposed_str,
            "receiptTotal": _money_str(spend["receipt_total"]),
            "brandProductSubtotal": _money_str(spend["brand_product"]),
            "excludedNonBrandTotal": excluded_str,
            "excludedNonBrandCount": int(spend["excluded_non_brand_count"]),
            "merchant": reading.get("merchant") or "",
            "storeNumber": reading.get("store_number") or "",
            "receiptDate": reading.get("receipt_date") or "",
            "dedupeKey": dedupe_key,
            "advisories": advisories,
            "message": "",
        }
    except Exception:  # noqa: BLE001 — advisory; never block recap submission
        logger.exception("checkin receipt read failed")
        return _unreadable_payload()
