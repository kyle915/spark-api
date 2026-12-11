"""Best-effort OCR for consumer receipts: OpenAI structured vision primary,
with Google Cloud Vision REST as fallback.

Admin-triggered (the `runReceiptOcr` mutation) and auto-run on consumer
receipt upload pre-check. When ``OPENAI_API_KEY`` is configured and
``prefer_openai=True``, we call :func:`utils.ai_text.generate_vision_json`
with ``detail="high"`` and ``reasoning_effort="low"`` to extract merchant,
total, purchase date, and legible receipt text in one structured call. If
OpenAI is unconfigured or returns nothing usable, we fall back transparently
to Google Cloud Vision REST ``DOCUMENT_TEXT_DETECTION`` via ADC.

Everything is wrapped so a missing dependency, a disabled Vision API, or a
parse failure degrades to "no fields extracted" rather than raising — the
admin can always fall back to reading the photo manually.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils.dateparse import parse_date

logger = logging.getLogger(__name__)

_VISION_ENDPOINT = "https://vision.googleapis.com/v1/images:annotate"
_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
_MAX_TEXT = 8000

_OPENAI_OCR_SYSTEM = (
    "You read a single retail purchase receipt photo and extract structured fields. "
    "Never invent values that are not legible in the photo; use null when unreadable. "
    "Mask or omit payment card numbers. Return rawText as a concise plain-text "
    "transcription of the store header, line items, subtotal/tax/total, and date."
)

_OPENAI_OCR_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["isReceipt", "merchant", "total", "purchaseDate", "rawText"],
    "properties": {
        "isReceipt": {"type": "boolean"},
        "merchant": {"type": ["string", "null"]},
        "total": {"type": ["number", "null"]},
        "purchaseDate": {"type": ["string", "null"]},
        "rawText": {"type": "string"},
    },
}


@dataclass
class OcrResult:
    ok: bool
    reason: str = ""
    text: str = ""
    store: str = ""
    amount: Decimal | None = None
    purchase_date: date | None = None


def _vision_text(image_bytes: bytes, *, timeout: float = 25) -> str:
    """Call Vision REST and return the full recognized text (may raise)."""
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    creds, _ = google.auth.default(scopes=_SCOPES)
    session = AuthorizedSession(creds)
    payload = {
        "requests": [
            {
                "image": {
                    "content": base64.b64encode(image_bytes).decode("ascii")
                },
                "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
            }
        ]
    }
    resp = session.post(_VISION_ENDPOINT, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    responses = data.get("responses") or [{}]
    first = responses[0] if responses else {}
    if first.get("error"):
        raise RuntimeError(
            str(first["error"].get("message") or first["error"])
        )
    fta = first.get("fullTextAnnotation") or {}
    return fta.get("text", "") or ""


# A money amount like 12.34 or $1,234.56 (two decimal places required).
_AMOUNT_RE = re.compile(r"\$?\s*(\d{1,6}(?:,\d{3})*[.,]\d{2})")
_TOTAL_HINT_RE = re.compile(
    r"(grand\s+total|total|amount\s+due|balance\s+due|amount\s+paid)", re.I
)
_DATE_RES = [
    re.compile(r"\b(\d{4}-\d{2}-\d{2})\b"),
    re.compile(r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b"),
]


def _to_decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", "").replace(" ", ""))
    except (InvalidOperation, ValueError):
        return None


def _parse_amount(text: str) -> Decimal | None:
    """Most likely purchase total: prefer a "total" line, else the largest."""
    best_total: Decimal | None = None
    all_amounts: list[Decimal] = []
    for line in text.splitlines():
        line_has_total = bool(_TOTAL_HINT_RE.search(line))
        for m in _AMOUNT_RE.finditer(line):
            val = _to_decimal(m.group(1))
            if val is None:
                continue
            all_amounts.append(val)
            if line_has_total and (best_total is None or val > best_total):
                best_total = val
    if best_total is not None:
        return best_total
    return max(all_amounts) if all_amounts else None


def _parse_date(text: str) -> date | None:
    for rx in _DATE_RES:
        m = rx.search(text)
        if not m:
            continue
        raw = m.group(1)
        parsed = parse_date(raw)
        if parsed:
            return parsed
        for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                continue
    return None


def _parse_store(text: str) -> str:
    """Heuristic: the merchant name is usually the first 'wordy' line."""
    for line in text.splitlines():
        s = line.strip()
        if len(s) >= 3 and any(c.isalpha() for c in s) and not _AMOUNT_RE.fullmatch(s):
            return s[:255]
    return ""


def _detect_image_mime(image_bytes: bytes, content_type: str = "") -> str:
    clean = (content_type or "").split(";", 1)[0].strip().lower()
    if clean.startswith("image/"):
        return clean
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _openai_ocr(
    image_bytes: bytes,
    *,
    timeout: float = 25,
    content_type: str = "",
) -> OcrResult | None:
    """Try OpenAI structured vision OCR; return ``None`` to fall back to GCP Vision."""
    if not (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        return None
    from recaps.pdf import downscale_image_bytes
    from utils.ai_text import AiUnavailable, generate_vision_json

    detected_mime = _detect_image_mime(image_bytes, content_type)
    is_heic = "heic" in detected_mime or "heif" in detected_mime
    scaled_bytes = downscale_image_bytes(
        image_bytes, max_dim=1800, quality=85, force_jpeg=is_heic
    )
    send_mime = "image/jpeg" if scaled_bytes is not image_bytes else detected_mime
    try:
        parsed = generate_vision_json(
            _OPENAI_OCR_SYSTEM,
            "Read this consumer receipt photo and return merchant, total, purchaseDate (YYYY-MM-DD), and rawText.",
            image_bytes=scaled_bytes,
            content_type=send_mime,
            schema=_OPENAI_OCR_SCHEMA,
            max_tokens=900,
            detail="high",
            reasoning_effort="low",
            timeout=timeout,
        )
    except AiUnavailable:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("receipts.ocr: OpenAI vision failed, falling back: %s", exc)
        return None

    if not isinstance(parsed, dict):
        return None
    raw_text = str(parsed.get("rawText") or "").strip()[:_MAX_TEXT]
    merchant = str(parsed.get("merchant") or "").strip()[:255]
    raw_total = parsed.get("total")
    amount: Decimal | None = None
    if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool) and raw_total >= 0:
        amount = _to_decimal(f"{float(raw_total):.2f}")
    elif isinstance(raw_total, str) and raw_total.strip():
        amount = _to_decimal(raw_total.strip().lstrip("$"))

    purchase_date: date | None = None
    raw_date = str(parsed.get("purchaseDate") or "").strip()
    if raw_date:
        purchase_date = parse_date(raw_date) or _parse_date(raw_date)

    # Supplement any missing structured fields from raw_text heuristics.
    if not merchant and raw_text:
        merchant = _parse_store(raw_text)
    if amount is None and raw_text:
        amount = _parse_amount(raw_text)
    if purchase_date is None and raw_text:
        purchase_date = _parse_date(raw_text)

    if not (raw_text or merchant or amount is not None or purchase_date is not None):
        if parsed.get("isReceipt") is False:
            return OcrResult(ok=True, reason="No text recognized in the image.")
        return None

    return OcrResult(
        ok=True,
        text=raw_text,
        store=merchant,
        amount=amount,
        purchase_date=purchase_date,
    )


def run_ocr(
    image_bytes: bytes,
    *,
    timeout: float = 25,
    content_type: str = "",
    prefer_openai: bool = True,
) -> OcrResult:
    """Run OCR + parse store / amount / date. Never raises.

    Prefers OpenAI structured vision when ``prefer_openai=True`` and
    ``OPENAI_API_KEY`` is configured, falling back transparently to Google
    Cloud Vision REST when OpenAI is unavailable or unreadable.
    """
    if not image_bytes:
        return OcrResult(ok=False, reason="No image bytes.")
    if prefer_openai:
        ai_result = _openai_ocr(image_bytes, timeout=timeout, content_type=content_type)
        if ai_result is not None:
            return ai_result
    try:
        text = _vision_text(image_bytes, timeout=timeout)
    except ImportError as exc:
        logger.warning("receipts.ocr: dependency unavailable: %s", exc)
        return OcrResult(ok=False, reason="OCR dependency unavailable.")
    except Exception as exc:  # noqa: BLE001 — degrade, never crash the mutation
        logger.warning("receipts.ocr: Vision call failed: %s", exc)
        return OcrResult(
            ok=False,
            reason="OCR is unavailable (the Vision API may be disabled).",
        )
    if not text.strip():
        return OcrResult(ok=True, reason="No text recognized in the image.")
    return OcrResult(
        ok=True,
        text=text[:_MAX_TEXT],
        store=_parse_store(text),
        amount=_parse_amount(text),
        purchase_date=_parse_date(text),
    )
