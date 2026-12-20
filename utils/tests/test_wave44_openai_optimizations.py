"""Unit tests for Wave 44 OpenAI telemetry, Flex fallback, routing, and Batch API wiring."""

from __future__ import annotations

import json
from unittest import mock

from django.test import override_settings

from photo_library import batch_tag
from utils import ai_telemetry, ai_text


def _usage_body(
    content: str,
    *,
    prompt_tokens: int = 1000,
    completion_tokens: int = 200,
    service_tier: str | None = None,
) -> dict:
    body: dict = {
        "choices": [{"message": {"content": content}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }
    if service_tier is not None:
        body["service_tier"] = service_tier
    return body


@override_settings(OPENAI_API_KEY="sk-test", OPENAI_MODEL="gpt-6.1-terra")
def test_flex_fallback_logs_standard_tier_instead_of_half_price(monkeypatch):
    logged: list[dict] = []
    calls = {"n": 0}

    def _fake_post(url, payload, headers, timeout=30.0):
        calls["n"] += 1
        if calls["n"] == 1:
            assert payload["service_tier"] == "flex"
            raise ai_text.AiUnavailable("flex capacity exhausted", status_code=503)
        assert "service_tier" not in payload
        return _usage_body("All set.")

    monkeypatch.setattr(ai_text, "_post_json", _fake_post)
    monkeypatch.setattr(
        ai_text,
        "_log_usage",
        lambda kind, model, details, **kw: logged.append(
            {"kind": kind, "model": model, "details": details, **kw}
        ),
    )

    out = ai_text.generate_summary("sys", "usr", service_tier="flex")
    assert out == "All set."
    assert calls["n"] == 2
    assert len(logged) == 1
    assert logged[0]["service_tier"] is None

    # Standard tier bills 2x what Flex would report.
    std_cost = ai_telemetry.estimate_cost_usd(
        "gpt-6.1-terra", input_tokens=1000, output_tokens=200, service_tier=logged[0]["service_tier"]
    )
    flex_cost = ai_telemetry.estimate_cost_usd(
        "gpt-6.1-terra", input_tokens=1000, output_tokens=200, service_tier="flex"
    )
    assert std_cost == round(flex_cost * 2, 6)


@override_settings(OPENAI_API_KEY="sk-test", OPENAI_MODEL="gpt-6.1-terra")
def test_server_reported_service_tier_wins_in_usage_logging(monkeypatch):
    logged: list[dict] = []

    monkeypatch.setattr(
        ai_text,
        "_post_json",
        lambda *_a, **_kw: _usage_body('{"ok": true}', service_tier="default"),
    )
    monkeypatch.setattr(
        ai_text,
        "_log_usage",
        lambda kind, model, details, **kw: logged.append({"service_tier": kw.get("service_tier")}),
    )

    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ok"],
        "properties": {"ok": {"type": "boolean"}},
    }
    res = ai_text.generate_json("sys", "usr", schema=schema, service_tier="flex")
    assert res == {"ok": True}
    assert logged[0]["service_tier"] is None


def test_estimate_cost_usd_supports_batch_half_discount():
    std = ai_telemetry.estimate_cost_usd("gpt-6.1-terra", input_tokens=100_000, output_tokens=10_000)
    batch = ai_telemetry.estimate_cost_usd(
        "gpt-6.1-terra", input_tokens=100_000, output_tokens=10_000, service_tier="batch"
    )
    flex = ai_telemetry.estimate_cost_usd(
        "gpt-6.1-terra", input_tokens=100_000, output_tokens=10_000, service_tier="flex"
    )
    assert batch == flex
    assert batch == round(std * 0.5, 6)


@override_settings(OPENAI_API_KEY="sk-test", OPENAI_MODEL_SMALL="gpt-6.1-terra")
def test_fast_receipt_count_uses_small_model_with_none_reasoning(monkeypatch):
    from ambassadors import checkin_receipt_ocr

    captured: list[dict] = []

    def _fake_vision(*_a, **kw):
        captured.append(kw)
        return {"isReceipt": True, "receiptCount": 2}

    monkeypatch.setattr(checkin_receipt_ocr, "generate_vision_json", _fake_vision)
    count = checkin_receipt_ocr.check_receipt_image_count(
        b"\xff\xd8\xff\xe0fake-jpeg",
        content_type="image/jpeg",
        deadline=9e12,
    )
    assert count == 2
    assert captured[0]["small"] is True
    assert "reasoning_effort" not in captured[0]
    assert ai_text._resolve_model_effort("gpt-6.1-terra", explicit_effort=None, small=True) == "none"
    assert ai_text._completion_cap(80, effort="none") == 256


def test_hours_check_batch_explain_requests_flex_tier():
    from types import SimpleNamespace

    from hours_check import explain

    flag = SimpleNamespace(code="far", title="Far clock-in", facts=[("miles", 2.4)])
    with mock.patch("utils.ai_text.generate_json", return_value={"items": []}) as gen:
        explain._batch_explain([(flag, "k1")])
    assert gen.call_args.kwargs["small"] is True
    assert gen.call_args.kwargs["service_tier"] == "flex"


def test_geocoder_flagship_fallback_prefers_gpt62_sol_over_legacy_models():
    from events import recap_store_geocoder as geocoder

    assert geocoder._FLAGSHIP_FALLBACK_MODELS == ("gpt-6.2-sol", "gpt-5.4", "gpt-4.1")


def test_photo_batch_request_and_output_parsing():
    env = batch_tag.build_photo_batch_request(
        42,
        "abcdef1234567890ffff",
        b"jpeg-bytes",
        [(1, "Classic")],
        model="gpt-6.1-terra",
    )
    assert env["custom_id"] == "rpf:42:abcdef1234567890"
    assert env["url"] == "/v1/chat/completions"
    assert env["body"]["store"] is False
    assert env["body"]["reasoning_effort"] == "none"
    assert env["body"]["max_completion_tokens"] == 500
    assert batch_tag.parse_custom_id(env["custom_id"]) == (42, "abcdef1234567890")

    jsonl = (
        json.dumps(
            {
                "custom_id": "rpf:42:abcdef1234567890",
                "response": {
                    "status_code": 200,
                    "body": {
                        "model": "gpt-6.1-terra",
                        "choices": [{"message": {"content": '{"shows":["display"]}'}}],
                        "usage": {"prompt_tokens": 400, "completion_tokens": 50},
                    },
                },
            }
        )
        + "\n"
        + json.dumps({"custom_id": "bad", "response": {"status_code": 200, "body": {}}})
        + "\n"
        + json.dumps(
            {
                "custom_id": "rpf:99:1111",
                "response": {"status_code": 500, "body": {}},
            }
        )
        + "\n"
    ).encode("utf-8")

    records = batch_tag.parse_photo_tag_batch_output(jsonl)
    assert len(records) == 3
    assert records[0]["ok"] is True
    assert records[0]["file_id"] == 42
    assert records[0]["sha_prefix"] == "abcdef1234567890"
    assert records[0]["parsed"] == {"shows": ["display"]}
    assert records[0]["usage"]["prompt_tokens"] == 400
    assert records[1]["ok"] is False
    assert records[2]["ok"] is False
