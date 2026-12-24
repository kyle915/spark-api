"""AI spending: the saved split by feature, model, provider and brand, the
prices, the daily warning and stop, and the once-a-day staff alerts."""

from __future__ import annotations

import datetime as dt
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone

from brand_chat import conf as brand_chat_conf
from digest.models import BackendErrorEvent
from recaps import recap_precheck
from tenants.models import Tenant
from tenants.tests.base import ensure_role
from utils import ai_telemetry, ai_text, anthropic_text, batch_jobs
from utils.abuse.models import UsageBucket
from utils.error_monitor import report_backend_error

pytestmark = pytest.mark.django_db(transaction=True)

LIMITS = {"OPENAI_DAILY_SPEND_WARN_USD": 5.0, "OPENAI_DAILY_SPEND_CAP_USD": 10.0}


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    ai_telemetry._alert_checked_at.clear()
    yield
    cache.clear()
    ai_telemetry._alert_checked_at.clear()


def _module(name: str):
    """A function that lives in module ``name`` and calls ``run()``, the way a
    Spark feature calls the AI helpers."""
    scope: dict[str, Any] = {"__name__": name}
    exec("def feature(run, tenant_id=None):\n    return run()\n", scope)
    return scope["feature"]


# The two ways utils.ai_text records a call. They live in that module's name so
# the code under test sees the same callers it sees in production.
_AI_TEXT: dict[str, Any] = {
    "__name__": "utils.ai_text",
    "record_usage": ai_telemetry.record_ai_usage,
    "record_event": ai_telemetry.record_ai_event,
}
exec(
    """
class Failed(Exception):
    pass

def usage(**kwargs):
    return record_usage(**kwargs)

def failure(reason, **kwargs):
    try:
        exc = Failed()
        exc.kind = reason  # what AiUnavailable carries
        raise exc
    except Failed:
        record_event(**kwargs)
""",
    _AI_TEXT,
)
_ai_usage = _AI_TEXT["usage"]
_ai_failure = _AI_TEXT["failure"]


def _brand(name: str) -> Tenant:
    role = ensure_role("Spark Admin", slug="spark-admin")
    owner = get_user_model().objects.create(username="owner", email="owner@example.com", role=role)
    return Tenant.objects.create(name=name, created_by=owner)


def _spend(usd: float) -> None:
    ai_telemetry.record_ai_usage(kind="seed", model="gpt-6.1-terra", cost_override_usd=usd)


# ─── The saved split ────────────────────────────────────────────────


def test_split_by_feature_model_provider_and_brand_survives_a_restart():
    brand = _brand("Fizz Co")
    receipts = _module("recaps.receipt_reader")
    receipts(
        partial(
            _ai_usage,
            kind="vision",
            model="gpt-6.1-terra",
            input_tokens=1_000_000,
            cached_tokens=400_000,
            output_tokens=100_000,
            reasoning_tokens=7,
            service_tier="flex",
            latency_ms=900,
        ),
        tenant_id=brand.id,
    )
    receipts(
        partial(_ai_usage, kind="vision", model="gpt-6.1-terra", input_tokens=1_000_000),
        tenant_id=brand.id,
    )
    _module("brand_chat.service")(
        partial(_ai_usage, kind="chat_tools", model="claude-sonnet-5-5", output_tokens=100_000)
    )
    before = ai_telemetry.get_ai_telemetry_snapshot(hours=24)

    cache.clear()  # what a restart does in production
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)

    flex_call = (600_000 * 1.00 + 400_000 * 0.05 + 100_000 * 5.00) / 1_000_000 / 2
    assert snap["calls"] == snap["recordedCalls"] == 3
    assert snap["unrecordedCalls"] == 0 and snap["unrecordedSpendUsd"] == 0
    assert snap["windowSpendUsd"] == pytest.approx(flex_call + 1.00 + 1.00)
    assert (snap["inputTokens"], snap["cachedTokens"]) == (2_000_000, 400_000)
    assert (snap["outputTokens"], snap["reasoningTokens"]) == (200_000, 7)
    assert snap["flexCalls"] == 1
    assert snap["avgLatencyMs"] == 300
    features = {r["key"]: r for r in snap["byFeature"]}
    assert features["receipt_reading"]["calls"] == 2
    assert features["receipt_reading"]["spendUsd"] == pytest.approx(flex_call + 1.00)
    assert features["ask_spark"]["calls"] == 1
    assert {r["key"]: r["calls"] for r in snap["byModel"]} == {
        "gpt-6.1-terra": 2,
        "claude-sonnet-5-5": 1,
    }
    assert {r["key"]: r["calls"] for r in snap["byProvider"]} == {"openai": 2, "anthropic": 1}
    assert {r["key"]: r["calls"] for r in snap["byTenant"]} == {
        f"{brand.id}:Fizz Co": 2,
        "platform": 1,
    }
    # The same numbers as before the restart, not a mix of the two copies.
    assert before["byFeature"] == snap["byFeature"]
    assert before["calls"] == snap["calls"]


def test_a_call_costs_one_statement_and_keeps_the_total_row():
    with CaptureQueriesContext(connection) as queries:
        _ai_usage(kind="json", model="gpt-6.1-terra", input_tokens=2_000_000)
    assert len(queries) == 1
    total = UsageBucket.objects.get(operation=ai_telemetry._DB_SPEND_OPERATION)
    assert (total.request_count, total.response_bytes) == (1, 2_000_000)
    assert total.user_agents == []
    with CaptureQueriesContext(connection) as queries:
        _ai_failure("outage", model="gpt-6.1-terra", error=True)
    assert len(queries) == 1
    total.refresh_from_db()
    assert (total.request_count, total.response_bytes) == (1, 2_000_000)
    assert ai_telemetry._read_db_spend_usd(hours=24) == (2.0, 1)


def test_calls_from_before_the_split_was_saved_are_counted_as_not_recorded():
    ai_telemetry._persist_spend_to_db(3.0)  # what today's live code writes
    ai_telemetry._persist_spend_to_db(1.5)
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 2 and snap["recordedCalls"] == 0
    assert snap["unrecordedCalls"] == 2
    assert snap["unrecordedSpendUsd"] == pytest.approx(4.5)
    assert snap["detailSince"] is None and snap["byFeature"] == []

    _ai_usage(kind="json", model="gpt-6.1-terra", input_tokens=1_000_000)
    _ai_usage(kind="moderation", model="omni-moderation-latest")  # free
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 4 and snap["recordedCalls"] == 2
    assert snap["unrecordedCalls"] == 2
    assert snap["unrecordedSpendUsd"] == pytest.approx(4.5)
    assert snap["windowSpendUsd"] == pytest.approx(5.5)
    assert snap["detailSince"]


def test_ask_spark_averages_only_cover_the_saved_period():
    from brand_chat.models import BrandChatTurn
    from utils.ai_telemetry_views import build_ask_spark_quality_rollup

    brand = _brand("Fizz Co")
    turns = [
        BrandChatTurn.objects.create(
            tenant=brand, user=brand.created_by, conversation=uuid4(), prompt_tokens=5000
        )
        for _ in range(3)
    ]
    # Asked before the split was saved: nothing is known about its tokens.
    BrandChatTurn.objects.filter(pk=turns[0].pk).update(
        created_at=timezone.now() - dt.timedelta(days=3)
    )
    before = build_ask_spark_quality_rollup(days=7)
    assert before["tokensRecorded"] is False

    ask_spark = _module("brand_chat.service")
    for _ in range(4):  # two turns, two calls each
        ask_spark(
            partial(
                _ai_usage,
                kind="chat_tools",
                model="gpt-6.3-astra",
                input_tokens=1000,
                cached_tokens=250,
                reasoning_tokens=30,
            )
        )
    cache.clear()
    rollup = build_ask_spark_quality_rollup(days=7)
    assert rollup["turnsTotal"] == 3
    assert rollup["tokensRecorded"] is True
    assert rollup["cacheHitPct"] == 25.0
    assert rollup["avgReasoningTokens"] == 60.0
    assert rollup["thumbsUp"] is None


def test_errors_fallbacks_and_claude_takeovers_are_saved():
    summaries = _module("recaps.weekly_summary")
    summaries(partial(_ai_failure, "outage", model="gpt-6.1-terra", error=True))
    summaries(partial(_ai_failure, "refused", model="gpt-6.2-sol", fallback=True))
    summaries(partial(_ai_failure, "outage", model="gpt-6.1-terra", flex_fallback=True))
    summaries(
        partial(
            _ai_failure,
            "outage", kind="failover:summary", model="openai->anthropic", fallback=True
        )
    )
    cache.clear()
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert (snap["errors"], snap["fallbacks"], snap["flexFallbacks"]) == (1, 2, 1)
    assert snap["claudeTakeovers"] == 1
    assert snap["calls"] == 0
    [feature] = snap["byFeature"]
    assert (feature["key"], feature["errors"], feature["fallbacks"]) == ("weekly_summary", 1, 2)
    # A hand-over is not a model.
    assert {r["key"] for r in snap["byModel"]} == {"gpt-6.1-terra", "gpt-6.2-sol"}


def test_key_fits_the_column_and_odd_names_are_safe():
    with ai_telemetry.ai_telemetry_context(feature="a|b" * 40, tenant_id=2_147_483_647):
        _ai_usage(kind="json", model="m|" * 60, input_tokens=1_000_000)
    row = UsageBucket.objects.get(operation__startswith=ai_telemetry._DB_DETAIL_PREFIX)
    assert len(row.operation) <= 120
    assert row.tenant_id == 2_147_483_647
    assert ai_telemetry.get_ai_telemetry_snapshot(hours=24)["recordedCalls"] == 1


def test_a_database_problem_never_reaches_the_ai_call():
    with patch.object(connection, "cursor", side_effect=RuntimeError("db down")):
        assert _ai_usage(kind="json", model="gpt-6.1-terra", input_tokens=1_000_000) == 1.0
        _ai_failure("outage", model="gpt-6.1-terra", error=True)
        assert ai_telemetry.read_saved_detail(hours=24) is None
        # The copy in memory still answers.
        snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["recordedCalls"] == 1 and snap["errors"] == 1


# ─── Feature and brand names ────────────────────────────────────────


def test_feature_name_label_first_then_the_calling_module():
    def seen(name, kind="json"):
        cache.clear()
        UsageBucket.objects.all().delete()
        _module(name)(partial(_ai_usage, kind=kind, model="gpt-6.1-terra", input_tokens=10))
        return ai_telemetry.get_ai_telemetry_snapshot(hours=24)["byFeature"][0]["key"]

    assert seen("recaps.receipt_reader") == "receipt_reading"
    assert seen("recaps.photo_check") == "photo_check"
    with ai_telemetry.ai_telemetry_context(feature="compliance_doc_verify"):
        assert seen("documents.ai_verify") == "compliance_doc_verify"
    # A feature that records its own calls has already named them.
    ai_telemetry.record_ai_usage(kind="brand_kit_packshot", model="gpt-image-1", input_tokens=1)
    keys = {r["key"] for r in ai_telemetry.get_ai_telemetry_snapshot(hours=24)["byFeature"]}
    assert "brand_kit_packshot" in keys


def test_every_named_module_exists():
    from importlib.util import find_spec

    for name in {*ai_telemetry._FEATURE_NAMES, *ai_telemetry._CATCH_UP_MODULES}:
        assert find_spec(name), name


def test_brand_comes_from_the_calling_code_without_a_query():
    brand = _brand("Fizz Co")

    def work(tenant):
        with CaptureQueriesContext(connection) as queries:
            found = ai_telemetry._brand_of_call()
        assert len(queries) == 0
        return found

    assert work(brand) == brand.id
    assert work(None) is None
    with ai_telemetry.ai_telemetry_context(tenant_id=99):
        assert work(brand) == 99


# ─── Prices ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("model", "prices"),
    [
        ("gpt-6.1-terra", (1.00, 0.05, 5.00)),
        ("gpt-6.2-sol", (2.00, 0.10, 10.00)),
        ("gpt-6.3-astra", (8.00, 0.40, 40.00)),
        ("gpt-6-luna", (0.10, 0.01, 0.50)),
        ("gpt-4o-mini-2024-07-18", (0.15, 0.075, 0.60)),
        ("claude-sonnet-5-5", (2.00, 0.10, 10.00)),
        ("claude-haiku-5-5", (0.10, 0.01, 0.50)),
    ],
)
def test_prices_match_in_both_places(model, prices):
    million = 1_000_000
    assert (
        ai_telemetry.estimate_cost_usd(model, input_tokens=million),
        ai_telemetry.estimate_cost_usd(model, input_tokens=million, cached_tokens=million),
        ai_telemetry.estimate_cost_usd(model, output_tokens=million),
    ) == prices
    assert brand_chat_conf._model_default_prices(model) == prices


def test_a_longer_model_name_is_not_priced_as_its_shorter_relative():
    million = 1_000_000
    assert ai_telemetry.estimate_cost_usd("gpt-4.1-mini", input_tokens=million) == 0.40
    assert ai_telemetry.estimate_cost_usd("gpt-4o-mini-tts", output_tokens=million) == 12.00
    assert ai_telemetry.estimate_cost_usd("gpt-image-1-mini", output_tokens=million) == 8.00
    assert ai_telemetry.WEB_SEARCH_USD_PER_CALL * 1000 == 10


# ─── The daily warning and stop ─────────────────────────────────────


def test_default_limits_are_five_and_ten():
    from django.conf import settings

    assert settings.OPENAI_DAILY_SPEND_WARN_USD == 5.0
    assert settings.OPENAI_DAILY_SPEND_CAP_USD == 10.0


@override_settings(**LIMITS)
def test_catch_up_jobs_pause_at_the_warning_and_everything_at_the_stop():
    exceeded = ai_telemetry.is_daily_spend_cap_exceeded
    catch_up = _module("photo_library.tagging")
    everyday = _module("recaps.recap_precheck")
    assert catch_up(exceeded) is False

    _spend(4.99)
    assert catch_up(exceeded) is False
    _spend(0.01)
    assert catch_up(exceeded) is True
    assert everyday(exceeded) is False
    with ai_telemetry.ai_telemetry_context(catch_up=True):
        assert everyday(exceeded) is True
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert (snap["warnExceeded"], snap["capExceeded"]) == (True, False)
    assert (snap["dailyWarnUsd"], snap["dailyCapUsd"]) == (5.0, 10.0)

    _spend(5.00)
    assert catch_up(exceeded) is True
    assert everyday(exceeded) is True


@override_settings(**LIMITS)
def test_a_catch_up_job_is_known_inside_its_own_threads():
    _spend(6.0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        paused = pool.submit(
            _module("photo_library.tagging"), ai_telemetry.is_daily_spend_cap_exceeded
        ).result()
        pool.submit(lambda: connection.close()).result()
    assert paused is True


@override_settings(**LIMITS, OPENAI_API_KEY="sk-test")
def test_a_finished_batch_can_still_be_collected_at_the_warning():
    _spend(6.0)
    batch = _module("photo_library.batch_tag")
    with pytest.raises(ai_text.AiUnavailable):
        batch(partial(ai_text.create_batch, "file-1"))

    class Reply:
        status_code = 200

        def json(self):
            return {"status": "completed"}

    with patch.object(ai_text, "_http_session") as session:
        session.return_value.get.return_value = Reply()
        assert batch(partial(ai_text.get_batch, "batch-1")) == {"status": "completed"}


@override_settings(OPENAI_DAILY_SPEND_WARN_USD=0, OPENAI_DAILY_SPEND_CAP_USD=0)
def test_zero_turns_a_limit_off():
    _spend(500.0)
    assert ai_telemetry.is_daily_spend_cap_exceeded() is False
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["dailyCapUsd"] == 0 and snap["capExceeded"] is False


@override_settings(
    ANTHROPIC_API_KEY="sk-ant-test", AI_PROSE_PROVIDER="auto", AI_ASK_SPARK_PROVIDER="auto"
)
def test_auto_means_openai_first():
    assert anthropic_text.should_use_anthropic_for_prose() is False
    assert anthropic_text.should_use_anthropic_for_chat() is False
    with override_settings(AI_PROSE_PROVIDER="anthropic", AI_ASK_SPARK_PROVIDER="claude"):
        assert anthropic_text.should_use_anthropic_for_prose() is True
        assert anthropic_text.should_use_anthropic_for_chat() is True


# ─── Costs that are not plain tokens ────────────────────────────────


@override_settings(**LIMITS, OPENAI_API_KEY="sk-test", OPENAI_MODEL="gpt-6.1-terra")
def test_each_web_search_adds_its_fee():
    reply = {
        "output": [
            {"type": "web_search_call", "action": {"type": "search"}},
            {"type": "web_search_call", "action": {"type": "open_page"}},  # not billed
            {"type": "web_search_call", "action": {"type": "search"}},
            {"type": "message", "content": [{"type": "output_text", "text": '{"ok": true}'}]},
        ],
        "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
    }
    with patch.object(ai_text, "_post_json", return_value=reply):
        parsed, _links = ai_text.generate_web_search_json("s", "u", schema={"type": "object"})
    assert parsed == {"ok": True}
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 1
    assert snap["windowSpendUsd"] == pytest.approx(1.00 + 0.50 + 2 * 0.01)


def _batch_line(custom_id: str, content: str) -> str:
    return json.dumps({
        "custom_id": custom_id,
        "response": {"status_code": 200, "body": {
            "model": "gpt-6.1-terra",
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 100_000},
        }},
    })


@override_settings(**LIMITS, OPENAI_API_KEY="sk-test")
def test_an_overnight_batch_is_saved_once_at_half_price():
    brand = _brand("Fizz Co")
    lines = [
        _batch_line("a", '{"total": 1}'),
        _batch_line("b", "not json"),  # unusable, and still charged for
        json.dumps({"custom_id": "c", "response": {"status_code": 500, "body": {}}}),
    ]
    collect = partial(
        batch_jobs.collect_overnight_json_batch,
        "receipt_reader", batch_id="batch-1", tenant_id=brand.id,
    )
    with (
        patch.object(
            batch_jobs, "get_batch",
            return_value={"status": "completed", "output_file_id": "file-1"},
        ),
        patch.object(
            batch_jobs, "download_file_content", return_value="\n".join(lines).encode()
        ),
    ):
        collect(apply=False)
        assert ai_telemetry.get_ai_telemetry_snapshot(hours=24)["calls"] == 0
        for _ in range(2):
            assert len(collect(apply=True)["records"]) == 3
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 2
    assert snap["windowSpendUsd"] == pytest.approx(2 * (1.00 + 0.50) / 2)
    assert [r["key"] for r in snap["byFeature"]] == ["receipt_reading"]
    assert [r["key"] for r in snap["byTenant"]] == [f"{brand.id}:Fizz Co"]


@override_settings(OPENAI_API_KEY="sk-test")
@pytest.mark.parametrize("status", ["completed", "expired", "cancelled"])
def test_photo_tags_that_cannot_be_used_are_paid_for_once(status):
    from photo_library import batch_tag

    lines = [
        _batch_line(batch_tag.make_custom_id(1, "abc123"), "not json"),
        _batch_line(batch_tag.make_custom_id(2, "abc123"), ""),
    ]
    info = {"status": status, "output_file_id": "file-2"}
    with (
        patch.object(batch_tag, "get_batch", return_value=info),
        patch.object(batch_tag, "download_file_content", return_value="\n".join(lines).encode()),
    ):
        ai_telemetry.hold_batch_cost("batch-1", 5.0)
        assert batch_tag.collect_photo_tag_batch("batch-1")["tagged"] == 0
        assert ai_telemetry.get_ai_telemetry_snapshot(hours=24)["calls"] == 0
        for _ in range(2):
            report = batch_tag.collect_photo_tag_batch("batch-1", apply=True)
            assert (report["status"], report["tagged"]) == (status, 0)
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 2
    assert snap["dailySpendUsd"] == pytest.approx(2 * (1.00 + 0.50) / 2)


def _batch_items(count: int, *, characters: int = 80_000) -> list[dict]:
    """Each asks about 20,000 tokens and allows a 1,500-token answer."""
    body = {
        "model": "gpt-6.1-terra",
        "messages": [{"role": "user", "content": "x" * characters}],
        "max_completion_tokens": 1_500,
    }
    return [{"custom_id": f"i{n}", "body": body} for n in range(count)]


def _submit(items):
    return batch_jobs.submit_overnight_json_batch("comment_insights", items, apply=True)


@override_settings(**LIMITS, OPENAI_API_KEY="sk-test")
def test_overnight_batches_are_counted_when_sent_and_stop_at_the_limit():
    names = iter(["batch-1", "batch-2"])
    with (
        patch.object(batch_jobs, "upload_batch_file", return_value="file-1") as upload,
        patch.object(batch_jobs, "create_batch", side_effect=lambda *a, **k: {"id": next(names)}),
    ):
        first = _submit(_batch_items(400))
        assert first["batch_id"] == "batch-1"
        cache.clear()  # a server restart
        held = ai_telemetry.get_ai_telemetry_snapshot(hours=24)["dailySpendUsd"]
        assert held == pytest.approx(400 * (0.02 + 0.0075) / 2, rel=0.01)
        second = _submit(_batch_items(400))
        assert (second["status"], second["batch_id"]) == ("over_daily_stop", "")
        assert upload.call_count == 1
        assert _submit(_batch_items(50))["batch_id"] == "batch-2"


def test_a_photo_in_a_batch_is_not_counted_by_its_file_size():
    photo = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 4_000_000}}
    items = [{"body": {
        "model": "gpt-6.1-terra", "messages": [{"role": "user", "content": [photo]}],
        "max_completion_tokens": 1_000,
    }}]
    assert batch_jobs.estimate_batch_usd(items) < 0.01


@override_settings(**LIMITS, OPENAI_API_KEY="sk-test")
@pytest.mark.parametrize("status, expected", [("completed", 0.75), ("expired", 0.75), ("failed", 0.0)])
def test_a_finished_batch_swaps_the_estimate_for_the_real_cost_even_at_the_stop(status, expected):
    with (
        patch.object(batch_jobs, "upload_batch_file", return_value="file-1"),
        patch.object(batch_jobs, "create_batch", return_value={"id": "batch-1"}),
    ):
        _submit(_batch_items(300))
    info = {"status": status, "output_file_id": "" if status == "failed" else "file-2"}
    reply = MagicMock(status_code=200, content=_batch_line("a", '{"total": 1}').encode())
    reply.json.return_value = info
    with (
        patch.object(ai_text, "_http_session") as session,
        patch.object(ai_telemetry, "is_daily_spend_cap_exceeded", return_value=True),
    ):
        session.return_value.get.return_value = reply
        for _ in range(2):
            batch_jobs.collect_overnight_json_batch("comment_insights", batch_id="batch-1", apply=True)
            cache.clear()  # a server restart must not count it twice
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["dailySpendUsd"] == pytest.approx(expected)


_CHARGED = {"usage": {"input_tokens": 30_000, "output_tokens": 1_500}}


@pytest.mark.parametrize(
    "last_event",
    [
        {"type": "response.incomplete", "response": {"id": "r1", "status": "incomplete", **_CHARGED}},
        {"type": "response.failed", "response": {"id": "r1", "error": {"code": "server_error"}, **_CHARGED}},
        None,  # the stream just ends
    ],
)
def test_an_answer_cut_off_by_openai_is_still_counted(settings, last_event):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", ""
    settings.OPENAI_MODEL = settings.OPENAI_MODEL_REASONING = "gpt-6.1-terra"
    events = [("", {"type": "response.output_text.delta", "delta": "word " * 800})]
    if last_event:
        events.append(("", last_event))
    question = [{"role": "user", "content": "x" * 40_000}]
    with (
        patch.object(ai_text, "_post_sse_events", side_effect=lambda *a, **k: iter(events)),
        pytest.raises(ai_text.AiUnavailable),
    ):
        list(ai_text.iter_responses_chat_with_tools("s", question, [], lambda *_: ("", True)))
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 1
    if last_event:
        assert snap["windowSpendUsd"] == pytest.approx(0.03 + 0.0075)
    else:  # about four characters a token
        assert snap["windowSpendUsd"] == pytest.approx(0.01 + 0.005, rel=0.02)


def test_a_stopped_claude_answer_is_counted(settings):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "", "sk-ant-test"
    cancel = threading.Event()
    events = [
        ("message_start", {"message": {"usage": {"input_tokens": 20_000}}}),
        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "word " * 800}}),
        ("message_stop", {}),
    ]
    with patch.object(ai_text, "_post_sse_events", side_effect=lambda *a, **k: iter(events)):
        for _kind, _value in ai_text.iter_responses_chat_with_tools(
            "s", [], [], lambda *_: ("", True), cancel_event=cancel
        ):
            cancel.set()
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 1 and snap["windowSpendUsd"] == pytest.approx(0.04 + 0.01)


def test_a_question_openai_never_took_costs_nothing(settings):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", ""
    failed = ("", {"type": "response.failed", "response": {"error": {"code": "insufficient_quota"}}})
    for sse in (_no_credits, lambda *a, **k: iter([failed])):
        with (
            patch.object(ai_text, "_post_sse_events", side_effect=sse),
            pytest.raises(ai_text.AiUnavailable),
        ):
            _ask_streaming()
    snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert snap["calls"] == 0 and snap["errors"] >= 1


# ─── Staff alerts ───────────────────────────────────────────────────


class _SameThread:
    """Runs the alert before returning, so a test can look at the result."""

    def __init__(self, *, target, args, **_kwargs):
        self._run = lambda: target(*args)

    def start(self):
        self._run()


@pytest.fixture
def outbox(settings):
    settings.BACKEND_ERROR_ALERTS_ENABLED = True
    settings.OPENAI_DAILY_SPEND_WARN_USD = 5.0
    settings.OPENAI_DAILY_SPEND_CAP_USD = 10.0
    sent: list[tuple[str, str]] = []

    def email(subject, body, message=""):
        sent.append((subject, body))
        return True

    with (
        patch("utils.error_monitor._email_staff", side_effect=email),
        patch.object(ai_telemetry.threading, "Thread", _SameThread),
    ):
        yield sent


def _another_server():
    """Forget what this process already checked. The database still knows."""
    ai_telemetry._alert_checked_at.clear()
    cache.clear()


def test_warning_and_stop_each_email_staff_once_a_day(outbox):
    _spend(5.25)
    for _ in range(3):
        ai_telemetry.is_daily_spend_cap_exceeded()
        _another_server()
    assert [s for s, _ in outbox] == ["[Spark alert] AI spending reached the daily warning"]
    assert "$5.25" in outbox[0][1] and "$10.00" in outbox[0][1]

    _spend(6.00)
    for _ in range(3):
        ai_telemetry.is_daily_spend_cap_exceeded()
        _another_server()
    assert [s for s, _ in outbox][1:] == ["[Spark alert] AI spending reached the daily stop"]

    BackendErrorEvent.objects.update(last_alerted_at=timezone.now() - dt.timedelta(hours=25))
    ai_telemetry.is_daily_spend_cap_exceeded()
    assert len(outbox) == 3


def test_empty_credits_and_a_claude_takeover_each_email_staff_once(outbox):
    for _ in range(2):
        _ai_failure("quota", model="gpt-6.1-terra", error=True)
        _ai_failure("quota", kind="failover:json", model="openai->anthropic", fallback=True)
        _another_server()
    assert sorted(s for s, _ in outbox) == [
        "[Spark alert] Claude is answering in place of OpenAI",
        "[Spark alert] OpenAI credits have run out",
    ]


class _Web:
    """OpenAI fails with ``openai``; Claude answers. Counts who was asked."""

    def __init__(self, openai):
        self.openai, self.asked = openai, []

    def post(self, url, **_kwargs):
        if "anthropic" in url:
            self.asked.append("claude")
            block = {"type": "tool_use", "name": "structured_json", "input": {"ok": True}}
            return MagicMock(status_code=200, json=lambda: {"content": [block]})
        self.asked.append("openai")
        if isinstance(self.openai, Exception):
            raise self.openai
        return MagicMock(status_code=self.openai, text="", headers={})


_NO_ANSWER_IN_TIME = requests.exceptions.ReadTimeout()
_TAKEOVER = "[Spark alert] Claude is answering in place of OpenAI"


@pytest.mark.parametrize(
    "openai, timeout, takes_over",
    [
        (_NO_ANSWER_IN_TIME, 3.5, False),  # Spark's own short limit
        (_NO_ANSWER_IN_TIME, 8, True),  # time enough, and the answer is used
        (_NO_ANSWER_IN_TIME, 12, True),
        (_NO_ANSWER_IN_TIME, None, True),  # the usual limit
        (requests.exceptions.ConnectionError(), 3.5, True),  # really down
        (503, 3.5, True),  # really busy
    ],
)
def test_claude_takes_over_only_when_openai_is_down_or_busy(
    outbox, settings, openai, timeout, takes_over
):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", "sk-ant-test"
    web = _Web(openai)
    with (
        patch.object(ai_text, "_http_session", lambda: web),
        patch.object(ai_text, "_retry_delay", lambda *_: None),
    ):
        answer = ai_text.generate_json("s", "u", schema={"type": "object"}, timeout=timeout)
    assert answer == ({"ok": True} if takes_over else None)
    assert web.asked == (["openai", "claude"] if takes_over else ["openai"])
    assert [subject for subject, _ in outbox] == ([_TAKEOVER] if takes_over else [])


def test_the_check_before_sending_a_recap_never_hands_a_slow_answer_to_claude(outbox, settings):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", "sk-ant-test"
    web = _Web(_NO_ANSWER_IN_TIME)
    with (
        patch.object(ai_text, "_http_session", lambda: web),
        patch.object(ai_text, "_retry_delay", lambda *_: None),
    ):
        assert recap_precheck._ask_model("Text answers:") is None
    assert web.asked == ["openai"]
    assert outbox == []


def _no_credits(*_args, **_kwargs):
    raise ai_text.AiUnavailable(
        "AI service rejected the request.",
        status_code=429, allow_fallback=False, code="insufficient_quota",
    )


def _ask_with_tools():
    ai_text.chat_with_tools([{"role": "user", "content": "hi"}], [], lambda *_: ("", True))


def _ask_streaming():
    list(ai_text.iter_responses_chat_with_tools("s", [], [], lambda *_: ("", True)))


@pytest.mark.parametrize("ask", [_ask_with_tools, _ask_streaming])
def test_chat_emails_staff_when_the_credits_run_out(outbox, settings, ask):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", ""
    with (
        patch.object(ai_text, "_post_json", side_effect=_no_credits),
        patch.object(ai_text, "_post_sse_events", side_effect=_no_credits),
        pytest.raises(ai_text.AiUnavailable),
    ):
        ask()
    assert [s for s, _ in outbox] == ["[Spark alert] OpenAI credits have run out"]
    assert ai_telemetry.get_ai_telemetry_snapshot(hours=24)["errors"] == 1


def test_chat_emails_staff_when_the_credits_run_out_midway(outbox, settings):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", ""
    tools = [{"type": "function", "function": {"name": "sales", "parameters": {}}}]
    output = [{"type": "function_call", "call_id": "1", "name": "sales", "arguments": "{}"}]
    done = {"type": "response.completed", "response": {"id": "r1", "output": output}}
    with patch.object(ai_text, "_post_json") as post:
        post.side_effect = lambda *a, **k: (
            {"output": output} if post.call_count == 1 else _no_credits()
        )
        result = ai_text.chat_with_tools(
            [{"role": "user", "content": "hi"}], tools, lambda *_: ("{}", True)
        )
    assert result.stopped == "error"
    assert [s for s, _ in outbox] == ["[Spark alert] OpenAI credits have run out"]

    outbox.clear()
    BackendErrorEvent.objects.all().delete()
    _another_server()
    with patch.object(ai_text, "_post_sse_events") as stream:
        stream.side_effect = lambda *a, **k: (
            iter([("response.completed", done)]) if stream.call_count == 1 else _no_credits()
        )
        kind, result = list(
            ai_text.iter_responses_chat_with_tools("s", [], tools, lambda *_: ("{}", True))
        )[-1]
    assert (kind, getattr(result, "stopped", "")) == ("result", "error")
    assert [s for s, _ in outbox] == ["[Spark alert] OpenAI credits have run out"]


@pytest.mark.parametrize("status, code", [(401, "invalid_api_key"), (404, "model_not_found")])
def test_a_rejected_key_or_missing_model_emails_staff_once_a_day(outbox, settings, status, code):
    settings.OPENAI_API_KEY, settings.ANTHROPIC_API_KEY = "sk-test", ""
    reply = MagicMock(status_code=status, text='{"error": {"code": "%s"}}' % code, headers={})
    with patch.object(ai_text, "_http_session") as session:
        session.return_value.post.return_value = reply
        for _ in range(2):
            assert ai_text.generate_vision_json(
                "s", "u", image_bytes=b"x", content_type="image/jpeg", schema={}
            ) is None
            _another_server()
    assert [s for s, _ in outbox] == ["[Spark alert] OpenAI does not accept Spark's key or model"]


def test_an_outage_without_a_takeover_does_not_email(outbox):
    _ai_failure("outage", model="gpt-6.1-terra", error=True)
    assert outbox == []


def test_an_email_that_was_not_accepted_is_tried_again(settings):
    settings.BACKEND_ERROR_ALERTS_ENABLED = True
    day = dt.timedelta(days=1)
    with patch("utils.error_monitor._email_staff", return_value=False) as send:
        report_backend_error(signature="S", message="m", notice_every=day)
        report_backend_error(signature="S", message="m", notice_every=day)
    assert send.call_count == 2
    with patch("utils.error_monitor._email_staff", return_value=True) as send:
        report_backend_error(signature="S", message="m", notice_every=day)
        report_backend_error(signature="S", message="m", notice_every=day)
    assert send.call_count == 1


def test_a_broken_alert_never_reaches_the_ai_call(settings):
    settings.BACKEND_ERROR_ALERTS_ENABLED = True
    with patch.object(ai_telemetry.threading, "Thread", side_effect=RuntimeError("no threads")):
        _ai_failure("quota", model="gpt-6.1-terra", error=True)
