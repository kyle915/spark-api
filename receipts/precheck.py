"""Automatic OCR pre-check, SKU matching, and duplicate detection for receipts.

Used on three surfaces without requiring any database schema migration:
1. Public upload endpoints (`public_campaign_submit_view` and
   `public_receipt_submit_view`) run Google Cloud Vision OCR automatically
   on the uploaded image bytes (best-effort, tight timeout, never raises)
   and check for exact-hash, OCR-fingerprint, and consumer+date+total
   duplicates before creating the `ConsumerReceipt`.
2. Admin `runReceiptOcr` mutation re-runs duplicate detection once OCR fields
   are populated so legacy unscanned receipts also surface re-photographed
   duplicates.
3. `ConsumerReceiptType` resolves `precheckStatus`, `precheckSummary`, and
   `matchedProduct` deterministically from the stored OCR columns and
   prefetched campaign / event / tenant product catalog (zero N+1 queries).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Mapping, Sequence

from django.db.models import Q
from django.utils import timezone

from receipts import models, ocr

logger = logging.getLogger(__name__)

# Filler words ignored when checking whether a campaign product description
# appears in OCR receipt text.
_STOPWORDS = frozenset(
    {
        "any",
        "pack",
        "packs",
        "pk",
        "can",
        "cans",
        "bottle",
        "bottles",
        "oz",
        "fl",
        "ml",
        "ct",
        "count",
        "buy",
        "get",
        "free",
        "one",
        "two",
        "the",
        "and",
        "or",
        "of",
        "for",
        "with",
        "from",
        "all",
        "size",
        "sizes",
        "single",
        "multi",
        "case",
        "cases",
        "product",
        "products",
        "item",
        "items",
    }
)

# Generic category words that must never trigger a single-word SKU match on
# their own (otherwise a competitor "Sparkling Water" receipt would falsely
# match "Liquid Death Sparkling Water").
_GENERIC_CATEGORY_WORDS = frozenset(
    {
        "sparkling",
        "water",
        "beer",
        "soda",
        "drink",
        "drinks",
        "beverage",
        "tea",
        "coffee",
        "juice",
        "flavor",
        "flavored",
        "original",
        "classic",
        "zero",
        "sugar",
        "light",
        "variety",
        "energy",
        "iced",
        "cold",
        "brew",
        "organic",
        "natural",
        "refreshing",
        "lime",
        "lemon",
        "berry",
        "mango",
        "peach",
        "cherry",
        "orange",
        "apple",
        "grape",
        "mint",
        "vanilla",
        "chocolate",
        "strawberry",
    }
)

_UNIT_TOKEN_RE = re.compile(r"^\d+(?:oz|fl|ml|pk|ct|pack|l)?$", re.I)
_PHRASE_SPLIT_RE = re.compile(r"[,/;\n]+|\bor\b", re.I)


@dataclass(frozen=True)
class ProductMatchResult:
    sku_matched: bool | None
    matched_product: str | None


@dataclass(frozen=True)
class PrecheckVerdict:
    status: str
    summary: str
    matched_product: str | None = None


def _norm_words(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _norm_collapsed(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _significant_tokens(phrase: str) -> list[str]:
    tokens: list[str] = []
    for tok in _norm_words(phrase).split():
        if len(tok) < 2:
            continue
        if tok in _STOPWORDS or _UNIT_TOKEN_RE.match(tok):
            continue
        tokens.append(tok)
    return tokens


def _phrase_in_ocr(
    phrase: str,
    norm_text: str,
    collapsed_text: str,
    brand_tokens: set[str],
) -> bool:
    """Return True if `phrase` clearly appears in normalized OCR text."""
    raw_collapsed = _norm_collapsed(phrase)
    if len(raw_collapsed) >= 4 and raw_collapsed in collapsed_text:
        return True

    tokens = _significant_tokens(phrase)
    if not tokens:
        return False

    cleaned_collapsed = "".join(tokens)
    if len(cleaned_collapsed) >= 4 and cleaned_collapsed in collapsed_text:
        return True

    # All significant tokens present somewhere in the receipt text.
    if len(tokens) >= 2 and all(
        (t in norm_text.split() or (len(t) >= 4 and t in collapsed_text))
        for t in tokens
    ):
        return True

    # Brand + at least one non-generic SKU word (handles store POS abbreviations
    # like "LIQ DEATH SEVERED LIME" or "LIQUID DEATH MANGO").
    if brand_tokens and any(
        (bt in norm_text or (len(bt) >= 4 and bt in collapsed_text))
        for bt in brand_tokens
    ):
        distinctive = [
            t
            for t in tokens
            if len(t) >= 4
            and t not in brand_tokens
            and t not in _GENERIC_CATEGORY_WORDS
        ]
        if distinctive and any(t in collapsed_text for t in distinctive):
            return True

    # Single highly distinctive token (len >= 5, not generic category).
    if len(tokens) == 1:
        tok = tokens[0]
        if len(tok) >= 5 and tok not in _GENERIC_CATEGORY_WORDS:
            if tok in collapsed_text:
                return True

    return False


def match_receipt_product(
    ocr_text: str,
    *,
    campaign_product: str = "",
    event_notes: str = "",
    brand_name: str = "",
    active_product_names: Sequence[str] = (),
) -> ProductMatchResult:
    """Match OCR text against campaign product, active tenant SKUs, and brand."""
    text = (ocr_text or "").strip()
    if not text:
        return ProductMatchResult(sku_matched=None, matched_product=None)

    norm_text = _norm_words(text)
    collapsed_text = _norm_collapsed(text)
    brand_clean = (brand_name or "").strip()
    brand_tokens = set(_significant_tokens(brand_clean))

    # Build ordered candidate SKU phrases (most specific first).
    sku_candidates: list[str] = []
    seen_lower: set[str] = set()

    def _add_candidate(raw: str) -> None:
        cleaned = (raw or "").strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            sku_candidates.append(cleaned)

    target_spec = (campaign_product or "").strip() or (event_notes or "").strip()
    if target_spec:
        _add_candidate(target_spec)
        for part in _PHRASE_SPLIT_RE.split(target_spec):
            _add_candidate(part)

    for prod_name in active_product_names or ():
        _add_candidate(str(prod_name or ""))

    # Prefer longer, more specific SKU names first.
    sku_candidates.sort(key=lambda s: len(s), reverse=True)

    for cand in sku_candidates:
        if _phrase_in_ocr(cand, norm_text, collapsed_text, brand_tokens):
            return ProductMatchResult(sku_matched=True, matched_product=cand)

    # Fallback: match the brand name itself (spaced or collapsed, e.g.
    # "Girl Beer" vs "GIRLBEER").
    if brand_clean:
        brand_collapsed = _norm_collapsed(brand_clean)
        brand_norm = _norm_words(brand_clean)
        if (len(brand_collapsed) >= 4 and brand_collapsed in collapsed_text) or (
            len(brand_norm) >= 3 and brand_norm in norm_text
        ):
            label = (campaign_product or "").strip() or brand_clean
            return ProductMatchResult(sku_matched=True, matched_product=label)
        # Multi-word brand where all significant words >= 3 chars appear
        # (e.g. "LIQUID ... DEATH").
        sig_brand = [t for t in _significant_tokens(brand_clean) if len(t) >= 3]
        if len(sig_brand) >= 2 and all(t in collapsed_text for t in sig_brand):
            label = (campaign_product or "").strip() or brand_clean
            return ProductMatchResult(sku_matched=True, matched_product=label)

    has_expected_target = bool(target_spec or brand_clean or sku_candidates)
    if has_expected_target and len(text) >= 20:
        return ProductMatchResult(sku_matched=False, matched_product=None)

    return ProductMatchResult(sku_matched=None, matched_product=None)


def _norm_store_key(raw: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (raw or "").lower())[:12]


def _stores_match(store_a: str | None, store_b: str | None) -> bool:
    a = _norm_store_key(store_a)
    b = _norm_store_key(store_b)
    if not a and not b:
        return True
    if not a or not b:
        return False
    if a == b:
        return True
    min_len = min(len(a), len(b))
    if min_len >= 3 and (a in b or b in a):
        return True
    if min_len >= 6 and a[:6] == b[:6]:
        return True
    return False


def detect_duplicate_receipt(
    *,
    tenant_id: int,
    campaign: models.ReceiptCampaign | None = None,
    image_sha256: str = "",
    fields: Mapping[str, Any] | None = None,
    ocr_store: str = "",
    ocr_amount: Decimal | None = None,
    ocr_date: date | None = None,
    exclude_id: int | None = None,
) -> tuple[bool, str]:
    """Detect likely duplicate submissions across hash, OCR, and consumer keys.

    Flags (never auto-rejects) non-rejected matches within the campaign (or
    tenant when there is no campaign). Catches:
    1. Exact uploaded image SHA-256 match.
    2. Re-photographed physical receipt (same OCR store + amount + date).
    3. Same consumer (email, PayPal handle, or phone) + same amount + date.
    """
    qs = models.ConsumerReceipt.objects.exclude(
        status=models.ConsumerReceipt.STATUS_REJECTED
    )
    if campaign is not None:
        qs = qs.filter(campaign=campaign)
    else:
        qs = qs.filter(tenant_id=tenant_id)

    if exclude_id is not None:
        qs = qs.exclude(id=exclude_id)

    # 1. Exact image hash match.
    if image_sha256:
        dup = qs.filter(image_sha256=image_sha256).first()
        if dup is not None:
            return True, f"Same receipt image as submission #{dup.id}."

    # 2. OCR receipt fingerprint (re-photographed receipt with different bytes).
    if ocr_amount is not None and ocr_date is not None:
        candidates = qs.filter(
            (Q(ocr_amount=ocr_amount) | Q(amount=ocr_amount))
            & (Q(ocr_date=ocr_date) | Q(purchase_date=ocr_date))
        ).only("id", "ocr_store", "store_name")[:25]
        for cand in candidates:
            cand_store = cand.ocr_store or cand.store_name or ""
            if _stores_match(ocr_store, cand_store):
                store_label = (ocr_store or cand_store or "same store").strip()
                return (
                    True,
                    f"Duplicate receipt detected via OCR ({store_label} · ${ocr_amount:.2f} · {ocr_date.isoformat()}) — matches submission #{cand.id}.",
                )

    # 3. Same consumer identity + effective amount + effective purchase date.
    safe_fields = fields or {}
    eff_amount = (
        safe_fields.get("amount")
        if safe_fields.get("amount") is not None
        else ocr_amount
    )
    eff_date = (
        safe_fields.get("purchase_date")
        if safe_fields.get("purchase_date") is not None
        else ocr_date
    )

    if eff_amount is not None and eff_date is not None:
        email = (safe_fields.get("consumer_email") or "").strip().lower()
        handle = (
            (safe_fields.get("payout_handle") or "").strip().lstrip("@").lower()
        )
        phone = (safe_fields.get("consumer_phone") or "").strip()

        consumer_q = Q()
        if email:
            consumer_q |= Q(consumer_email__iexact=email)
        if handle:
            consumer_q |= Q(payout_handle__iexact=handle)
        if phone:
            consumer_q |= Q(consumer_phone__iexact=phone)

        if consumer_q:
            dup = qs.filter(
                consumer_q
                & (Q(amount=eff_amount) | Q(ocr_amount=eff_amount))
                & (Q(purchase_date=eff_date) | Q(ocr_date=eff_date))
            ).first()
            if dup is not None:
                return (
                    True,
                    f"Same consumer + amount + date as submission #{dup.id}.",
                )

    return False, ""


def run_upload_precheck(
    *,
    tenant_id: int,
    campaign: models.ReceiptCampaign | None = None,
    image_bytes: bytes,
    content_type: str,
    image_sha256: str,
    fields: Mapping[str, Any] | None = None,
    ocr_timeout: float = 8.0,
) -> dict[str, Any]:
    """Run best-effort OCR + duplicate detection during public upload.

    Never raises on OCR failure so a consumer submission always succeeds even
    if Vision is slow, disabled, or unavailable. Only stamps `ocr_ran_at` when
    Vision succeeded (`ocr_res.ok == True`) so transient errors remain retryable.
    """
    ocr_store = ""
    ocr_amount: Decimal | None = None
    ocr_date: date | None = None
    ocr_text = ""
    ocr_ran_at = None

    if image_bytes and (content_type or "").lower() != "application/pdf":
        try:
            ocr_res = ocr.run_ocr(image_bytes, timeout=ocr_timeout)
            if ocr_res.ok:
                ocr_ran_at = timezone.now()
                ocr_text = ocr_res.text or ""
                ocr_store = ocr_res.store or ""
                ocr_amount = ocr_res.amount
                ocr_date = ocr_res.purchase_date
        except Exception as exc:  # noqa: BLE001 — never fail a consumer upload
            logger.warning("receipts.precheck: auto-OCR failed safely: %s", exc)

    flagged, flag_reason = detect_duplicate_receipt(
        tenant_id=tenant_id,
        campaign=campaign,
        image_sha256=image_sha256,
        fields=fields,
        ocr_store=ocr_store,
        ocr_amount=ocr_amount,
        ocr_date=ocr_date,
    )

    return {
        "image_sha256": image_sha256,
        "is_flagged": flagged,
        "flag_reason": flag_reason,
        "ocr_store": ocr_store,
        "ocr_amount": ocr_amount,
        "ocr_date": ocr_date,
        "ocr_text": ocr_text,
        "ocr_ran_at": ocr_ran_at,
    }


def _format_money(val: Decimal | None) -> str:
    if val is None:
        return ""
    try:
        return f"${val:.2f}"
    except (TypeError, ValueError):
        return str(val)


def evaluate_receipt_precheck(
    receipt: Any,
    *,
    active_product_names: Sequence[str] = (),
) -> PrecheckVerdict:
    """Compute a deterministic pre-check verdict for a ConsumerReceipt."""
    is_flagged = bool(getattr(receipt, "is_flagged", False))
    flag_reason = (getattr(receipt, "flag_reason", "") or "").strip()
    ocr_text = (getattr(receipt, "ocr_text", "") or "").strip()
    ocr_store = (getattr(receipt, "ocr_store", "") or "").strip()
    ocr_amount = getattr(receipt, "ocr_amount", None)
    ocr_date = getattr(receipt, "ocr_date", None)
    ocr_ran_at = getattr(receipt, "ocr_ran_at", None)
    purchase_date = getattr(receipt, "purchase_date", None)

    campaign = (
        receipt.__dict__.get("campaign")
        if hasattr(receipt, "__dict__")
        else getattr(receipt, "campaign", None)
    )
    event = (
        receipt.__dict__.get("event")
        if hasattr(receipt, "__dict__")
        else getattr(receipt, "event", None)
    )
    tenant = (
        receipt.__dict__.get("tenant")
        if hasattr(receipt, "__dict__")
        else getattr(receipt, "tenant", None)
    )

    campaign_product = (
        (getattr(campaign, "product", "") or "").strip()
        if campaign is not None
        else ""
    )
    event_notes = (
        (getattr(event, "notes", "") or "").strip()
        if event is not None
        else ""
    )
    brand_name = (
        (getattr(tenant, "name", "") or "").strip()
        if tenant is not None
        else ""
    )

    product_match = (
        match_receipt_product(
            ocr_text,
            campaign_product=campaign_product,
            event_notes=event_notes,
            brand_name=brand_name,
            active_product_names=active_product_names,
        )
        if ocr_text
        else ProductMatchResult(sku_matched=None, matched_product=None)
    )

    if is_flagged:
        return PrecheckVerdict(
            status="duplicate",
            summary=flag_reason
            or "Possible duplicate submission — verify before validating.",
            matched_product=product_match.matched_product,
        )

    if ocr_ran_at is None and not ocr_text:
        return PrecheckVerdict(
            status="pending_ocr",
            summary="Awaiting automatic OCR check.",
            matched_product=None,
        )

    if ocr_text and product_match.sku_matched is False:
        target_label = campaign_product or brand_name or "qualifying product"
        return PrecheckVerdict(
            status="wrong_item",
            summary=f"Expected {target_label} not found in receipt text.",
            matched_product=None,
        )

    if purchase_date is not None and ocr_date is not None:
        if abs((purchase_date - ocr_date).days) > 7:
            return PrecheckVerdict(
                status="needs_review",
                summary=(
                    f"Receipt date ({ocr_date.isoformat()}) differs from "
                    f"entered date ({purchase_date.isoformat()})."
                ),
                matched_product=product_match.matched_product,
            )

    has_signal = ocr_amount is not None or ocr_date is not None
    sku_ok = product_match.sku_matched is True or (
        product_match.sku_matched is None and bool(ocr_text)
    )
    if sku_ok and has_signal:
        parts: list[str] = []
        if product_match.matched_product:
            parts.append(f"Matched {product_match.matched_product}")
        else:
            parts.append("Receipt read")
        if ocr_store:
            parts.append(ocr_store)
        if ocr_amount is not None:
            parts.append(_format_money(ocr_amount))
        if ocr_date is not None:
            parts.append(ocr_date.isoformat())
        return PrecheckVerdict(
            status="matched",
            summary=" · ".join(parts),
            matched_product=product_match.matched_product,
        )

    return PrecheckVerdict(
        status="needs_review",
        summary="Blurry or partial receipt — check photo manually.",
        matched_product=product_match.matched_product,
    )
