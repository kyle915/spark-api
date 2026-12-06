"""Unit tests for receipt auto-OCR pre-check, SKU matching, and duplicate detection."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from receipts import ocr, precheck


def _fake_receipt(**overrides):
    defaults = {
        "id": 101,
        "is_flagged": False,
        "flag_reason": "",
        "ocr_store": "H-E-B",
        "ocr_amount": Decimal("14.98"),
        "ocr_date": date(2026, 12, 5),
        "ocr_text": "H-E-B GROCERY\nLIQUID DEATH SEVERED LIME 12PK 14.98\nTOTAL 14.98\n12/05/2026",
        "ocr_ran_at": datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc),
        "purchase_date": date(2026, 12, 5),
        "amount": Decimal("14.98"),
        "campaign": SimpleNamespace(product="Liquid Death Sparkling Water"),
        "event": None,
        "tenant": SimpleNamespace(name="Liquid Death"),
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_match_receipt_product_matches_exact_sku():
    res = precheck.match_receipt_product(
        "H-E-B\nSEVERED LIME 12PK $14.98\nLIQUID DEATH",
        campaign_product="Liquid Death Sparkling Water",
        brand_name="Liquid Death",
        active_product_names=["Severed Lime", "Mango Chainsaw"],
    )
    assert res.sku_matched is True
    assert res.matched_product == "Severed Lime"


def test_match_receipt_product_matches_collapsed_brand():
    res = precheck.match_receipt_product(
        "TOTAL WINE\nGIRLBEER 6PK CANS 11.99\nTOTAL 11.99\n12/04/2026",
        campaign_product="Any 6-pack",
        brand_name="Girl Beer",
    )
    assert res.sku_matched is True
    assert res.matched_product == "Any 6-pack"


def test_match_receipt_product_flags_wrong_item_on_readable_competitor_receipt():
    res = precheck.match_receipt_product(
        "WHOLE FOODS MARKET\nLACROIX SPARKLING WATER LIME 12PK 6.99\nSUBTOTAL 6.99\nTOTAL 7.55\n12/05/2026",
        campaign_product="Liquid Death Sparkling Water",
        brand_name="Liquid Death",
        active_product_names=["Severed Lime", "Mango Chainsaw"],
    )
    assert res.sku_matched is False
    assert res.matched_product is None


def test_match_receipt_product_empty_text_is_inconclusive():
    res = precheck.match_receipt_product(
        "   ",
        campaign_product="Liquid Death",
        brand_name="Liquid Death",
    )
    assert res.sku_matched is None
    assert res.matched_product is None


def test_evaluate_receipt_precheck_matched():
    receipt = _fake_receipt()
    verdict = precheck.evaluate_receipt_precheck(
        receipt, active_product_names=["Severed Lime"]
    )
    assert verdict.status == "matched"
    assert verdict.matched_product == "Severed Lime"
    assert "H-E-B" in verdict.summary
    assert "$14.98" in verdict.summary
    assert "2026-12-05" in verdict.summary


def test_evaluate_receipt_precheck_duplicate_takes_precedence():
    receipt = _fake_receipt(
        is_flagged=True,
        flag_reason="Duplicate receipt detected via OCR (H-E-B · $14.98 · 2026-12-05) — matches submission #42.",
    )
    verdict = precheck.evaluate_receipt_precheck(receipt)
    assert verdict.status == "duplicate"
    assert "#42" in verdict.summary


def test_evaluate_receipt_precheck_wrong_item():
    receipt = _fake_receipt(
        ocr_text="KROGER MARKETPLACE\nCOCA COLA 12PK 8.99\nBANANAS 1.49\nTOTAL 10.48\n12/05/2026",
        ocr_amount=Decimal("10.48"),
    )
    verdict = precheck.evaluate_receipt_precheck(receipt)
    assert verdict.status == "wrong_item"
    assert "not found" in verdict.summary.lower()


def test_evaluate_receipt_precheck_date_mismatch_needs_review():
    receipt = _fake_receipt(
        purchase_date=date(2026, 11, 1),
        ocr_date=date(2026, 12, 5),
    )
    verdict = precheck.evaluate_receipt_precheck(receipt)
    assert verdict.status == "needs_review"
    assert "differs" in verdict.summary.lower()


def test_evaluate_receipt_precheck_blurry_photo_needs_review():
    receipt = _fake_receipt(
        ocr_text="",
        ocr_store="",
        ocr_amount=None,
        ocr_date=None,
    )
    verdict = precheck.evaluate_receipt_precheck(receipt)
    assert verdict.status == "needs_review"
    assert "blurry" in verdict.summary.lower()


def test_evaluate_receipt_precheck_pending_ocr():
    receipt = _fake_receipt(
        ocr_text="",
        ocr_store="",
        ocr_amount=None,
        ocr_date=None,
        ocr_ran_at=None,
    )
    verdict = precheck.evaluate_receipt_precheck(receipt)
    assert verdict.status == "pending_ocr"


def test_run_upload_precheck_auto_runs_ocr_and_flags_ocr_duplicate():
    fake_ocr = ocr.OcrResult(
        ok=True,
        text="H-E-B\nLIQUID DEATH 12PK 14.98\nTOTAL 14.98\n12/05/2026",
        store="H-E-B",
        amount=Decimal("14.98"),
        purchase_date=date(2026, 12, 5),
    )
    existing_dup = SimpleNamespace(id=77, ocr_store="HEB", store_name="H-E-B #12")

    mock_qs = MagicMock()
    mock_qs.exclude.return_value = mock_qs
    mock_qs.filter.return_value = mock_qs
    # Hash lookup returns None; OCR candidate slice returns existing_dup
    mock_qs.first.return_value = None
    mock_qs.only.return_value = [existing_dup]

    with (
        patch("receipts.precheck.ocr.run_ocr", return_value=fake_ocr) as mock_ocr,
        patch("receipts.precheck.models.ConsumerReceipt.objects", mock_qs),
    ):
        result = precheck.run_upload_precheck(
            tenant_id=5,
            campaign=None,
            image_bytes=b"\x89PNG...",
            content_type="image/png",
            image_sha256="abc123",
            fields={},
        )

    mock_ocr.assert_called_once()
    assert result["ocr_ran_at"] is not None
    assert result["ocr_store"] == "H-E-B"
    assert result["ocr_amount"] == Decimal("14.98")
    assert result["ocr_date"] == date(2026, 12, 5)
    assert result["is_flagged"] is True
    assert "#77" in result["flag_reason"]


def test_run_upload_precheck_degrades_safely_when_vision_unavailable():
    failed_ocr = ocr.OcrResult(ok=False, reason="Vision API disabled")
    mock_qs = MagicMock()
    mock_qs.exclude.return_value = mock_qs
    mock_qs.filter.return_value = mock_qs
    mock_qs.first.return_value = None
    mock_qs.only.return_value = []

    with (
        patch("receipts.precheck.ocr.run_ocr", return_value=failed_ocr),
        patch("receipts.precheck.models.ConsumerReceipt.objects", mock_qs),
    ):
        result = precheck.run_upload_precheck(
            tenant_id=5,
            campaign=None,
            image_bytes=b"\x89PNG...",
            content_type="image/png",
            image_sha256="def456",
            fields={},
        )

    assert result["ocr_ran_at"] is None
    assert result["ocr_text"] == ""
    assert result["is_flagged"] is False
    assert result["image_sha256"] == "def456"


def test_consumer_receipt_type_sdl_exposes_precheck_fields():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    idx = sdl.index("type ConsumerReceiptType implements Node {")
    end = sdl.index("}", idx)
    block = sdl[idx:end]
    assert "precheckStatus: String!" in block
    assert "precheckSummary: String!" in block
    assert "matchedProduct: String" in block
    assert "_getPrecheck" not in block
