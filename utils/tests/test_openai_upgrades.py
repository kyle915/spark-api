"""Tests for Phase 1 & Phase 2 OpenAI API upgrades across spark-api.

Covers:
- Connection-pooled requests.Session reuse
- Smart 429/5xx exponential backoff retries on the SAME model (no accidental
  gpt-4o-mini downgrade on transient errors), while 404/model errors still fall back
- Explicit vision detail ("high" / "low") and cached/reasoning token telemetry
- service_tier="flex" gating and automatic strip-and-retry on flex rejection
- OPENAI_MODEL_REASONING (gpt-6.2-sol) tier routing & fallback chain
- chat_with_tools tool_reasoning_effort="low" on initial tool-dispatch round
- brand_chat model-aware pricing with cached input token discount
- receipts.ocr OpenAI structured vision primary + GCP Vision fallback
- Responses API web_search in sales_assist.research
- Responses API multi-round SSE streaming (iter_responses_chat_with_tools)
- product_knowledge.retrieval hybrid BM25 + cached semantic embeddings
"""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import override_settings

from brand_chat import conf as brand_chat_conf
from brand_chat import service as brand_chat_service
from product_knowledge import retrieval
from receipts import ocr as receipts_ocr
from sales_assist import guards as sa_guards
from sales_assist import research as sa_research
from utils import ai_text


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


def _chat_reply(
    content: str,
    *,
    model: str = "gpt-6.1-terra",
    prompt_tokens: int = 500,
    completion_tokens: int = 120,
    cached_tokens: int = 200,
    reasoning_tokens: int = 40,
) -> dict:
    return {
        "model": model,
        "choices": [{"message": {"content": content}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
            "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
        },
    }


def test_http_session_reuses_pooled_singleton():
    s1 = ai_text._http_session()
    s2 = ai_text._http_session()
    assert s1 is s2
    assert "https://" in s1.adapters


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_transient_429_retries_same_model_without_downgrade():
    fake_sess = MagicMock()
    fake_sess.post.side_effect = [
        _mock_response(429, {"error": {"message": "rate limit"}}, headers={"Retry-After": "0.1"}),
        _mock_response(200, _chat_reply("Recovered on terra")),
    ]
    with (
        patch("utils.ai_text._http_session", return_value=fake_sess),
        patch("utils.ai_text.time.sleep") as mock_sleep,
    ):
        text = ai_text.generate_summary("sys", "usr")

    assert text == "Recovered on terra"
    assert fake_sess.post.call_count == 2
    models_sent = [c.kwargs["json"]["model"] for c in fake_sess.post.call_args_list]
    assert models_sent == ["gpt-6.1-terra", "gpt-6.1-terra"]
    assert mock_sleep.call_count == 1


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_exhausted_503_does_not_silently_downgrade_to_mini():
    fake_sess = MagicMock()
    fake_sess.post.side_effect = [
        _mock_response(503, {"error": {"message": "overloaded"}}),
        _mock_response(503, {"error": {"message": "overloaded"}}),
        _mock_response(503, {"error": {"message": "overloaded"}}),
    ]
    with (
        patch("utils.ai_text._http_session", return_value=fake_sess),
        patch("utils.ai_text.time.sleep"),
    ):
        with pytest.raises(ai_text.AiUnavailable) as exc_info:
            ai_text.generate_summary("sys", "usr")

    assert exc_info.value.allow_fallback is False
    models_sent = [c.kwargs["json"]["model"] for c in fake_sess.post.call_args_list]
    assert models_sent == ["gpt-6.1-terra", "gpt-6.1-terra", "gpt-6.1-terra"]
    assert "gpt-4o-mini" not in models_sent


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_MODEL_REASONING="gpt-6.2-sol",
)
def test_reasoning_tier_falls_back_through_chain_on_404():
    seen: list[str] = []

    def fake_post(url, payload, headers, *, timeout):
        seen.append(payload["model"])
        if payload["model"] == "gpt-6.2-sol":
            raise ai_text.AiUnavailable("model not found", status_code=404, allow_fallback=True)
        return _chat_reply("Answer from terra", model=payload["model"])

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        out = ai_text.generate_summary("sys", "usr", reasoning=True)

    assert out == "Answer from terra"
    assert seen == ["gpt-6.2-sol", "gpt-6.1-terra"]


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_vision_detail_and_token_telemetry_meta():
    seen: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        seen.append(payload)
        return _chat_reply(
            '{"ok": true}',
            prompt_tokens=800,
            completion_tokens=90,
            cached_tokens=300,
            reasoning_tokens=25,
        )

    meta_high: dict = {}
    with patch("utils.ai_text._post_json", side_effect=fake_post):
        res_high = ai_text.generate_vision_json(
            "sys",
            "usr",
            image_bytes=b"\xff\xd8\xff",
            content_type="image/jpeg",
            schema={"type": "object"},
            detail="high",
            reasoning_effort="low",
            meta=meta_high,
        )
        res_low = ai_text.generate_vision_json(
            "sys",
            "usr",
            image_bytes=b"\xff\xd8\xff",
            content_type="image/jpeg",
            schema={"type": "object"},
            small=True,
            detail="low",
            service_tier="flex",
        )

    assert res_high == {"ok": True}
    assert res_low == {"ok": True}
    assert seen[0]["messages"][1]["content"][1]["image_url"]["detail"] == "high"
    assert seen[0]["reasoning_effort"] == "low"
    assert meta_high["cached_tokens"] == 300
    assert meta_high["reasoning_tokens"] == 25
    assert seen[1]["messages"][1]["content"][1]["image_url"]["detail"] == "low"
    assert seen[1]["service_tier"] == "flex"


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_FLEX_TIER_ENABLED=True,
)
def test_flex_tier_automatically_retries_on_auto_when_rejected():
    payloads: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        payloads.append(dict(payload))
        if payload.get("service_tier") == "flex":
            raise ai_text.AiUnavailable(
                "AI service error (HTTP 503): flex capacity unavailable",
                retryable=True,
                status_code=503,
                allow_fallback=False,
            )
        return _chat_reply('{"ok": true}')

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        out = ai_text.generate_json(
            "sys",
            "usr",
            schema={"type": "object"},
            service_tier="flex",
        )

    assert out == {"ok": True}
    assert len(payloads) == 2
    assert payloads[0]["service_tier"] == "flex"
    assert "service_tier" not in payloads[1]
    assert payloads[1]["model"] == "gpt-6.1-terra"


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_MODEL_REASONING="gpt-6.2-sol",
)
def test_chat_with_tools_uses_reasoning_model_low_tool_effort_and_tracks_cached_tokens():
    sent: list[dict] = []
    replies = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "ping", "arguments": "{}"},
                            }
                        ],
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 50,
                "prompt_tokens_details": {"cached_tokens": 600},
                "completion_tokens_details": {"reasoning_tokens": 10},
            },
        },
        _chat_reply(
            '{"answer": "Done", "used_tools": ["ping"]}',
            model="gpt-6.2-sol",
            prompt_tokens=1400,
            completion_tokens=100,
            cached_tokens=900,
            reasoning_tokens=30,
        ),
    ]

    def fake_post(url, payload, headers, *, timeout):
        sent.append(dict(payload))
        return replies.pop(0)

    tools = [ai_text.strict_function_tool("ping", "Ping", {"properties": {}})]
    with patch("utils.ai_text._post_json", side_effect=fake_post):
        res = ai_text.chat_with_tools(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            tools,
            lambda _n, _a: ('{"ok": true}', True),
            reasoning=True,
            tool_reasoning_effort="low",
        )

    assert res.model == "gpt-6.2-sol"
    assert res.prompt_tokens == 2400
    assert res.completion_tokens == 150
    assert res.cached_tokens == 1500
    assert res.reasoning_tokens == 40
    assert sent[0]["model"] == "gpt-6.2-sol"
    assert sent[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in sent[1]


def test_brand_chat_pricing_discounts_cached_tokens_and_supports_models():
    uncached_cost = brand_chat_service.cost_micro_usd(
        10_000, 1_000, cached_tokens=0, model="gpt-6.2-sol"
    )
    cached_cost = brand_chat_service.cost_micro_usd(
        10_000, 1_000, cached_tokens=8_000, model="gpt-6.2-sol"
    )
    assert cached_cost < uncached_cost
    # Backward-compatible 2-arg call still works
    assert brand_chat_service.cost_micro_usd(1_000, 200) > 0
    assert brand_chat_conf.cached_input_price_per_million_usd("gpt-6.2-sol") == pytest.approx(0.20)
    assert brand_chat_conf.input_price_per_million_usd("gpt-6.2-sol") == pytest.approx(2.00)


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_consumer_receipts_ocr_prefers_openai_and_falls_back_to_gcp_vision():
    seen: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        seen.append(payload)
        return _chat_reply(
            json.dumps(
                {
                    "isReceipt": True,
                    "merchant": "Whole Foods Market",
                    "total": 14.98,
                    "purchaseDate": "2026-12-05",
                    "rawText": "WHOLE FOODS MARKET\nLIQUID DEATH 12PK 14.98\nTOTAL 14.98",
                }
            )
        )

    with (
        patch("utils.ai_text._post_json", side_effect=fake_post),
        patch("receipts.ocr._vision_text") as gcp_vision,
    ):
        res = receipts_ocr.run_ocr(b"\xff\xd8\xff\xe0fakejpeg")

    assert res.ok is True
    assert res.store == "Whole Foods Market"
    assert res.amount == Decimal("14.98")
    assert str(res.purchase_date) == "2026-12-05"
    assert "LIQUID DEATH" in res.text
    assert seen[0]["messages"][1]["content"][1]["image_url"]["detail"] == "high"
    assert seen[0]["reasoning_effort"] == "low"
    gcp_vision.assert_not_called()

    # When OpenAI returns nothing usable, fallback to GCP Vision succeeds.
    with (
        patch("utils.ai_text._post_json", side_effect=ai_text.AiUnavailable("down", allow_fallback=False)),
        patch(
            "receipts.ocr._vision_text",
            return_value="H-E-B\nTOTAL 9.50\n12/06/2026",
        ) as gcp_vision_fb,
    ):
        fb = receipts_ocr.run_ocr(b"\xff\xd8\xff\xe0fakejpeg")

    assert fb.ok is True
    assert fb.store == "H-E-B"
    assert fb.amount == Decimal("9.50")
    assert gcp_vision_fb.call_count == 1


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    SALES_ASSIST_WEB_SEARCH_ENABLED=True,
)
def test_sales_assist_research_uses_responses_web_search_and_captures_citations():
    seen: list[tuple[str, dict]] = []

    def fake_post(url, payload, headers, *, timeout):
        seen.append((url, payload))
        return {
            "id": "resp_123",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps(
                                {
                                    "is_consumer_brand": True,
                                    "category": "functional soda",
                                    "what_they_sell": "Prebiotic craft sodas.",
                                    "products": ["Citrus Pop"],
                                    "retailers": ["Sprouts", "Whole Foods"],
                                    "recent_news": ["Launched in 400 Sprouts stores in Q4 2026"],
                                    "regions": ["CA", "TX"],
                                }
                            ),
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "url": "https://bevnet.com/news/citrus-pop-sprouts",
                                }
                            ],
                        }
                    ],
                }
            ],
            "usage": {"input_tokens": 400, "output_tokens": 120},
        }

    lead = {
        "id": "lead_web1",
        "display_name": "Citrus Pop Soda",
        "url": "",  # No website in Close — web_search still researches it!
        "description": "",
        "contacts": [],
        "custom": {},
    }
    with patch("utils.ai_text._post_json", side_effect=fake_post):
        packet = sa_research.research_lead(lead, sa_guards.AiBudget(max_calls=3))

    assert packet["error"] == ""
    assert packet["summary"]["is_consumer_brand"] is True
    assert packet["summary"]["retailers"] == ["Sprouts", "Whole Foods"]
    assert "https://bevnet.com/news/citrus-pop-sprouts" in packet["sources"]
    assert seen[0][0] == ai_text.OPENAI_RESPONSES_URL
    assert seen[0][1]["tools"] == [{"type": "web_search"}]


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_MODEL_REASONING="gpt-6.2-sol",
)
def test_responses_sse_streaming_chains_tools_and_emits_deltas():
    sent: list[dict] = []

    def fake_sse(url, payload, headers, *, timeout):
        assert url == ai_text.OPENAI_RESPONSES_URL
        sent.append(dict(payload))
        if "previous_response_id" not in payload:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_round_1",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_kpi_1",
                                "name": "get_program_kpis",
                                "arguments": "{}",
                            }
                        ],
                        "usage": {
                            "input_tokens": 800,
                            "output_tokens": 30,
                            "input_tokens_details": {"cached_tokens": 500},
                        },
                    }
                },
            )
        else:
            yield ("response.output_text.delta", {"delta": "You sampled "})
            yield ("response.output_text.delta", {"delta": "420 consumers."})
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_round_2",
                        "output_text": "You sampled 420 consumers.",
                        "usage": {
                            "input_tokens": 1100,
                            "output_tokens": 45,
                            "input_tokens_details": {"cached_tokens": 750},
                            "output_tokens_details": {"reasoning_tokens": 15},
                        },
                    }
                },
            )

    tools = [ai_text.strict_function_tool("get_program_kpis", "KPIs", {"properties": {}})]
    deltas: list[str] = []
    started_tools: list[str] = []
    with patch("utils.ai_text._post_sse_events", side_effect=fake_sse):
        res = ai_text.stream_responses_chat_with_tools(
            "System instructions",
            [{"role": "user", "content": "How many sampled?"}],
            tools,
            lambda _n, _a: ('{"consumers_sampled": 420}', True),
            on_tool_start=lambda name, _args: started_tools.append(name),
            on_text_delta=deltas.append,
        )

    assert started_tools == ["get_program_kpis"]
    assert deltas == ["You sampled ", "420 consumers."]
    assert res.text == "You sampled 420 consumers."
    assert res.model == "gpt-6.2-sol"
    assert res.cached_tokens == 1250
    assert res.reasoning_tokens == 15
    assert sent[0]["reasoning"] == {"effort": "low"}
    assert sent[1]["previous_response_id"] == "resp_round_1"
    assert sent[1]["input"][0]["type"] == "function_call_output"


class _DummySource:
    def __init__(self, sid: int, title: str, url: str, text: str, website: bool = True):
        self.id = sid
        self.title = title
        self.url = url
        self.ref = url
        self.text = text
        self.is_website = website

    def get_kind_display(self):
        return "Document"


@override_settings(
    OPENAI_API_KEY="test-key",
    PRODUCT_KNOWLEDGE_HYBRID_EMBEDDINGS=True,
)
def test_product_knowledge_hybrid_embeddings_recovers_paraphrases_and_caches():
    cache.clear()
    sources = [
        _DummySource(1, "About", "https://brand.test/about", "Founded in Austin in 2021."),
        _DummySource(
            2,
            "OG Luxe",
            "https://brand.test/products/og",
            "150mg natural caffeine from green tea extract.",
        ),
        _DummySource(
            3,
            "Mango Chill",
            "https://brand.test/products/mango",
            "Plant-based vegan formulation with zero dairy.",
        ),
    ]

    # Exact lexical query stays on 0ms BM25 (no embeddings API call).
    with patch("utils.ai_text.embed_texts") as mock_embed:
        exact = retrieval.top_chunks(sources, "How much caffeine is in OG Luxe?")
    assert exact[0].source_id == 2
    mock_embed.assert_not_called()

    # Paraphrased query ("keep me awake") has 0 BM25 overlap -> triggers cached embeddings.
    embed_calls: list[list[str]] = []

    def fake_embed(texts, *, model=None, timeout=15.0):
        embed_calls.append(list(texts))
        vecs = []
        for t in texts:
            low = t.lower()
            if "awake" in low or "energy" in low or "caffeine" in low:
                vecs.append([1.0, 0.0, 0.0])
            elif "animal" in low or "vegan" in low:
                vecs.append([0.0, 1.0, 0.0])
            else:
                vecs.append([0.0, 0.0, 1.0])
        return vecs, "text-embedding-3-small"

    with patch("utils.ai_text.embed_texts", side_effect=fake_embed):
        paraphrased = retrieval.top_chunks(sources, "Will this keep me awake?")
        # Second paraphrased query reuses cached chunk vectors -> embeds ONLY the query!
        second = retrieval.top_chunks(sources, "Is it free of animal ingredients?")

    assert paraphrased[0].source_id == 2
    assert second[0].source_id == 3
    assert len(embed_calls[0]) == 4  # 1 query + 3 uncached chunks
    assert len(embed_calls[1]) == 1  # only the new query; all 3 chunks came from cache!


def test_brand_chat_stream_view_sse_frames_and_auth():
    import asyncio
    from types import SimpleNamespace

    from django.test import AsyncRequestFactory

    from brand_chat import views as bc_views

    rf = AsyncRequestFactory()
    # Unauthenticated -> 401
    req_anon = rf.post(
        "/api/brand-chat/stream",
        data=json.dumps({"tenantId": "1", "question": "How did we do?"}),
        content_type="application/json",
    )
    req_anon.user = SimpleNamespace(is_authenticated=False)
    with patch("brand_chat.views._authenticated_user", return_value=None):
        resp_401 = asyncio.run(bc_views.brand_chat_stream(req_anon))
    assert resp_401.status_code == 401

    # Authenticated -> SSE status + delta + done, gzip bypassed
    req_ok = rf.post(
        "/api/brand-chat/stream",
        data=json.dumps({"tenantId": "42", "question": "How did we do?"}),
        content_type="application/json",
        HTTP_ACCEPT_ENCODING="gzip, br",
    )
    fake_user = SimpleNamespace(pk=7, is_authenticated=True)
    fake_tenant = SimpleNamespace(id=42, name="Alpha Brew")

    def fake_ask_stream(
        _user, _tenant, _q, _convo, *, current_path=None, ops_mode=False, states=None, chains=None
    ):
        yield ("status", {"stage": "tool", "tool": "get_program_kpis", "label": "Reading Program KPIs…"})
        yield ("delta", {"text": "You sampled 100 consumers."})
        yield (
            "done",
            {
                "ok": True,
                "reason": None,
                "conversationId": "c-1",
                "questionsLeftThisHour": 19,
                "turn": {
                    "id": "t-1",
                    "conversationId": "c-1",
                    "question": "How did we do?",
                    "answer": "You sampled 100 consumers.",
                    "status": "answered",
                    "sources": [],
                    "links": [],
                    "createdAt": "2026-12-07T00:00:00+00:00",
                },
            },
        )

    async def _run_stream():
        resp = await bc_views.brand_chat_stream(req_ok)
        if getattr(resp, "is_async", False):
            chunks = [part async for part in resp.streaming_content]
            body = b"".join(chunks).decode("utf-8")
        else:
            body = b"".join(resp.streaming_content).decode("utf-8")
        return resp, body

    with (
        patch("brand_chat.views._authenticated_user", return_value=fake_user),
        patch("brand_chat.service.resolve_tenant", return_value=fake_tenant),
        patch("brand_chat.service.ask_stream", side_effect=fake_ask_stream),
    ):
        resp_200, payload_text = asyncio.run(_run_stream())

    assert resp_200.status_code == 200
    assert resp_200.is_async is True
    assert resp_200["Content-Type"].startswith("text/event-stream")
    assert resp_200["X-Accel-Buffering"] == "no"
    assert "HTTP_ACCEPT_ENCODING" not in req_ok.META
    assert "event: status" in payload_text
    assert "event: delta" in payload_text
    assert "event: done" in payload_text
    assert "You sampled 100 consumers." in payload_text
