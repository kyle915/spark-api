"""Unit tests for Wave 49 Track 1 (Ask Spark code_interpreter cap, adaptive
model/reasoning routing, prompt-cache context placement, $0 repeat-answer cache,
and 3 Ignite-staff-only admin ops tools).

Designed to run locally under SQLite ``--noconftest`` without Postgres.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import override_settings

from brand_chat import admin_ops_tools, conf, service, tools
from brand_chat.models import BrandChatTurn
from spark_mcp import tools as mcp
from utils import ai_text

REPO_ROOT = Path(__file__).resolve().parents[2]
NEW_ADMIN_OPS_TOOLS = (
    "ops_ba_reliability_lookup",
    "ops_unbilled_revenue_summary",
    "ops_ai_spend_status",
)


def _dummy_user(pk: int = 1, *, admin: bool = False):
    return SimpleNamespace(pk=pk, is_authenticated=True, is_active=True, is_staff=admin)


def _dummy_tenant(tid: int = 42, name: str = "Alpha Brew"):
    return SimpleNamespace(id=tid, name=name)


def _make_chat_result(
    *,
    text: str = "",
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    messages: list[dict] | None = None,
    code_interpreter_sessions: int = 0,
) -> ai_text.ChatResult:
    res = ai_text.ChatResult()
    res.text = text
    res.model = model
    res.prompt_tokens = prompt_tokens
    res.completion_tokens = completion_tokens
    if messages is not None:
        res.messages = messages
    res.code_interpreter_sessions = code_interpreter_sessions
    return res


def _dummy_turn_factory():
    """Patchable stand-in for BrandChatTurn avoiding DB writes on SQLite --noconftest."""

    class _FakeTurn:
        STATUS_ANSWERED = BrandChatTurn.STATUS_ANSWERED
        STATUS_LIMITED = BrandChatTurn.STATUS_LIMITED
        STATUS_NOT_GROUNDED = BrandChatTurn.STATUS_NOT_GROUNDED
        STATUS_FAILED = BrandChatTurn.STATUS_FAILED

        def __init__(self, **kwargs):
            self.uuid = uuid.uuid4()
            self.tenant = kwargs.get("tenant")
            self.tenant_id = getattr(self.tenant, "id", kwargs.get("tenant_id"))
            self.user = kwargs.get("user")
            self.conversation = kwargs.get("conversation") or uuid.uuid4()
            self.question = kwargs.get("question", "")
            self.answer = ""
            self.status = ""
            self.sources = []
            self.links = []
            self.tools_used = []
            self.tool_calls = 0
            self.model = ""
            self.prompt_tokens = 0
            self.completion_tokens = 0
            self.cost_micro_usd = 0
            self.duration_ms = 0
            self.created_at = datetime(2026, 12, 21, 12, 0, tzinfo=dt_timezone.utc)
            self.saved = False

        def save(self):
            self.saved = True

    return _FakeTurn


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


# ─── 1. code_interpreter env flag & daily cap ──────────────────────


def test_deploy_workflow_enables_code_interpreter():
    deploy_yml = (REPO_ROOT / ".github" / "workflows" / "deploy-cloud-run.yml").read_text(
        encoding="utf-8"
    )
    assert '"BRAND_CHAT_CODE_INTERPRETER_ENABLED": "true"' in deploy_yml


def test_conf_code_interpreter_env_fallback_and_settings_precedence(monkeypatch):
    monkeypatch.delenv("BRAND_CHAT_CODE_INTERPRETER_ENABLED", raising=False)
    monkeypatch.delenv("BRAND_CHAT_CODE_INTERPRETER_DAILY_CAP", raising=False)
    monkeypatch.delenv("BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS", raising=False)

    with override_settings():
        assert conf.code_interpreter_enabled() is False
        assert conf.code_interpreter_daily_cap_per_tenant() == 25
        assert conf.repeat_cache_ttl_seconds() == 180

    monkeypatch.setenv("BRAND_CHAT_CODE_INTERPRETER_ENABLED", "true")
    monkeypatch.setenv("BRAND_CHAT_CODE_INTERPRETER_DAILY_CAP", "10")
    monkeypatch.setenv("BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS", "90")
    assert conf.code_interpreter_enabled() is True
    assert conf.code_interpreter_daily_cap_per_tenant() == 10
    assert conf.repeat_cache_ttl_seconds() == 90

    # Explicit Django setting wins over env var (so tests can force False safely).
    with override_settings(
        BRAND_CHAT_CODE_INTERPRETER_ENABLED=False,
        BRAND_CHAT_CODE_INTERPRETER_DAILY_CAP=-3,
        BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS=0,
    ):
        assert conf.code_interpreter_enabled() is False
        assert conf.code_interpreter_daily_cap_per_tenant() == 0
        assert conf.repeat_cache_ttl_seconds() == 0


def test_code_interpreter_daily_cap_enforced_per_tenant_and_fails_closed():
    now = datetime(2026, 12, 21, 18, 0, tzinfo=dt_timezone.utc)
    with override_settings(
        BRAND_CHAT_CODE_INTERPRETER_ENABLED=True,
        BRAND_CHAT_CODE_INTERPRETER_DAILY_CAP=3,
    ):
        assert service.code_interpreter_allowed_for_tenant(101, now=now) is True
        assert service.record_code_interpreter_usage(101, 2, now=now) == 2
        assert service.code_interpreter_allowed_for_tenant(101, now=now) is True
        assert service.record_code_interpreter_usage(101, 1, now=now) == 3
        # Tenant 101 hit cap; tenant 202 is unaffected.
        assert service.code_interpreter_allowed_for_tenant(101, now=now) is False
        assert service.code_interpreter_allowed_for_tenant(202, now=now) is True

        # Fail closed when cache raises so container spend stays bounded.
        with patch("django.core.cache.cache.get", side_effect=RuntimeError("redis down")):
            assert service.code_interpreter_allowed_for_tenant(202, now=now) is False


def test_ask_stream_passes_code_interpreter_cap_and_records_sessions():
    captured_kwargs: list[dict] = []

    def fake_iter(instructions, input_items, tool_defs, run_tool, **kwargs):
        captured_kwargs.append(kwargs)
        yield (
            "result",
            _make_chat_result(
                text="Checked your data.",
                model="gpt-6.2-sol",
                prompt_tokens=100,
                completion_tokens=20,
                code_interpreter_sessions=1,
            ),
        )

    FakeTurn = _dummy_turn_factory()
    user = _dummy_user(7)
    tenant = _dummy_tenant(55, "Citrus Co")

    with (
        override_settings(
            BRAND_CHAT_CODE_INTERPRETER_ENABLED=True,
            BRAND_CHAT_CODE_INTERPRETER_DAILY_CAP=1,
            BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS=0,
        ),
        patch("brand_chat.models.BrandChatTurn", FakeTurn),
        patch("brand_chat.service.check_limits", return_value=None),
        patch("brand_chat.service.usage", return_value={"user_last_hour": 0}),
        patch("brand_chat.service._history_messages", return_value=([], [])),
        patch("brand_chat.service.store_links", return_value=[]),
        patch("events.distributor_scope.user_distributor_ids", return_value=[]),
        patch("spark_mcp.privacy.Scrubber", side_effect=lambda _tid: SimpleNamespace(deep=lambda x: x, text=lambda s: s)),
        patch("brand_chat.help_knowledge.is_ignite_admin_user", return_value=False),
        patch("brand_chat.help_knowledge.is_restricted_internal_topic", return_value=False),
        patch("brand_chat.tools.today_date", return_value=date(2026, 12, 21)),
        patch("utils.ai_text.iter_responses_chat_with_tools", side_effect=fake_iter),
    ):
        list(service.ask_stream(user, tenant, "Compare Q3 vs Q4 conversion trend"))
        list(service.ask_stream(user, tenant, "Compare Q2 vs Q3 conversion trend"))

    assert captured_kwargs[0]["enable_code_interpreter"] is True
    assert captured_kwargs[1]["enable_code_interpreter"] is False


# ─── 2. Adaptive reasoning & model routing ─────────────────────────


@pytest.mark.parametrize(
    ("question", "admin_ops", "expected"),
    [
        ("hi", False, ("default", "none")),
        ("Hello!", False, ("default", "none")),
        ("Thanks!", False, ("default", "none")),
        ("How do I export a recap PDF?", False, ("default", "none")),
        ("Where are my pending approvals?", False, ("default", "none")),
        ("How many recaps last month?", False, ("default", "none")),
        ("Total consumers sampled?", False, ("default", "none")),
        ("Count upcoming demos", False, ("default", "none")),
        ("List upcoming events", False, ("default", "none")),
        ("Why did conversion drop in Texas?", False, ("reasoning", "low")),
        ("Compare March vs April velocity", False, ("reasoning", "low")),
        ("Show the trend and forecast for next quarter", False, ("reasoning", "low")),
        ("Which stores should we rebook and recommend?", False, ("reasoning", "low")),
        ("What is the root cause of the margin outlier?", False, ("reasoning", "low")),
        ("Check ROI correlation versus last year", False, ("reasoning", "low")),
        ("How did the last 30 days go?", False, ("reasoning", "low")),
        ("How many events ran in CA TX FL NY IL WA OR CO AZ NV?", False, ("reasoning", "low")),
        ("List unstaffed shifts and SLA breaches", True, ("reasoning", "low")),
        ("hi", True, ("default", "none")),
    ],
)
def test_classify_chat_turn_routing(question, admin_ops, expected):
    assert service.classify_chat_turn(question, admin_ops=admin_ops) == expected


def test_resolve_chat_model_and_ai_text_model_override():
    with override_settings(
        OPENAI_MODEL="gpt-6.1-terra",
        OPENAI_MODEL_REASONING="gpt-6.2-sol",
    ):
        assert service._resolve_chat_model("default") == "gpt-6.1-terra"
        assert service._resolve_chat_model("reasoning") == "gpt-6.2-sol"
        assert ai_text._model_candidates(reasoning=False, model="gpt-6.1-terra")[0] == "gpt-6.1-terra"
        assert ai_text._model_candidates(reasoning=True, model="gpt-6.2-sol")[0] == "gpt-6.2-sol"
        # Default behavior untouched when model is omitted.
        assert ai_text._model_candidates(reasoning=True)[0] == "gpt-6.2-sol"
        assert ai_text._model_candidates(reasoning=False)[0] == "gpt-6.1-terra"

    with override_settings(OPENAI_MODEL="gpt-6.1-terra", OPENAI_MODEL_REASONING=""):
        assert service._resolve_chat_model("reasoning") == "gpt-6.1-terra"

    # Non-gpt-6.1 reasoning models map "none" safely to "low".
    assert ai_text._resolve_model_effort("gpt-6.2-sol", explicit_effort="none", small=False) == "low"
    assert ai_text._resolve_model_effort("gpt-6.1-terra", explicit_effort="none", small=False) == "none"


# ─── 3. Prompt-cache context placement & model wiring ──────────────


def test_ask_and_ask_stream_place_dynamic_context_at_end_of_user_turn():
    chat_calls: list[tuple[list[dict], dict]] = []
    stream_calls: list[tuple[str, list[dict], dict]] = []

    def fake_chat(messages, tool_defs, run_tool, **kwargs):
        chat_calls.append((messages, kwargs))
        return _make_chat_result(
            text=json.dumps({"answer": "Here is your list.", "used_tools": []}),
            model=kwargs.get("model") or "gpt-6.1-terra",
            prompt_tokens=100,
            completion_tokens=20,
            messages=messages,
        )

    def fake_stream(instructions, input_items, tool_defs, run_tool, **kwargs):
        stream_calls.append((instructions, input_items, kwargs))
        yield (
            "result",
            _make_chat_result(
                text="Trend analysis complete.",
                model=kwargs.get("model") or "gpt-6.2-sol",
                prompt_tokens=120,
                completion_tokens=25,
            ),
        )

    FakeTurn = _dummy_turn_factory()
    user = _dummy_user(3)
    tenant = _dummy_tenant(88, "UniqueTenantNameXYZ")

    with (
        override_settings(
            OPENAI_MODEL="gpt-6.1-terra",
            OPENAI_MODEL_REASONING="gpt-6.2-sol",
            BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS=0,
        ),
        patch("brand_chat.models.BrandChatTurn", FakeTurn),
        patch("brand_chat.service.check_limits", return_value=None),
        patch("brand_chat.service.usage", return_value={"user_last_hour": 0}),
        patch("brand_chat.service._history_messages", return_value=([], [])),
        patch("brand_chat.service.store_links", return_value=[]),
        patch("events.distributor_scope.user_distributor_ids", return_value=[]),
        patch("spark_mcp.privacy.Scrubber", side_effect=lambda _tid: SimpleNamespace(deep=lambda x: x, text=lambda s: s)),
        patch("brand_chat.help_knowledge.is_ignite_admin_user", return_value=False),
        patch("brand_chat.help_knowledge.is_restricted_internal_topic", return_value=False),
        patch("brand_chat.tools.today_date", return_value=date(2026, 12, 21)),
        patch("utils.ai_text.chat_with_tools", side_effect=fake_chat),
        patch("utils.ai_text.iter_responses_chat_with_tools", side_effect=fake_stream),
    ):
        service.ask(user, tenant, "List upcoming events")
        list(service.ask_stream(user, tenant, "Why did conversion drop vs last month?"))

    # Non-streaming: static system prompt first, dynamic context at end of user message, routed to default/none.
    msgs, c_kw = chat_calls[0]
    assert "UniqueTenantNameXYZ" not in msgs[0]["content"]
    user_text = msgs[-1]["content"]
    assert user_text.startswith("List upcoming events")
    assert "\n\n[Context]\nActive workspace & calendar" in user_text
    assert user_text.index("List upcoming events") < user_text.index("[Context]")
    assert c_kw["model"] == "gpt-6.1-terra"
    assert c_kw["tool_reasoning_effort"] == "none"
    assert c_kw["reasoning_effort"] == "none"
    assert c_kw["reasoning"] is False

    # Streaming: static system instructions, dynamic context at end of user item, routed to reasoning/low.
    s_inst, s_items, s_kw = stream_calls[0]
    assert "UniqueTenantNameXYZ" not in s_inst
    s_user_text = s_items[-1]["content"]
    assert s_user_text.startswith("Why did conversion drop vs last month?")
    assert "\n\n[Context]\nActive workspace & calendar" in s_user_text
    assert s_kw["model"] == "gpt-6.2-sol"
    assert s_kw["tool_reasoning_effort"] == "low"
    assert s_kw["reasoning"] is True


# ─── 4. $0 repeat-answer cache ─────────────────────────────────────


def test_repeat_cache_eligibility_key_isolation_and_watermark():
    assert service._is_repeat_cache_eligible(
        admin_ops=False, tenant_id=1, history=[], question="List upcoming events", has_scope_filter=False
    ) is True
    # Admin ops excluded
    assert service._is_repeat_cache_eligible(
        admin_ops=True, tenant_id=1, history=[], question="List upcoming events", has_scope_filter=False
    ) is False
    # Conversation history excluded
    assert service._is_repeat_cache_eligible(
        admin_ops=False, tenant_id=1, history=[{"role": "user", "content": "hi"}], question="List upcoming events", has_scope_filter=False
    ) is False
    # Scope filters excluded (prevent cross-scope leakage)
    assert service._is_repeat_cache_eligible(
        admin_ops=False, tenant_id=1, history=[], question="List upcoming events", has_scope_filter=True
    ) is False
    # Length > 240 excluded
    assert service._is_repeat_cache_eligible(
        admin_ops=False, tenant_id=1, history=[], question="x" * 241, has_scope_filter=False
    ) is False
    # Live / real-time phrasing excluded
    for live_q in (
        "Who is clocked in right now?",
        "Show live shift status",
        "Who checked in?",
        "How are demos going today?",
        "Any sales this hour?",
    ):
        assert service._is_repeat_cache_eligible(
            admin_ops=False, tenant_id=1, history=[], question=live_q, has_scope_filter=False
        ) is False

    # Key isolates tenant, role_tag, and watermark while normalizing whitespace/case.
    k1 = service._repeat_cache_key(1, "usr", "List  Upcoming  Events", "5:10:2026-12-01")
    k2 = service._repeat_cache_key(1, "usr", "list upcoming events", "5:10:2026-12-01")
    k_tenant = service._repeat_cache_key(2, "usr", "list upcoming events", "5:10:2026-12-01")
    k_role = service._repeat_cache_key(1, "adm", "list upcoming events", "5:10:2026-12-01")
    k_wm = service._repeat_cache_key(1, "usr", "list upcoming events", "6:11:2026-12-02")
    assert k1 == k2
    assert k1 != k_tenant
    assert k1 != k_role
    assert k1 != k_wm


def test_repeat_cache_hit_invalidation_tenant_isolation_and_skips_ungrounded():
    calls = 0

    def fake_chat(messages, tool_defs, run_tool, **kwargs):
        nonlocal calls
        calls += 1
        return _make_chat_result(
            text=json.dumps({"answer": "No upcoming events found.", "used_tools": []}),
            model="gpt-6.1-terra",
            prompt_tokens=200,
            completion_tokens=40,
            messages=messages,
        )

    FakeTurn = _dummy_turn_factory()
    user = _dummy_user(11)
    t1 = _dummy_tenant(10, "Brand One")
    t2 = _dummy_tenant(20, "Brand Two")
    wm = {"10": "1:100:2026-12-01T00:00:00+00:00", "20": "1:200:2026-12-01T00:00:00+00:00"}

    with (
        override_settings(BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS=180),
        patch("brand_chat.models.BrandChatTurn", FakeTurn),
        patch("brand_chat.service.check_limits", return_value=None),
        patch("brand_chat.service.usage", return_value={"user_last_hour": 0}),
        patch("brand_chat.service._history_messages", return_value=([], [])),
        patch("brand_chat.service.store_links", return_value=[]),
        patch("brand_chat.service._repeat_cache_watermark", side_effect=lambda tid: wm[str(tid)]),
        patch("events.distributor_scope.user_distributor_ids", return_value=[]),
        patch("spark_mcp.privacy.Scrubber", side_effect=lambda _tid: SimpleNamespace(deep=lambda x: x, text=lambda s: s)),
        patch("brand_chat.help_knowledge.is_ignite_admin_user", return_value=False),
        patch("brand_chat.help_knowledge.is_restricted_internal_topic", return_value=False),
        patch("brand_chat.tools.today_date", return_value=date(2026, 12, 21)),
        patch("utils.ai_text.chat_with_tools", side_effect=fake_chat),
    ):
        first = service.ask(user, t1, "List upcoming events")
        second = service.ask(user, t1, "list  upcoming events")
        assert getattr(first, "cached", None) is False
        assert getattr(second, "cached", None) is True
        assert second.model == "cache"
        assert second.prompt_tokens == 0
        assert second.completion_tokens == 0
        assert second.cost_micro_usd == 0
        assert second.answer == first.answer
        assert calls == 1

        # Different tenant misses cache.
        other = service.ask(user, t2, "List upcoming events")
        assert getattr(other, "cached", None) is False
        assert calls == 2

        # Watermark change busts cache for tenant 1.
        wm["10"] = "2:101:2026-12-21T10:00:00+00:00"
        busted = service.ask(user, t1, "List upcoming events")
        assert getattr(busted, "cached", None) is False
        assert calls == 3

        # Live question bypasses cache even when repeated.
        service.ask(user, t1, "Who is clocked in right now?")
        service.ask(user, t1, "Who is clocked in right now?")
        assert calls == 5

    # Grounding failure (bad numbers) must NEVER be cached.
    bad_calls = 0

    def fake_bad_chat(messages, tool_defs, run_tool, **kwargs):
        nonlocal bad_calls
        bad_calls += 1
        return _make_chat_result(
            text=json.dumps({"answer": "You sampled 99999 consumers.", "used_tools": []}),
            model="gpt-6.1-terra",
            prompt_tokens=100,
            completion_tokens=20,
            messages=messages,
        )

    with (
        override_settings(BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS=180),
        patch("brand_chat.models.BrandChatTurn", FakeTurn),
        patch("brand_chat.service.check_limits", return_value=None),
        patch("brand_chat.service.usage", return_value={"user_last_hour": 0}),
        patch("brand_chat.service._history_messages", return_value=([], [])),
        patch("brand_chat.service.store_links", return_value=[]),
        patch("brand_chat.service._repeat_cache_watermark", return_value="9:9:2026-12-21"),
        patch("events.distributor_scope.user_distributor_ids", return_value=[]),
        patch("spark_mcp.privacy.Scrubber", side_effect=lambda _tid: SimpleNamespace(deep=lambda x: x, text=lambda s: s)),
        patch("brand_chat.help_knowledge.is_ignite_admin_user", return_value=False),
        patch("brand_chat.help_knowledge.is_restricted_internal_topic", return_value=False),
        patch("brand_chat.tools.today_date", return_value=date(2026, 12, 21)),
        patch("utils.ai_text.chat_with_tools", side_effect=fake_bad_chat),
    ):
        r1 = service.ask(user, t1, "How many consumers sampled?")
        r2 = service.ask(user, t1, "How many consumers sampled?")
        assert r1.status == BrandChatTurn.STATUS_NOT_GROUNDED
        assert r2.status == BrandChatTurn.STATUS_NOT_GROUNDED
        assert bad_calls == 4  # 2 tries per call, neither cached!


def test_repeat_cache_replay_in_ask_stream():
    stream_calls = 0

    def fake_stream(instructions, input_items, tool_defs, run_tool, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        yield (
            "result",
            _make_chat_result(
                text="All caught up.",
                model="gpt-6.1-terra",
                prompt_tokens=80,
                completion_tokens=15,
            ),
        )

    FakeTurn = _dummy_turn_factory()
    user = _dummy_user(12)
    tenant = _dummy_tenant(33, "Stream Brand")

    with (
        override_settings(BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS=180),
        patch("brand_chat.models.BrandChatTurn", FakeTurn),
        patch("brand_chat.service.check_limits", return_value=None),
        patch("brand_chat.service.usage", return_value={"user_last_hour": 0}),
        patch("brand_chat.service._history_messages", return_value=([], [])),
        patch("brand_chat.service.store_links", return_value=[]),
        patch("brand_chat.service._repeat_cache_watermark", return_value="1:1:2026-12-21"),
        patch("events.distributor_scope.user_distributor_ids", return_value=[]),
        patch("spark_mcp.privacy.Scrubber", side_effect=lambda _tid: SimpleNamespace(deep=lambda x: x, text=lambda s: s)),
        patch("brand_chat.help_knowledge.is_ignite_admin_user", return_value=False),
        patch("brand_chat.help_knowledge.is_restricted_internal_topic", return_value=False),
        patch("brand_chat.tools.today_date", return_value=date(2026, 12, 21)),
        patch("utils.ai_text.iter_responses_chat_with_tools", side_effect=fake_stream),
    ):
        ev1 = list(service.ask_stream(user, tenant, "List upcoming events"))
        ev2 = list(service.ask_stream(user, tenant, "List upcoming events"))

    assert stream_calls == 1
    assert ev1[-1][0] == "done" and ev1[-1][1]["cached"] is False
    assert ev2[-2] == ("delta", {"text": "All caught up."})
    assert ev2[-1][0] == "done" and ev2[-1][1]["cached"] is True


def test_repeat_cache_watermark_orm_sql_compiles():
    from django.db.models import Count, Max

    from recaps.models import CustomRecap

    qs = CustomRecap.objects.filter(
        tenant_id=1,
        approved=True,
        archived_at__isnull=True,
    )
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "approved" in sql and "archived_at" in sql
    agg_qs = qs.values("tenant_id").annotate(
        cnt=Count("id"), max_id=Max("id"), max_upd=Max("updated_at")
    )
    agg_sql, _agg_params = agg_qs.query.get_compiler("default").as_sql()
    assert "updated_at" in agg_sql


# ─── 5. 3 new Ignite-staff-only Admin Ops tools ────────────────────


def test_new_admin_ops_tools_strictly_gated_from_client_portal():
    client_tools = {t["function"]["name"] for t in tools.openai_tools(is_admin=False)}
    admin_tools = {t["function"]["name"] for t in tools.openai_tools(is_admin=True)}
    ctx = mcp.ToolContext(tenant_id=1, tenant_name="Alpha", user_id=1, connection=None)

    for name in NEW_ADMIN_OPS_TOOLS:
        assert name not in tools.CHAT_TOOLS
        assert name not in mcp.TOOLS
        assert name not in client_tools
        assert name in tools.ADMIN_OPS_TOOLS
        assert name in admin_tools
        assert tools.is_admin_ops_tool(name) is True
        assert tools.get_tool(name, is_admin=False) is None
        assert tools.get_tool(name, is_admin=True) is not None

        payload, count, ok = tools.run(ctx, name, {}, is_admin=False)
        assert ok is False and count == 0
        assert "no tool called" in payload["error"].lower()


def test_ops_ba_reliability_lookup_execution_and_brand_filter():
    ctx = mcp.ToolContext(tenant_id=7, tenant_name="Alpha Brew", user_id=1, connection=None)
    sample_rows = [
        {"ambassadorId": "10", "name": "Jane Doe", "reliabilityScore": 96, "completedShifts": 12}
    ]
    mock_qs = MagicMock()
    mock_qs.filter.return_value = mock_qs
    mock_qs.order_by.return_value = mock_qs
    mock_qs.first.return_value = SimpleNamespace(id=77, name="Beta Brands")

    with (
        patch("ambassadors.reliability.build_unified_ba_reliability_scorecard", return_value=sample_rows) as m_sc,
        patch("tenants.models.Tenant.active", return_value=mock_qs),
    ):
        payload, count, ok = tools.run(
            ctx,
            "ops_ba_reliability_lookup",
            {"days": 60, "limit": 5, "brand": "Beta"},
            is_admin=True,
        )
    assert ok is True and count == 1
    m_sc.assert_called_once_with(tenant_id=77, days=60, limit=5)
    assert payload["brand"] == "Beta Brands"
    assert payload["ambassadors"][0]["name"] == "Jane Doe"

    # Unmatched brand returns clean empty payload without calling scorecard.
    mock_qs.first.return_value = None
    with (
        patch("ambassadors.reliability.build_unified_ba_reliability_scorecard") as m_sc2,
        patch("tenants.models.Tenant.active", return_value=mock_qs),
    ):
        payload2, count2, ok2 = tools.run(
            ctx, "ops_ba_reliability_lookup", {"brand": "NoSuchBrand"}, is_admin=True
        )
    assert ok2 is True and count2 == 0 and payload2["ambassadors"] == []
    m_sc2.assert_not_called()


def test_ops_unbilled_revenue_summary_execution_and_validation():
    from strawberry.relay import to_base64

    ctx = mcp.ToolContext(tenant_id=7, tenant_name="Alpha Brew", user_id=1, connection=None)
    fake_rollup = SimpleNamespace(
        rows=[
            SimpleNamespace(
                tenant_id=to_base64("TenantType", 7),
                tenant_name="Alpha Brew",
                unbilled_events_count=3,
                estimated_revenue=1250.5,
                earliest_date="2026-10-01",
                latest_date="2026-12-10",
            ),
            SimpleNamespace(
                tenant_id=to_base64("TenantType", 9),
                tenant_name="Beta Soda",
                unbilled_events_count=2,
                estimated_revenue=800.0,
                earliest_date="2026-11-01",
                latest_date="2026-12-05",
            ),
        ]
    )
    with patch("billing.schema.compute_unbilled_revenue_rollup", return_value=fake_rollup) as m_bill:
        payload, count, ok = tools.run(
            ctx,
            "ops_unbilled_revenue_summary",
            {"start_date": "2026-10-01", "end_date": "2026-12-21"},
            is_admin=True,
        )
        assert ok is True and count == 5
        assert payload["ready_to_invoice_brands"] == 2
        assert payload["total_estimated_revenue"] == 2050.5
        m_bill.assert_called_once_with(date(2026, 10, 1), date(2026, 12, 21))

        # current_brand_only filters strictly to ctx.tenant_id
        p_scoped, c_scoped, ok_scoped = tools.run(
            ctx,
            "ops_unbilled_revenue_summary",
            {"current_brand_only": True, "start_date": "2026-10-01", "end_date": "2026-12-21"},
            is_admin=True,
        )
        assert ok_scoped is True and c_scoped == 3
        assert p_scoped["ready_to_invoice_brands"] == 1
        assert p_scoped["brands"][0]["brand"] == "Alpha Brew"

    # Bad date range raises ToolInputError -> ok=False
    bad_payload, bad_count, bad_ok = tools.run(
        ctx,
        "ops_unbilled_revenue_summary",
        {"start_date": "2026-12-21", "end_date": "2026-10-01"},
        is_admin=True,
    )
    assert bad_ok is False and bad_count == 0 and "end_date" in bad_payload["error"]


def test_ops_ai_spend_status_reads_24h_and_7d_snapshots():
    ctx = mcp.ToolContext(tenant_id=7, tenant_name="Alpha Brew", user_id=1, connection=None)

    def fake_snap(*, hours=24):
        if hours == 24:
            return {
                "windowHours": 24,
                "calls": 40,
                "errors": 1,
                "fallbacks": 2,
                "inputTokens": 100000,
                "cachedTokens": 75000,
                "outputTokens": 15000,
                "reasoningTokens": 2000,
                "cacheHitRatePct": 75.0,
                "flexSharePct": 25.0,
                "avgLatencyMs": 820,
                "windowSpendUsd": 1.25,
                "dailySpendUsd": 1.25,
                "dailyCapUsd": 50.0,
                "capExceeded": False,
                "storeDisabled": True,
                "promptCacheRetention": "24h",
                "byFeature": [{"key": "chat_tools", "spendUsd": 0.9}],
                "byModel": [{"key": "gpt-6.2-sol", "spendUsd": 0.8}],
                "byTenant": [{"key": "7:Alpha Brew", "spendUsd": 0.7}],
            }
        return {
            "windowHours": 168,
            "calls": 280,
            "errors": 3,
            "fallbacks": 4,
            "inputTokens": 700000,
            "cachedTokens": 500000,
            "outputTokens": 100000,
            "reasoningTokens": 10000,
            "cacheHitRatePct": 71.4,
            "flexSharePct": 20.0,
            "avgLatencyMs": 790,
            "windowSpendUsd": 9.4,
            "byFeature": [],
            "byModel": [],
            "byTenant": [],
        }

    with patch("utils.ai_telemetry.get_ai_telemetry_snapshot", side_effect=fake_snap) as m_tel:
        payload, count, ok = tools.run(ctx, "ops_ai_spend_status", {}, is_admin=True)
    assert ok is True and count == 40
    assert m_tel.call_count == 2
    assert payload["last_24h"]["spend_usd"] == 1.25
    assert payload["last_24h"]["cache_hit_rate_pct"] == 75.0
    assert payload["last_7d"]["spend_usd"] == 9.4
    assert payload["daily_cap_usd"] == 50.0
    assert payload["cap_exceeded"] is False
    assert payload["store_disabled"] is True
    assert admin_ops_tools.ops_ai_spend_status is tools.ADMIN_OPS_TOOLS["ops_ai_spend_status"].handler
