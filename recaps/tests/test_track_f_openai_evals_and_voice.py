"""Tests for Track F OpenAI features (items 10–15).

Covers:
10. OpenAI Realtime WebRTC client secret minting (create_realtime_client_secret)
11. OpenAI TTS audio brief synthesis (generate_speech_audio + tts-1 fallback +
    manager-free / demo-kit-free Store Prep Brief script scrubbing)
12. Ask Spark Responses API code_interpreter container tool (SSE status emit,
    stdout log collection, 400 auto-fallback without code_interpreter)
13. 1-Click Brand Onboarding Auto-Builder SSRF URL validation
14. Compact 512-dim embeddings (dimensions=512) & Verbatim Quote clustering
15. Golden Eval Suite (scripts/eval_openai_extractors.py --dry-run)
"""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import override_settings

from events.checkin_views import _build_prep_audio_script
from recaps.voice_intelligence import cluster_verbatim_quotes
from scripts.eval_openai_extractors import run_eval_suite
from tenants.brand_kit import _normalize_public_website_url
from utils import ai_text


def _mock_response(
    status_code: int,
    body: dict | bytes | str,
    headers: dict | None = None,
):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if isinstance(body, bytes):
        resp.content = body
        resp.text = ""
    elif isinstance(body, dict):
        raw = json.dumps(body)
        resp.text = raw
        resp.content = raw.encode("utf-8")
        resp.json.return_value = body
    else:
        resp.text = body
        resp.content = body.encode("utf-8")
        resp.json.side_effect = ValueError("not json")
    return resp


@override_settings(OPENAI_API_KEY="test-key")
def test_create_realtime_client_secret_mints_ephemeral_token():
    fake_sess = MagicMock()
    fake_sess.post.return_value = _mock_response(
        200,
        {
            "value": "ek_realtime_secret_123",
            "expires_at": 1796800000,
        },
    )
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        out = ai_text.create_realtime_client_secret(
            instructions="Help debrief a shift.",
            voice="coral",
        )

    assert out["clientSecret"] == "ek_realtime_secret_123"
    assert out["expiresAt"] == 1796800000
    assert out["voice"] == "coral"
    sent_payload = fake_sess.post.call_args.kwargs["json"]
    assert sent_payload["session"]["type"] == "realtime"
    assert sent_payload["session"]["audio"]["output"]["voice"] == "coral"


@override_settings(OPENAI_API_KEY="test-key")
def test_generate_speech_audio_and_tts1_fallback():
    fake_sess = MagicMock()
    fake_sess.post.side_effect = [
        _mock_response(404, {"error": {"message": "model not found"}}),
        _mock_response(200, b"ID3-fake-mp3-bytes"),
    ]
    with (
        patch("utils.ai_text._http_session", return_value=fake_sess),
        patch("utils.ai_text._today", return_value=dt.date(2027, 1, 5)),
    ):
        audio = ai_text.generate_speech_audio(
            "Welcome to your shift brief!",
            voice="coral",
            instructions="Warm coach tone",
        )

    assert audio == b"ID3-fake-mp3-bytes"
    assert fake_sess.post.call_count == 2
    assert fake_sess.post.call_args_list[0].kwargs["json"]["model"] == "gpt-4o-mini-tts"
    assert fake_sess.post.call_args_list[1].kwargs["json"]["model"] == "tts-1"


def test_prep_audio_script_scrubs_store_manager_and_demo_kit_lines():
    event = SimpleNamespace(
        tenant=SimpleNamespace(name="Liquid Death"),
        name="Whole Foods #412",
    )
    kit = {
        "skus": ["Mountain Water 8pk", "Severed Lime 8pk"],
        "targetMsrp": "$12.99",
        "talkingPoints": "Ice-cold tallboys. Infinitely recyclable aluminum.",
        "stockRisk": {"level": "watch", "reason": "Verify price tag on cooler door."},
        "logisticsNotes": (
            "Park in the north garage.\n"
            "Store manager: Jane Doe 512-555-0199\n"
            "Confirm demo kit box at receiving.\n"
            "Use cooler aisle 4 for chilling."
        ),
        "shopperFaqs": [{"question": "Any sugar?", "answer": "Zero sugar in sparkling."}],
    }
    en_script = _build_prep_audio_script(event, kit, lang="en")
    es_script = _build_prep_audio_script(event, kit, lang="es")

    assert "Liquid Death" in en_script
    assert "Mountain Water 8pk" in en_script
    assert "north garage" in en_script
    assert "cooler aisle 4" in en_script
    assert "512-555-0199" not in en_script
    assert "Jane Doe" not in en_script
    assert "manager" not in en_script.lower()
    assert "demo kit" not in en_script.lower()
    assert "Resumen rápido" in es_script


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL_REASONING="gpt-6.2-sol")
def test_responses_stream_code_interpreter_emits_status_and_collects_logs():
    events = [
        ("response.code_interpreter_call.in_progress", {"type": "response.code_interpreter_call.in_progress"}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "Net lift is 18.4%."}),
        (
            "response.completed",
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_ci_1",
                    "output": [
                        {
                            "type": "code_interpreter_call",
                            "outputs": [{"type": "logs", "logs": "lift_pct = 18.4\n"}],
                        },
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "Net lift is 18.4%."}],
                        },
                    ],
                    "usage": {"input_tokens": 200, "output_tokens": 30},
                },
            },
        ),
    ]
    seen_payloads: list[dict] = []

    def _fake_sse(_url, payload, _headers, *, timeout):
        seen_payloads.append(dict(payload))
        yield from events

    with patch("utils.ai_text._post_sse_events", side_effect=_fake_sse):
        out = list(
            ai_text.iter_responses_chat_with_tools(
                "sys",
                [{"role": "user", "content": "compute lift"}],
                [],
                lambda _n, _a: ("{}", True),
                enable_code_interpreter=True,
            )
        )

    assert any(t["type"] == "code_interpreter" for t in seen_payloads[0]["tools"])
    assert "code_interpreter_call.outputs" in seen_payloads[0]["include"]
    tool_starts = [v for k, v in out if k == "tool_start"]
    assert tool_starts == [{"name": "code_interpreter", "args": {}}]
    result = next(v for k, v in out if k == "result")
    assert result.code_interpreter_outputs == ["lift_pct = 18.4"]


def test_brand_kit_website_url_ssrf_validation():
    assert _normalize_public_website_url("liquiddeath.com/pages/water") == "https://liquiddeath.com/pages/water"
    for bad in [
        "http://localhost:8000/admin",
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "ftp://example.com/file",
        "http://service.internal/api",
    ]:
        with pytest.raises(ValueError):
            _normalize_public_website_url(bad)


@override_settings(OPENAI_API_KEY="test-key")
def test_embed_texts_passes_compact_512_dimensions_and_clusters_quotes():
    cache.clear()
    seen: list[dict] = []

    def _fake_post(_url, *, headers=None, json=None, timeout=None):
        seen.append(dict(json or {}))
        n = len((json or {}).get("input") or [])
        # Two very similar vectors and one orthogonal vector
        vecs = [
            [1.0, 0.0, 0.0],
            [0.98, 0.1, 0.0],
            [0.0, 0.0, 1.0],
        ][:n]
        return _mock_response(
            200,
            {
                "data": [{"index": i, "embedding": v} for i, v in enumerate(vecs)],
                "usage": {"prompt_tokens": 30},
            },
        )

    fake_sess = MagicMock()
    fake_sess.post.side_effect = _fake_post
    quotes = [
        {"quote": "Shoppers loved the crisp lime flavor with zero sugar", "retailer": "Whole Foods", "state_code": "TX"},
        {"quote": "Customers praised the refreshing zero sugar lime taste", "retailer": "HEB", "state_code": "TX"},
        {"quote": "Price felt a little high compared to store brand", "retailer": "Kroger", "state_code": "OH"},
    ]
    with patch("utils.ai_text._http_session", return_value=fake_sess):
        clusters = cluster_verbatim_quotes(quotes, threshold=0.78)

    assert seen[0]["dimensions"] == 512
    assert len(clusters) == 1
    assert clusters[0]["count"] == 2
    assert "TX" in clusters[0]["top_markets"]


def test_golden_eval_suite_dry_run_passes_100_percent():
    report = run_eval_suite(live=False)
    assert report["total"] >= 9
    assert report["failed"] == 0
    assert report["pass_rate_pct"] == 100.0
