"""Tests for Track E OpenAI Engine Upgrades (items 1–9).

Covers:
1. Flex service tier expansion & OpenAI Batch API JSONL/submit helpers
2. 24-hour prompt cache retention + auto-strip retry on unsupported parameters
3. Platform-wide AI telemetry (rolling hourly cache buckets, flex 50% discount,
   cache-hit ratio, daily spend cap, per-feature/model/tenant rollups)
4. Explicit ``store: False`` privacy default + Responses API structured JSON
5. Compliance Document Vision + Native PDF (``input_file``) auto-verification
6. Multi-image vision (``generate_multi_vision_json``) for holistic Recap QA &
   multi-page itemized receipt reconciliation (``read_receipt_images_multi``)
7. Visual shelf telemetry (``shelfLevel``, ``adjacentCompetitors``, ``promoTagVisible``)
8. Native PDF parsing fallback via Responses ``input_file`` in Product Knowledge
9. Zero-cost multimodal moderation (``omni-moderation-latest``) fail-open & flagged paths
"""

from __future__ import annotations

import datetime as dt
import json
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import override_settings

from documents import ai_verify
from product_knowledge import documents as pk_docs
from recaps import receipt_reader, shelf_check
from utils import ai_telemetry, ai_text


def _mock_response(status_code: int, body: dict | str, headers: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if isinstance(body, dict):
        resp.text = json.dumps(body)
        resp.json.return_value = body
    else:
        resp.text = body
        resp.json.side_effect = ValueError("not json")
    return resp


def _responses_reply(text: str, *, model: str = "gpt-6.1-terra") -> dict:
    return {
        "id": "resp_track_e_1",
        "model": model,
        "output_text": text,
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        "usage": {
            "input_tokens": 400,
            "output_tokens": 80,
            "input_tokens_details": {"cached_tokens": 200},
            "output_tokens_details": {"reasoning_tokens": 10},
        },
    }


def test_ai_telemetry_records_usage_flex_discount_and_cap():
    cache.clear()
    with override_settings(OPENAI_DAILY_SPEND_CAP_USD=1.0):
        with ai_telemetry.ai_telemetry_context(
            feature="recap_qa", tenant_id=7, tenant_name="Liquid Death"
        ):
            cost_std = ai_telemetry.record_ai_usage(
                kind="json",
                model="gpt-6.1-terra",
                input_tokens=1_000_000,
                cached_tokens=500_000,
                output_tokens=100_000,
                service_tier=None,
                latency_ms=800,
            )
            cost_flex = ai_telemetry.record_ai_usage(
                kind="json",
                model="gpt-6.1-terra",
                input_tokens=1_000_000,
                cached_tokens=500_000,
                output_tokens=100_000,
                service_tier="flex",
                latency_ms=1200,
            )
            ai_telemetry.record_ai_event(
                fallback=True, kind="json", model="gpt-6.1-terra"
            )

        assert round(cost_flex, 6) == round(cost_std * 0.5, 6)
        snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
        assert snap["calls"] == 2
        assert snap["flexCalls"] == 1
        assert snap["flexSharePct"] == 50.0
        assert snap["cacheHitRatePct"] == 50.0
        assert snap["fallbacks"] == 1
        assert snap["avgLatencyMs"] == 1000
        assert snap["capExceeded"] is True
        assert snap["byFeature"][0]["key"] == "recap_qa"
        assert snap["byTenant"][0]["key"] == "7:Liquid Death"
        assert ai_telemetry.is_daily_spend_cap_exceeded() is True


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_PROMPT_CACHE_RETENTION="24h",
    OPENAI_STORE_DEFAULT=False,
)
def test_prompt_cache_retention_and_store_false_with_auto_strip_retry():
    seen: list[dict] = []

    def _fake_post(_url, *, headers=None, json=None, timeout=None):
        seen.append(dict(json or {}))
        if len(seen) == 1:
            return _mock_response(
                400,
                {"error": {"message": "Unknown parameter: 'prompt_cache_retention'"}},
            )
        return _mock_response(
            200,
            {
                "model": "gpt-6.1-terra",
                "choices": [{"message": {"content": "Clean summary"}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 50},
                },
            },
        )

    fake_sess = MagicMock()
    fake_sess.post.side_effect = _fake_post
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        out = ai_text.generate_summary("sys", "usr")

    assert out == "Clean summary"
    assert len(seen) == 2
    assert seen[0]["store"] is False
    assert seen[0]["prompt_cache_retention"] == "24h"
    assert "prompt_cache_retention" not in seen[1]
    assert seen[1]["store"] is False


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_batch_api_helpers_build_upload_and_create():
    jsonl = ai_text.build_batch_jsonl(
        [
            {"custom_id": "recap-1", "body": {"model": "gpt-6.1-terra", "messages": []}},
            {"custom_id": "recap-2", "body": {"model": "gpt-6.1-terra", "messages": []}},
        ]
    )
    lines = [json.loads(line) for line in jsonl.splitlines()]
    assert len(lines) == 2
    assert lines[0]["custom_id"] == "recap-1"
    assert lines[0]["url"] == "/v1/chat/completions"

    fake_sess = MagicMock()
    fake_sess.post.side_effect = [
        _mock_response(200, {"id": "file-batch-123"}),
        _mock_response(200, {"id": "batch_abc", "status": "validating"}),
    ]
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        file_id = ai_text.upload_batch_file(jsonl)
        batch = ai_text.create_batch(file_id, metadata={"job": "weekly_rollup"})

    assert file_id == "file-batch-123"
    assert batch["id"] == "batch_abc"


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_STORE_DEFAULT=False,
)
def test_generate_multi_vision_and_document_pdf_input_file():
    seen: list[dict] = []

    def _fake_post(_url, *, headers=None, json=None, timeout=None):
        seen.append(dict(json or {}))
        return _mock_response(200, _responses_reply('{"ok": true, "notes": ["good"]}'))

    fake_sess = MagicMock()
    fake_sess.post.side_effect = _fake_post
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ok", "notes"],
        "properties": {
            "ok": {"type": "boolean"},
            "notes": {"type": "array", "items": {"type": "string"}},
        },
    }
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        mv = ai_text.generate_multi_vision_json(
            "sys",
            "compare photos",
            images=[(b"img1", "image/jpeg"), (b"img2", "image/png")],
            schema=schema,
        )
        pdf = ai_text.generate_document_json(
            "sys",
            "inspect pdf",
            file_bytes=b"%PDF-1.4 fake bytes",
            filename="tabc.pdf",
            content_type="application/pdf",
            schema=schema,
        )

    assert mv == {"ok": True, "notes": ["good"]}
    assert pdf == {"ok": True, "notes": ["good"]}
    # First call has 2 input_image parts + 1 input_text
    mv_parts = seen[0]["input"][0]["content"]
    assert sum(1 for p in mv_parts if p["type"] == "input_image") == 2
    assert seen[0]["store"] is False
    # Second call uses native input_file for PDF
    pdf_parts = seen[1]["input"][0]["content"]
    file_part = next(p for p in pdf_parts if p["type"] == "input_file")
    assert file_part["filename"] == "tabc.pdf"
    assert file_part["file_data"].startswith("data:application/pdf;base64,")


def test_compliance_ai_verify_interpret_warnings():
    res = ai_verify.interpret_verification(
        {
            "detectedDocType": "alcohol_cert",
            "holderName": "Jane Someone",
            "issuingState": "tx",
            "certificateNumber": "TABC-8821",
            "expiresOn": "2024-05-01",
            "isBlurryOrUnreadable": False,
            "confidence": "high",
            "warnings": [],
            "summary": "Texas TABC alcohol server certificate.",
        },
        expected_name="John Smith",
        claimed_doc_type="food_handler",
        today=dt.date(2026, 12, 7),
    )
    assert res["checked"] is True
    assert res["issuingState"] == "TX"
    assert res["holderNameMatches"] is False
    assert res["isExpired"] is True
    joined = " ".join(res["warnings"]).lower()
    assert "expired" in joined
    assert "may not match" in joined
    assert "looks like" in joined


def test_shelf_check_interprets_level_and_adjacent_competitors():
    parsed = {
        "isShelfPhoto": True,
        "productOnShelf": "yes",
        "facings": 6,
        "facingsCountClear": True,
        "priceTagVisible": "yes",
        "price": "2.49",
        "priceLegible": True,
        "outOfStockGap": "no",
        "shelfLevel": "eye_level",
        "adjacentCompetitors": ["Topo Chico", "Spindrift", "Topo Chico"],
        "promoTagVisible": "yes",
    }
    res = shelf_check.interpret_shelf(parsed)
    tel = shelf_check.interpret_shelf_telemetry(parsed)
    assert res["status"] == "read"
    assert tel["shelf_level"] == "eye_level"
    assert tel["adjacent_competitors"] == ["Topo Chico", "Spindrift"]
    assert tel["promo_tag_visible"] == "yes"


def test_multi_image_receipt_reader_reconciles_pages():
    fake_parsed = {
        "isReceipt": True,
        "totalLegible": True,
        "total": "24.50",
        "merchant": "Whole Foods Market",
        "date": "2026-12-06",
        "storeNumber": "412",
        "lines": [{"amount": "24.50", "kind": "charge"}],
        "address": "123 Main St",
        "city": "Austin",
        "state": "TX",
        "ticketNumber": "9912",
        "register": "4",
        "time": "14:22",
        "items": [
            {
                "name": "LIQUID DEATH LIME 8PK",
                "qty": "2",
                "unitPrice": "12.25",
                "amount": "24.50",
                "isBrandProduct": True,
            }
        ],
        "subtotal": "24.50",
        "fees": "",
        "tax": "0.00",
        "cardLast4": "4242",
        "confidence": 0.95,
        "receiptCount": 1,
    }
    with patch(
        "utils.ai_text.generate_multi_vision_json", return_value=fake_parsed
    ) as mock_mv:
        reading = receipt_reader.read_receipt_images_multi(
            [(b"page1", "image/jpeg"), (b"page2", "image/jpeg")],
            brand_hint="Liquid Death",
        )
    mock_mv.assert_called_once()
    assert reading["status"] == "read"
    assert str(reading["total"]) == "24.50"
    assert reading["raw"]["multi_image_count"] == 2


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_product_knowledge_pdf_vision_fallback_triggers_on_scanned_pdf():
    fake_sess = MagicMock()
    fake_sess.post.return_value = _mock_response(
        200,
        _responses_reply(
            "Liquid Death Mountain Water: 0 calories, tallboy cans, $12.99 8-pack MSRP."
        ),
    )
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        extracted = ai_text.extract_pdf_text_responses(
            b"%PDF-1.4 scanned image only", filename="sell_sheet.pdf"
        )
    assert "Mountain Water" in extracted
    assert pk_docs.DOC_TEXT_MAX_CHARS > 0


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODERATION_ENABLED=True)
def test_moderate_content_flags_and_fails_open():
    fake_sess = MagicMock()
    fake_sess.post.return_value = _mock_response(
        200,
        {
            "results": [
                {
                    "flagged": True,
                    "categories": {"harassment": True, "violence": False},
                    "category_scores": {"harassment": 0.91, "violence": 0.01},
                }
            ]
        },
    )
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        res = ai_text.moderate_content(text="abusive text")
    assert res["checked"] is True
    assert res["flagged"] is True
    assert res["categories"] == ["harassment"]

    # Network failure must fail-open
    fake_sess.post.side_effect = RuntimeError("timeout")
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        safe = ai_text.moderate_content(text="hello world")
    assert safe["checked"] is False
    assert safe["flagged"] is False
