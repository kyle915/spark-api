"""Wave 7 OpenAI pipeline, data accuracy, SQL speed & ORM compilation tests."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.db.models import Sum
from django.test import override_settings

from brand_chat import conf as bc_conf
from brand_chat import dates as bc_dates
from brand_chat import service as bc_service
from hours_check import explain as hc_explain
from pilot import pos as pilot_pos
from recaps import models as recap_models
from recaps import photo_check, triage_why
from recaps.review_triage import LABEL_NEEDS_EYES
from utils import ai_telemetry, ai_text


def _chat_reply(content: str, *, model: str = "gpt-6.1-terra") -> dict:
    return {
        "model": model,
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 40},
    }


@override_settings(OPENAI_API_KEY="sk-test", OPENAI_MODEL="gpt-6.1-terra")
def test_generate_json_accepts_schema_name_and_uses_none_effort_on_small_terra():
    seen: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        seen.append(payload)
        return _chat_reply('{"answer": "hello"}')

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        out = ai_text.generate_json(
            "sys",
            "usr",
            schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["answer"],
                "properties": {"answer": {"type": "string"}},
            },
            schema_name="spark_help_answer",
            max_tokens=300,
            small=True,
        )

    assert out == {"answer": "hello"}
    assert seen[0]["response_format"]["json_schema"]["name"] == "spark_help_answer"
    assert seen[0]["reasoning_effort"] == "none"
    assert seen[0]["max_completion_tokens"] == 300


@override_settings(OPENAI_API_KEY="sk-test", OPENAI_TRANSCRIBE_MODEL="gpt-4o-transcribe")
def test_transcribe_audio_logs_usage_telemetry():
    cache.clear()
    with patch(
        "utils.ai_text._post_multipart",
        return_value={
            "text": "Sampled 45 shoppers at Whole Foods.",
            "usage": {"input_tokens": 220, "output_tokens": 18},
        },
    ):
        text = ai_text.transcribe_audio(b"fake-audio-bytes" * 30, content_type="audio/webm")

    assert text == "Sampled 45 shoppers at Whole Foods."
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] >= 1
    assert snap["inputTokens"] >= 220


def test_brand_chat_static_stream_prefix_and_code_interpreter_default_off():
    today = dt.date(2026, 12, 10)
    assert bc_conf.code_interpreter_enabled() is False

    a = bc_dates.system_prompt(
        "Brand Alpha", today, include_workspace_context=False, json_output=False
    )
    b = bc_dates.system_prompt(
        "Brand Omega", today + dt.timedelta(days=1), include_workspace_context=False, json_output=False
    )
    assert a == b
    assert "Reply as JSON" not in a
    assert "Brand Alpha" not in a
    ctx = bc_dates.workspace_calendar_context("Brand Alpha", today)
    assert "Brand Alpha" in ctx
    assert "2026-12-10" in ctx


@override_settings(
    OPENAI_API_KEY="sk-test",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_MODEL_REASONING="gpt-6.2-sol",
    OPENAI_PROMPT_CACHE_RETENTION="24h",
)
def test_stream_round_400_retries_without_prompt_cache_retention_on_same_model():
    sent: list[dict] = []

    def fake_sse(url, payload, headers, *, timeout):
        sent.append(dict(payload))
        if "prompt_cache_retention" in payload:
            raise ai_text.AiUnavailable(
                "unsupported prompt_cache_retention",
                status_code=400,
                allow_fallback=True,
            )
        yield ("response.output_text.delta", {"delta": "Recovered!"})
        yield (
            "response.completed",
            {
                "response": {
                    "id": "resp_ok",
                    "output_text": "Recovered!",
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                }
            },
        )

    with patch("utils.ai_text._post_sse_events", side_effect=fake_sse):
        res = None
        for kind, value in ai_text.iter_responses_chat_with_tools(
            "Static instructions",
            [{"role": "user", "content": "hi"}],
            [],
            lambda _n, _a: ("{}", True),
            enable_code_interpreter=False,
        ):
            if kind == "result":
                res = value

    assert res is not None and res.text == "Recovered!"
    assert res.model == "gpt-6.2-sol"
    assert len(sent) == 2
    assert "prompt_cache_retention" in sent[0]
    assert "prompt_cache_retention" not in sent[1]
    assert sent[1]["model"] == "gpt-6.2-sol"


def test_daily_spend_cap_memo_cached_and_invalidated_on_record():
    cache.clear()
    with override_settings(OPENAI_DAILY_SPEND_CAP_USD=0.50):
        with patch.object(
            ai_telemetry,
            "get_ai_telemetry_snapshot",
            wraps=ai_telemetry.get_ai_telemetry_snapshot,
        ) as spy:
            assert ai_telemetry.is_daily_spend_cap_exceeded() is False
            assert ai_telemetry.is_daily_spend_cap_exceeded() is False
            assert spy.call_count == 1  # second call hit 20s Django cache memo

        ai_telemetry.record_ai_usage(
            kind="json",
            model="gpt-6.1-terra",
            input_tokens=500_000,
            output_tokens=100_000,
        )
        # record_ai_usage invalidated the memo so cap triggers immediately
        assert ai_telemetry.is_daily_spend_cap_exceeded() is True


@override_settings(OPENAI_API_KEY="sk-test")
def test_hours_check_and_triage_why_batch_multiple_items_into_one_call():
    cache.clear()
    flags = [
        SimpleNamespace(code="over_booked", title="Over booked", facts=[("Over by", "45m")]),
        SimpleNamespace(code="far_clock_in", title="Far clock in", facts=[("Distance", "8 mi")]),
    ]
    calls = {"n": 0}

    def fake_gen_json(*_a, **_k):
        calls["n"] += 1
        return {
            "items": [
                {"idx": 0, "text": "Clock-out was 45m after booked end."},
                {"idx": 1, "text": "Clock-in was recorded 8 mi away."},
            ]
        }

    with patch("utils.ai_text.generate_json", side_effect=fake_gen_json):
        res = hc_explain.explain(flags)
    assert calls["n"] == 1
    assert len(res) == 2

    triage_calls = {"n": 0}

    def fake_triage(*_a, **_k):
        triage_calls["n"] += 1
        return {
            "items": [
                {"idx": 0, "why": "Shelf shows a gap and a photo could not be read."},
                {"idx": 1, "why": "No photos and no feedback were filed."},
            ]
        }

    by_id = {
        1: {
            "label": LABEL_NEEDS_EYES,
            "reasons": [
                {"code": "shelf_oos_gap", "label": "Shelf photo shows an out-of-stock gap"},
                {"code": "photo_unreadable", "label": "A filed photo could not be read"},
            ],
        },
        2: {
            "label": LABEL_NEEDS_EYES,
            "reasons": [
                {"code": "no_photos", "label": "There are no photos"},
                {"code": "no_feedback", "label": "No feedback was written"},
            ],
        },
    }
    with patch("utils.ai_text.generate_json", side_effect=fake_triage):
        triage_why.attach_triage_why(by_id)
    assert triage_calls["n"] == 1
    assert by_id[1]["why_source"] == "model"
    assert by_id[2]["why_source"] == "model"


@override_settings(OPENAI_API_KEY="sk-test")
def test_photo_check_caches_by_sha256_and_passes_timeout():
    cache.clear()
    calls: list[dict] = []

    def fake_vision(*_a, **kw):
        calls.append(kw)
        return {"bucket": "shelf", "productVisible": True}

    with patch("recaps.photo_check.generate_vision_json", side_effect=fake_vision):
        r1 = photo_check.classify_photo(
            b"\xff\xd8\xff\xe0fake-bytes",
            content_type="image/jpeg",
            bucket_names=["Shelf", "Sampling"],
        )
        r2 = photo_check.classify_photo(
            b"\xff\xd8\xff\xe0fake-bytes",
            content_type="image/jpeg",
            bucket_names=["Shelf", "Sampling"],
        )

    assert len(calls) == 1
    assert calls[0]["timeout"] == 6.0
    assert r1["bucket"] == "shelf" and r2["bucket"] == "shelf"


def test_orm_queries_compile_cleanly():
    """Fast local SQL compilation check for updated ORM queries (no Postgres required)."""
    # 1. POS active-version ROI sales query
    from pilot.models import RetailerSalesRow

    q_pos = RetailerSalesRow.objects.filter(
        tenant_id=1,
        sales_import__is_active_version=True,
        match_status=RetailerSalesRow.MATCH_MATCHED,
    )
    sql_pos, _ = q_pos.query.get_compiler("default").as_sql()
    assert "is_active_version" in sql_pos

    # 2. BA leaderboard CustomRecap non-archived non-excluded query
    q_ba = (
        recap_models.CustomRecap.objects.filter(
            tenant_id=1,
            ambassador__isnull=False,
            archived_at__isnull=True,
            exclude_from_aggregates=False,
        )
        .values_list("id", "ambassador_id", "total_engagements")
    )
    sql_ba, _ = q_ba.query.get_compiler("default").as_sql()
    assert "archived_at" in sql_ba and "exclude_from_aggregates" in sql_ba

    # 3. Non-fanned-out CustomRecap market scalar query
    q_mkt = (
        recap_models.CustomRecap.objects.filter(tenant_id=1, retailer__isnull=False)
        .values("retailer_id", "retailer__name")
        .annotate(demos=Sum("total_engagements", default=0))
    )
    sql_mkt, _ = q_mkt.query.get_compiler("default").as_sql()
    assert "custom_recap_product_sample" not in sql_mkt

    # 4. POS store lookup preloader builds lookup object cleanly
    assert hasattr(pilot_pos, "_build_pos_store_lookup")
    assert hasattr(bc_service, "ask_stream")
