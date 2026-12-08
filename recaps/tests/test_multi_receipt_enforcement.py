"""Fast unit tests for tightened one-receipt-per-photo enforcement.

Exercises the 4 tightened loopholes without requiring Postgres:
1. GCP Vision OCR dual-receipt heuristic fallback (``estimate_ocr_receipt_count``
   and ``_reading_from_ocr_fallback``) — zero false positives on single receipts,
   reliable detection on dual/side-by-side receipts.
2. 24h verdict cache keyed by BOTH ``blobName`` and ``sha256``
   (``record_receipt_count_verdict`` / ``lookup_receipt_count_verdict``).
3. Server-side ``find_multiple_receipt_blobs`` (Pass 1 O(1) cache check across all
   files + Pass 2 fast low-detail check on uncached receipt-bucket blobs + fail-open
   when GCS/AI are unavailable).
4. ``walkup_draft.clean_walkup_draft`` preserving ``sha256`` and
   ``multipleReceiptsCount`` across draft reloads, plus ``RecapMultipleReceipts``
   exception copy.
"""

from __future__ import annotations

import hashlib
import json
import time
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

from django.core.cache import cache
from PIL import Image

from ambassadors import checkin_receipt_ocr
from ambassadors.checkin_receipt_ocr import (
    _reading_from_ocr_fallback,
    check_multiple_receipts,
    estimate_ocr_receipt_count,
    find_multiple_receipt_blobs,
    lookup_receipt_count_verdict,
    record_receipt_count_verdict,
)
from ambassadors.walkup_draft import clean_walkup_draft
from recaps.receipt_gate import (
    MULTIPLE_RECEIPTS_CODE,
    RecapMultipleReceipts,
    is_receipt_category,
)
from receipts.ocr import OcrResult


def _jpeg_bytes(shade: int = 120) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 48), (shade, (shade + 20) % 255, (shade + 40) % 255)).save(
        buf, "JPEG"
    )
    return buf.getvalue()


def test_estimate_ocr_receipt_count_detects_dual_sunoco_and_avoids_false_positives():
    dual_sunoco = (
        "WELCOME TO Sunoco\n"
        "940 Main St Sacramento Ky 42372\n"
        "K FAMUS LIME 1 3.49\n"
        "Subtotal 3.49\n"
        "Tax 0.21\n"
        "TOTAL 3.70\n"
        "Auth #: S24540\n"
        "Stan: 0317516781\n"
        "Invoice #: 292112\n"
        "CUSTOMER COPY\n"
        "THANK YOU\n"
        "DR#1 TRAN#1017686 12/4/26 11:43:12 AM\n"
        "WELCOME TO Sunoco\n"
        "K FAMUS TROPICAL ICE 3 10.47\n"
        "K ICE SMALL 1 2.99\n"
        "Subtotal 13.46\n"
        "Tax 0.81\n"
        "TOTAL 14.27\n"
        "Auth #: S73342\n"
        "Stan: 0317516775\n"
        "Invoice #: 292111\n"
        "CUSTOMER COPY\n"
        "THANK YOU\n"
        "DR#1 TRAN#1017685 12/4/26 11:41:32 AM\n"
    )
    assert estimate_ocr_receipt_count(dual_sunoco) == 2

    # Horizontally merged two-column OCR text also triggers cleanly.
    merged_columns = (
        "WELCOME TO Sunoco   WELCOME TO Sunoco\n"
        "Subtotal 3.49   Subtotal 13.46\n"
        "TOTAL 3.70   TOTAL 14.27\n"
        "THANK YOU   THANK YOU\n"
    )
    assert estimate_ocr_receipt_count(merged_columns) == 2

    # Single complex grocery receipt (savings + multi-tax + tender) => 1
    single_complex = (
        "KROGER #412\n"
        "BREW DR KOMBUCHA 19.98\n"
        "SOOPER SAVINGS 2.00\n"
        "SUBTOTAL 19.98\n"
        "TOTAL SAVINGS 2.00\n"
        "STATE TAX 1.20\n"
        "LOCAL TAX 0.40\n"
        "TOTAL 21.58\n"
        "VISA CREDIT 21.58\n"
        "AUTH # 982112\n"
        "THANK YOU FOR SHOPPING\n"
    )
    assert estimate_ocr_receipt_count(single_complex) == 1

    # Same-transaction Customer + Merchant copy (identical total & auth/invoice) => 1
    same_tx_copies = (
        "CUSTOMER COPY\n"
        "TOTAL 21.58\n"
        "AUTH #: S24540\n"
        "INVOICE #: 292112\n"
        "MERCHANT COPY\n"
        "TOTAL 21.58\n"
        "AUTH #: S24540\n"
        "INVOICE #: 292112\n"
    )
    assert estimate_ocr_receipt_count(same_tx_copies) == 1

    # Fallback reading preserves receipt_count >= 2 even when total is unparseable.
    fallback = _reading_from_ocr_fallback(
        OcrResult(ok=True, text=dual_sunoco, store="Sunoco", amount=None),
        set(),
    )
    assert fallback is not None
    assert fallback["receipt_count"] == 2
    adv = check_multiple_receipts(fallback)
    assert adv is not None
    assert adv["kind"] == "multiple_receipts"
    assert adv["receiptCount"] == 2


def test_verdict_cache_and_find_multiple_receipt_blobs(monkeypatch, settings):
    cache.clear()
    settings.OPENAI_API_KEY = "test-key"
    settings.OPENAI_MODEL = "gpt-4o-mini"
    event = SimpleNamespace(id=9901, uuid="evt-9901")
    blob_cached = "recap_files/checkin/evt-9901/cached-dual.jpg"
    sha_cached = "b" * 64

    # 1. Cached verdict blocks immediately (O(1)) even if photo wasn't tagged is_receipt.
    record_receipt_count_verdict(
        event_id=event.id,
        blob_name=blob_cached,
        sha256=sha_cached,
        receipt_count=2,
    )
    assert (
        lookup_receipt_count_verdict(event_id=event.id, blob_name=blob_cached) == 2
    )
    assert (
        lookup_receipt_count_verdict(event_id=event.id, sha256=sha_cached) == 2
    )
    blocked = find_multiple_receipt_blobs(
        event=event,
        file_entries=[
            {"blob_name": blob_cached, "sha256": sha_cached, "is_receipt": False}
        ],
    )
    assert blocked == [blob_cached]

    # 2. Uncached receipt blob downloads bytes, runs fast low-detail check, and blocks.
    blob_uncached = "recap_files/checkin/evt-9901/uncached-dual.jpg"
    raw = _jpeg_bytes(88)
    raw_sha = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(
        checkin_receipt_ocr,
        "_download_blob_bytes",
        lambda name: raw if name == blob_uncached else None,
    )
    seen_bodies: list[dict] = []

    def fake_post(url, body, headers, timeout):
        seen_bodies.append(body)
        return {"choices": [{"message": {"content": json.dumps({"isReceipt": True, "receiptCount": 2})}}]}

    monkeypatch.setattr("utils.ai_text._post_json", fake_post)
    blocked2 = find_multiple_receipt_blobs(
        event=event,
        file_entries=[
            {"blob_name": blob_uncached, "sha256": "", "is_receipt": True}
        ],
    )
    assert blocked2 == [blob_uncached]
    assert len(seen_bodies) == 1
    assert (
        lookup_receipt_count_verdict(
            event_id=event.id, blob_name=blob_uncached, sha256=raw_sha
        )
        == 2
    )

    # 3. Clean single receipt caches 1 and does not block; GCS miss fails open.
    blob_clean = "recap_files/checkin/evt-9901/clean-single.jpg"
    raw_clean = _jpeg_bytes(140)
    monkeypatch.setattr(
        checkin_receipt_ocr,
        "_download_blob_bytes",
        lambda name: raw_clean if name == blob_clean else None,
    )
    monkeypatch.setattr(
        "utils.ai_text._post_json",
        lambda *_a, **_kw: {
            "choices": [{"message": {"content": json.dumps({"isReceipt": True, "receiptCount": 1})}}]
        },
    )
    blocked3 = find_multiple_receipt_blobs(
        event=event,
        file_entries=[
            {"blob_name": blob_clean, "sha256": "", "is_receipt": True},
            {"blob_name": "recap_files/checkin/evt-9901/missing.jpg", "sha256": "", "is_receipt": True},
        ],
    )
    assert blocked3 == []
    assert lookup_receipt_count_verdict(event_id=event.id, blob_name=blob_clean) == 1


def test_fast_count_falls_back_to_ocr_when_openai_unavailable(monkeypatch, settings):
    settings.OPENAI_API_KEY = ""
    raw = _jpeg_bytes(55)
    monkeypatch.setattr(
        checkin_receipt_ocr,
        "run_ocr",
        lambda _b, **_kw: OcrResult(
            ok=True,
            text=(
                "Subtotal 3.49\nTOTAL 3.70\nTHANK YOU\n"
                "Subtotal 13.46\nTOTAL 14.27\nTHANK YOU\n"
            ),
            amount=Decimal("14.27"),
        ),
    )
    count = checkin_receipt_ocr.check_receipt_image_count(
        raw, deadline=time.monotonic() + 5.0
    )
    assert count == 2


def test_walkup_draft_and_receipt_gate_metadata():
    fake_event = SimpleNamespace(uuid="evt-uuid-2")
    valid_sha = "c" * 64
    cleaned = clean_walkup_draft(
        {
            "savedAt": 999,
            "values": {},
            "photos": [
                {
                    "id": "p1",
                    "blobName": "recap_files/checkin/evt-uuid-2/dual.jpg",
                    "category": "9",
                    "name": "dual.jpg",
                    "type": "image/jpeg",
                    "sha256": valid_sha,
                    "multipleReceiptsCount": 2,
                },
                {
                    "id": "p2",
                    "blobName": "recap_files/checkin/evt-uuid-2/ok.jpg",
                    "category": "9",
                    "name": "ok.jpg",
                    "type": "image/jpeg",
                    "sha256": "short",
                    "multipleReceiptsCount": 1,
                },
            ],
        },
        event=fake_event,
    )
    assert cleaned["photos"][0]["sha256"] == valid_sha
    assert cleaned["photos"][0]["multipleReceiptsCount"] == 2
    assert "sha256" not in cleaned["photos"][1]
    assert "multipleReceiptsCount" not in cleaned["photos"][1]

    exc = RecapMultipleReceipts(["blob/a.jpg", "blob/a.jpg", "blob/b.jpg"])
    assert MULTIPLE_RECEIPTS_CODE == "multiple_receipts"
    assert exc.blob_names == ["blob/a.jpg", "blob/b.jpg"]
    assert exc.count == 2
    assert "2 photos" in exc.message
    assert is_receipt_category("Reimbursement Photos") is True
