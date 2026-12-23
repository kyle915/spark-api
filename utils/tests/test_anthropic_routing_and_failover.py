"""Tests for optional Anthropic Claude prose, Ask Spark streaming/tool-chat, and OpenAI<->Claude failover."""

from __future__ import annotations

import json

import pytest
from django.core.cache import cache

from utils import ai_telemetry, ai_text, anthropic_text


@pytest.fixture(autouse=True)
def _clean_cache_and_keys(settings):
    cache.clear()
    settings.OPENAI_API_KEY = "sk-openai-test"
    settings.OPENAI_MODEL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_SMALL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_REASONING = "gpt-6.2-sol"
    settings.ANTHROPIC_API_KEY = ""
    settings.ANTHROPIC_MODEL = "claude-sonnet-5-5"
    settings.ANTHROPIC_MODEL_SMALL = "claude-haiku-5-5"
    settings.ANTHROPIC_FALLBACK_MODEL = "claude-haiku-5-5"
    settings.AI_PROSE_PROVIDER = "openai"
    settings.AI_ASK_SPARK_PROVIDER = "openai"
    settings.AI_CROSS_PROVIDER_FAILOVER = True
    settings.OPENAI_DAILY_SPEND_CAP_USD = 50.0
    yield
    cache.clear()


def _anthropic_msg(
    text: str = "Crisp executive summary.",
    *,
    tool_uses: list[dict] | None = None,
    input_tokens: int = 200,
    cache_read: int = 800,
    output_tokens: int = 120,
) -> dict:
    content: list[dict] = []
    if text:
        content.append({"type": "text", "text": text})
    for tu in tool_uses or []:
        content.append(tu)
    return {
        "id": "msg_test_1",
        "type": "message",
        "role": "assistant",
        "content": content,
        "usage": {
            "input_tokens": input_tokens,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": cache_read,
            "output_tokens": output_tokens,
        },
    }


def _openai_msg(text: str = "OpenAI fallback text.") -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40},
    }


def test_unset_anthropic_key_keeps_openai_100_percent_unchanged(monkeypatch):
    seen_urls: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        seen_urls.append(url)
        return _openai_msg("Pure OpenAI reply.")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    assert anthropic_text.anthropic_configured() is False
    assert anthropic_text.should_use_anthropic_for_prose() is False
    assert anthropic_text.should_use_anthropic_for_chat() is False

    out = ai_text.generate_summary("System prompt", "User prompt")
    assert out == "Pure OpenAI reply."
    assert seen_urls == [ai_text.OPENAI_CHAT_COMPLETIONS_URL]

    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["providers"]["openaiConfigured"] is True
    assert snap["providers"]["anthropicConfigured"] is False
    assert snap["providers"]["proseProvider"] == "openai"
    assert snap["providers"]["askSparkProvider"] == "openai"


def test_default_openai_primary_even_when_anthropic_key_is_set(settings, monkeypatch):
    """OpenAI (GPT-6.3 Astra / 6.1 Terra) stays primary by default with Claude as hot failover."""
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.OPENAI_MODEL_REASONING = "gpt-6.3-astra"
    seen: list[tuple[str, str]] = []

    def fake_post(url, payload, headers, *, timeout):
        seen.append((url, payload["model"]))
        return _openai_msg("Served by GPT-6.3 Astra primary.")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    assert anthropic_text.anthropic_configured() is True
    assert anthropic_text.should_use_anthropic_for_prose() is False
    assert anthropic_text.should_use_anthropic_for_chat() is False

    out = ai_text.generate_summary("System", "Summarize Q4.", reasoning=True)
    assert out == "Served by GPT-6.3 Astra primary."
    assert seen == [(ai_text.OPENAI_CHAT_COMPLETIONS_URL, "gpt-6.3-astra")]

    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["providers"]["openaiConfigured"] is True
    assert snap["providers"]["anthropicConfigured"] is True
    assert snap["providers"]["proseProvider"] == "openai"
    assert snap["providers"]["askSparkProvider"] == "openai"


def test_claude_prose_summary_uses_prompt_caching_and_logs_telemetry(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_PROSE_PROVIDER = "anthropic"
    settings.AI_ASK_SPARK_PROVIDER = "anthropic"
    captured: list[tuple[str, dict, dict]] = []

    def fake_post(url, payload, headers, *, timeout):
        captured.append((url, payload, headers))
        return _anthropic_msg("Strong week across TX doors.", input_tokens=200, cache_read=1000, output_tokens=150)

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    long_system = "You are an Ignite Productions executive analyst. " * 30
    out = ai_text.generate_summary(long_system, "Summarize last 7 days.")
    assert out == "Strong week across TX doors."
    assert len(captured) == 1
    url, payload, headers = captured[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "sk-ant-test-key"
    assert headers["anthropic-version"] == "2023-06-01"
    assert payload["model"] == "claude-sonnet-5-5"
    assert isinstance(payload["system"], list)
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}

    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["providers"]["anthropicConfigured"] is True
    assert snap["providers"]["proseProvider"] == "anthropic"
    assert snap["providers"]["askSparkProvider"] == "anthropic"
    assert snap["inputTokens"] == 1200
    assert snap["cachedTokens"] == 1000
    assert snap["outputTokens"] == 150
    assert snap["byModel"][0]["key"] == "claude-sonnet-5-5"
    # Verify Sonnet 5.5 pricing: (200 * 2 + 1000 * 0.1 + 150 * 10) / 1e6 = 0.0020 USD
    assert snap["windowSpendUsd"] == pytest.approx(0.002, abs=0.0002)


def test_claude_small_prose_routes_to_haiku_5_5_and_falls_back_on_404(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_PROSE_PROVIDER = "anthropic"
    models_tried: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        models_tried.append(payload["model"])
        if payload["model"] == "claude-haiku-5-5":
            raise ai_text.AiUnavailable("model_not_found", status_code=404, allow_fallback=True)
        return _anthropic_msg("Short flag note.")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    out = ai_text.generate_summary("Short system", "Explain clock flag.", small=True)
    assert out == "Short flag note."
    assert models_tried == ["claude-haiku-5-5", "claude-haiku-4-5"]


def test_claude_prose_fails_over_to_openai_on_outage(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_PROSE_PROVIDER = "anthropic"
    seen_urls: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        seen_urls.append(url)
        if "anthropic.com" in url:
            raise ai_text.AiUnavailable("Anthropic overloaded", status_code=529, retryable=True, allow_fallback=False)
        return _openai_msg("Saved by OpenAI failover.")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    out = ai_text.generate_summary("System", "User")
    assert out == "Saved by OpenAI failover."
    assert seen_urls == [
        "https://api.anthropic.com/v1/messages",
        ai_text.OPENAI_CHAT_COMPLETIONS_URL,
    ]


def test_openai_primary_fails_over_to_claude_on_outage(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_PROSE_PROVIDER = "openai"
    seen_urls: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        seen_urls.append(url)
        if "openai.com" in url:
            raise ai_text.AiUnavailable("OpenAI 503", status_code=503, retryable=True, allow_fallback=False)
        return _anthropic_msg("Saved by Claude failover.")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    out = ai_text.generate_summary("System", "User")
    assert out == "Saved by Claude failover."
    assert seen_urls == [
        ai_text.OPENAI_CHAT_COMPLETIONS_URL,
        "https://api.anthropic.com/v1/messages",
    ]


def test_generate_json_stays_openai_primary_and_fails_over_to_claude(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["label"],
        "properties": {"label": {"type": "string"}},
    }
    seen_urls: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        seen_urls.append(url)
        if "openai.com" in url:
            raise ai_text.AiUnavailable("OpenAI down", status_code=503, retryable=True, allow_fallback=False)
        assert payload["tool_choice"] == {"type": "tool", "name": "classify_store"}
        return _anthropic_msg(
            "",
            tool_uses=[
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "classify_store",
                    "input": {"label": "Kroger"},
                }
            ],
        )

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    result = ai_text.generate_json(
        "Classify store", "Kroger #412", schema=schema, schema_name="classify_store"
    )
    assert result == {"label": "Kroger"}
    assert seen_urls == [
        ai_text.OPENAI_CHAT_COMPLETIONS_URL,
        "https://api.anthropic.com/v1/messages",
    ]


def test_daily_spend_cap_never_fails_over_across_providers(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    monkeypatch.setattr(ai_telemetry, "is_daily_spend_cap_exceeded", lambda: True)
    called = []

    def fake_post(*args, **kwargs):
        called.append(args[0])
        return _openai_msg("Should never run")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
        ai_text.generate_summary("System", "User")
    assert called == []


def test_claude_chat_with_tools_multi_round_and_structured_schema(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_ASK_SPARK_PROVIDER = "anthropic"
    tools = [
        ai_text.strict_function_tool(
            "get_program_kpis",
            "Fetch KPIs",
            {"properties": {"days": {"type": "integer", "description": "Lookback days"}}},
        )
    ]
    answer_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["answer", "tools_used"],
        "properties": {
            "answer": {"type": "string"},
            "tools_used": {"type": "array", "items": {"type": "string"}},
        },
    }
    call_num = 0
    payloads: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        nonlocal call_num
        call_num += 1
        payloads.append(payload)
        assert "anthropic.com" in url
        if call_num == 1:
            return _anthropic_msg(
                "",
                tool_uses=[
                    {
                        "type": "tool_use",
                        "id": "toolu_kpi_1",
                        "name": "get_program_kpis",
                        "input": {"days": 30},
                    }
                ],
            )
        return _anthropic_msg(
            "",
            tool_uses=[
                {
                    "type": "tool_use",
                    "id": "toolu_ans_1",
                    "name": "submit_chat_answer",
                    "input": {
                        "answer": "You sampled 835 consumers across 12 events.",
                        "tools_used": ["get_program_kpis"],
                    },
                }
            ],
        )

    monkeypatch.setattr(ai_text, "_post_json", fake_post)

    tool_calls_seen: list[tuple[str, dict]] = []

    def run_tool(name: str, args: dict) -> tuple[str, bool]:
        tool_calls_seen.append((name, args))
        return json.dumps({"sampled": 835, "events": 12}), True

    res = ai_text.chat_with_tools(
        [
            {"role": "system", "content": "You are Ask Spark."},
            {"role": "user", "content": "How did we do in the last 30 days?"},
        ],
        tools,
        run_tool,
        response_schema=answer_schema,
        reasoning=True,
    )
    assert res.model == "claude-sonnet-5-5"
    assert tool_calls_seen == [("get_program_kpis", {"days": 30})]
    parsed = json.loads(res.text)
    assert parsed["answer"] == "You sampled 835 consumers across 12 events."
    assert parsed["tools_used"] == ["get_program_kpis"]
    # Verify last domain tool carried prompt caching marker
    assert payloads[0]["tools"][0]["cache_control"] == {"type": "ephemeral"}


def test_claude_ask_spark_sse_streaming_with_tool_round_and_failover(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_ASK_SPARK_PROVIDER = "anthropic"
    tools = [
        ai_text.strict_function_tool(
            "top_stores",
            "Get top stores",
            {"properties": {"limit": {"type": "integer"}}},
        )
    ]
    round_num = 0

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        nonlocal round_num
        round_num += 1
        assert "anthropic.com" in url
        assert payload["stream"] is True
        if round_num == 1:
            yield ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 150, "cache_read_input_tokens": 900}}})
            yield ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_s1", "name": "top_stores", "input": {}}})
            yield ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"lim'}})
            yield ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": 'it": 3}'}})
            yield ("content_block_stop", {"type": "content_block_stop", "index": 0})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 35}})
            yield ("message_stop", {"type": "message_stop"})
        else:
            yield ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 80, "cache_read_input_tokens": 1050}}})
            yield ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
            yield ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Kroger #412 "}})
            yield ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "leads with 64 units."}})
            yield ("content_block_stop", {"type": "content_block_stop", "index": 0})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 24}})
            yield ("message_stop", {"type": "message_stop"})

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_sse)

    def run_tool(name: str, args: dict) -> tuple[str, bool]:
        assert name == "top_stores"
        assert args == {"limit": 3}
        return json.dumps({"stores": [{"name": "Kroger #412", "sold": 64}]}), True

    events = list(
        ai_text.iter_responses_chat_with_tools(
            "You are Ask Spark.",
            [{"role": "user", "content": "What are my top stores?"}],
            tools,
            run_tool,
        )
    )
    tool_starts = [v for k, v in events if k == "tool_start"]
    deltas = [v for k, v in events if k == "delta"]
    results = [v for k, v in events if k == "result"]
    assert tool_starts == [{"name": "top_stores", "args": {"limit": 3}}]
    assert deltas == ["Kroger #412 ", "leads with 64 units."]
    assert len(results) == 1
    final = results[0]
    assert isinstance(final, ai_text.ChatResult)
    assert final.model == "claude-sonnet-5-5"
    assert final.text == "Kroger #412 leads with 64 units."
    assert final.cached_tokens == 1950
    assert final.completion_tokens == 59


def test_claude_ask_spark_stream_fails_over_to_openai_before_deltas(settings, monkeypatch):
    settings.ANTHROPIC_API_KEY = "sk-ant-test-key"
    settings.AI_ASK_SPARK_PROVIDER = "anthropic"
    seen_urls: list[str] = []

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        seen_urls.append(url)
        if "anthropic.com" in url:
            raise ai_text.AiUnavailable("Anthropic 529", status_code=529, retryable=True, allow_fallback=False)
        yield ("response.output_text.delta", {"delta": "OpenAI streamed backup."})
        yield (
            "response.completed",
            {
                "response": {
                    "id": "resp_1",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "OpenAI streamed backup."}],
                        }
                    ],
                    "usage": {"input_tokens": 50, "output_tokens": 12},
                }
            },
        )

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_sse)
    events = list(
        ai_text.iter_responses_chat_with_tools(
            "You are Ask Spark.",
            [{"role": "user", "content": "Hello"}],
            [],
            lambda n, a: ("{}", True),
        )
    )
    deltas = [v for k, v in events if k == "delta"]
    final = [v for k, v in events if k == "result"][0]
    assert deltas == ["OpenAI streamed backup."]
    assert final.text == "OpenAI streamed backup."
    assert seen_urls == [
        "https://api.anthropic.com/v1/messages",
        ai_text.OPENAI_RESPONSES_URL,
    ]


def test_gpt_6_3_astra_guardrails_pricing_and_fallback_chain(settings, monkeypatch):
    from brand_chat import conf as brand_chat_conf

    settings.OPENAI_MODEL_REASONING = "gpt-6.3-astra"
    assert ai_text._model_candidates(reasoning=True)[:4] == [
        "gpt-6.3-astra",
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-6-luna",
    ]
    assert ai_text._resolve_service_tier("flex", "gpt-6.3-astra") is None
    assert ai_text._resolve_prompt_cache_retention("gpt-6.3-astra") is None
    assert ai_text._resolve_model_effort("gpt-6.3-astra", explicit_effort="none", small=False) == "low"
    assert ai_telemetry.estimate_cost_usd(
        "gpt-6.3-astra", input_tokens=1_000_000, cached_tokens=500_000, output_tokens=100_000
    ) == pytest.approx(8.2, abs=0.01)
    assert brand_chat_conf.input_price_per_million_usd("gpt-6.3-astra") == pytest.approx(8.00)
    assert brand_chat_conf.cached_input_price_per_million_usd("gpt-6.3-astra") == pytest.approx(0.40)
    assert brand_chat_conf.output_price_per_million_usd("gpt-6.3-astra") == pytest.approx(40.00)

    # Automatic step-down from gpt-6.3-astra (404) -> gpt-6.2-sol
    seen_models: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        seen_models.append(payload["model"])
        if payload["model"] == "gpt-6.3-astra":
            assert "service_tier" not in payload
            assert "prompt_cache_retention" not in payload
            raise ai_text.AiUnavailable("model_not_found", status_code=404, allow_fallback=True)
        return _openai_msg("Fallback to 6.2 Sol succeeded.")

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    out = ai_text.generate_summary("Sys", "Usr", reasoning=True, service_tier="flex")
    assert out == "Fallback to 6.2 Sol succeeded."
    assert seen_models == ["gpt-6.3-astra", "gpt-6.2-sol"]


def test_live_ai_diagnostic_probes_openai_frontier_fast_and_claude(settings, monkeypatch):
    from utils.ai_telemetry_views import run_live_ai_diagnostics

    settings.OPENAI_API_KEY = "sk-proj-1234567890abcd"
    settings.OPENAI_MODEL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_REASONING = "gpt-6.3-astra"
    settings.ANTHROPIC_API_KEY = ""

    def fake_post(url, payload, headers, *, timeout):
        assert "openai.com" in url
        return {
            "model": payload["model"],
            "choices": [{"message": {"role": "assistant", "content": "OK"}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4},
        }

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    diag = run_live_ai_diagnostics()
    assert diag["allConfiguredHealthy"] is True
    by_tier = {p["tier"]: p for p in diag["probes"]}
    assert by_tier["frontier_reasoning"]["ok"] is True
    assert by_tier["frontier_reasoning"]["resolvedModel"] == "gpt-6.3-astra"
    assert by_tier["frontier_reasoning"]["keyHint"] == "sk-pro…abcd"
    assert by_tier["fast_extraction"]["ok"] is True
    assert by_tier["fast_extraction"]["resolvedModel"] == "gpt-6.1-terra"
    assert by_tier["prose_and_chat"]["status"] == "standby"
    assert by_tier["prose_and_chat"]["configured"] is False


def test_live_ai_diagnostic_never_falls_back_to_a_closing_model(settings, monkeypatch):
    from utils import ai_telemetry_views

    settings.OPENAI_API_KEY = "sk-proj-1234567890abcd"
    settings.OPENAI_MODEL = "gpt-6.1-terra"
    settings.ANTHROPIC_API_KEY = ""
    tried: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        tried.append(payload["model"])
        raise ai_text.AiUnavailable("no", status_code=404)

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    ai_telemetry_views.run_live_ai_diagnostics()
    assert "gpt-6-luna" in tried
    assert not set(tried) & set(ai_text.MODEL_CLOSING_DATES)


def test_ai_telemetry_and_ping_urls_resolve_cleanly():
    from django.urls import resolve

    assert resolve("/api/admin/ai-telemetry").url_name == "admin-ai-telemetry"
    assert resolve("/api/admin/ai-telemetry/ping").url_name == "admin-ai-telemetry-ping"


def test_post_sse_events_decodes_utf8_even_without_charset_header(monkeypatch):
    """OpenAI sends text/event-stream without charset; requests defaults to ISO-8859-1."""
    import io

    import requests

    utf8_text = "I\u2019m Spark\u2019s Ignite Ops assistant \u2014 I don\u2019t guess."
    sse_bytes = (
        b"event: response.output_text.delta\n"
        + b"data: "
        + json.dumps(
            {"type": "response.output_text.delta", "delta": utf8_text},
            ensure_ascii=False,
        ).encode("utf-8")
        + b"\n\n"
    )

    resp = requests.Response()
    resp.status_code = 200
    resp.headers["Content-Type"] = "text/event-stream"
    # Mirror requests' RFC 2616 text/* default that previously produced mojibake.
    resp.encoding = "ISO-8859-1"
    resp.raw = io.BytesIO(sse_bytes)

    class FakeSession:
        def post(self, *args, **kwargs):
            return resp

    monkeypatch.setattr(ai_text, "_http_session", lambda: FakeSession())
    events = list(
        ai_text._post_sse_events(
            ai_text.OPENAI_RESPONSES_URL,
            {"model": "gpt-6.2-sol", "stream": True},
            {"Authorization": "Bearer sk-test"},
            timeout=10.0,
        )
    )
    assert len(events) == 1
    ev_name, payload = events[0]
    assert ev_name == "response.output_text.delta"
    assert payload["delta"] == utf8_text
    assert "\u00e2\u0080" not in payload["delta"]


def test_repair_utf8_mojibake_heals_saved_turns_and_preserves_clean_unicode():
    import datetime as dt
    from types import SimpleNamespace

    from brand_chat import schema as brand_chat_schema
    from brand_chat import service as brand_chat_service

    broken = (
        "I\u00e2\u0080\u0099m Spark\u00e2\u0080\u0099s Ignite Ops & Brand Intelligence "
        "assistant. I don\u00e2\u0080\u0099t have access \u00e2\u0080\u0094 caf\u00c3\u00a9."
    )
    expected = (
        "I\u2019m Spark\u2019s Ignite Ops & Brand Intelligence "
        "assistant. I don\u2019t have access \u2014 caf\u00e9."
    )
    assert ai_text.repair_utf8_mojibake(broken) == expected
    clean = "I\u2019m \u2022 100% \u2014 caf\u00e9"
    assert ai_text.repair_utf8_mojibake(clean) == clean

    fake_row = SimpleNamespace(
        uuid="11111111-1111-1111-1111-111111111111",
        conversation="22222222-2222-2222-2222-222222222222",
        question="What\u00e2\u0080\u0099s my top store?",
        answer=broken,
        status="answered",
        sources=[],
        links=[],
        created_at=dt.datetime(2026, 12, 12, 18, 0, tzinfo=dt.timezone.utc),
    )
    serialized = brand_chat_service.serialize_turn_dict(fake_row)
    assert serialized["question"] == "What\u2019s my top store?"
    assert serialized["answer"] == expected
    gql_turn = brand_chat_schema._turn_type(fake_row)
    assert gql_turn.question == "What\u2019s my top store?"
    assert gql_turn.answer == expected


def test_default_frontier_reasoning_model_is_gpt_6_2_sol():
    from config import settings as raw_settings

    assert raw_settings.OPENAI_MODEL_REASONING == "gpt-6.2-sol"
    summary = anthropic_text.provider_routing_summary()
    assert summary["openaiReasoningModel"] == "gpt-6.2-sol"
    # OpenAI doesn't offer Flex on the GPT-6.2 models.
    assert ai_text._resolve_service_tier("flex", "gpt-6.2-sol") is None
    assert ai_text._resolve_service_tier("flex", "gpt-6.1-terra") == "flex"
    assert ai_text._resolve_prompt_cache_retention("gpt-6.2-sol") == "24h"




