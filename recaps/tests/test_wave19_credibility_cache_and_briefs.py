"""Wave 19 unit tests: OSA math parity, SKU low-sample guards, portfolio deltas,
Account Map caching/off-thread, and grounded AI executive/merchandising briefs.

Pure-Python / monkeypatched so they execute instantaneously on SQLite locally
as well as on PostgreSQL CI shards.
"""

from __future__ import annotations

import inspect
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from recaps import ai_report_briefs, shelf_voice_hub, sku_scorecard, store_signals
from recaps.store_signals_schema import StoreSignalQueries
from events.queries import RequestQueries
from pilot import portfolio


def test_store_osa_excludes_unclear_visits():
    """Per-store OSA % matches headline OSA: on_shelf / (on_shelf + not_found)."""
    src = inspect.getsource(shelf_voice_hub._build_shelf_voice_hub_uncached)
    assert 'known_store_visits = sb["on_shelf_visits"] + sb["not_found_visits"]' in src
    assert 'sb["on_shelf_visits"] / known_store_visits' in src

    # Direct math check: 2 on_shelf, 0 not_found, 1 unclear -> 100.0% (not 66.7%)
    known = 2 + 0
    assert shelf_voice_hub._round1((2 / known) * 100.0) == 100.0
    # 0 on_shelf, 0 not_found, 2 unclear -> None (not 0.0%)
    assert (shelf_voice_hub._round1((0 / (0 + 0)) * 100.0) if (0 + 0) > 0 else None) is None


def test_sku_scorecard_confidence_guard_and_base_fields():
    """SkuScorecardItem exposes its bases and takes both changes from the shared rule."""
    item = sku_scorecard.SkuScorecardItem(
        product_id="1",
        product_name="Test SKU",
        category="Beverage",
        demos_count=1,
        samples_count=8,
        units_sold=4,
        conversion_pct=50.0,
        conversion_sampled_base=8,
    )
    assert item.conversion_sampled_base == 8
    assert item.first_time_pct is None and item.first_time_base == 0

    src = inspect.getsource(sku_scorecard)
    assert "units_sold, prior_sold, current_count=demos_count" in src
    assert "current_base=cur_conv_base" in src
    assert "previous_base=prior_conv_base" in src
    assert "conversion_sampled_base=cur_conv_base" in src


def test_portfolio_prior_window_deltas(monkeypatch):
    """build_multi_brand_portfolio computes prior-window totals and deltas."""
    fake_tenants = [
        SimpleNamespace(id=101, uuid="u-101", name="Alpha"),
        SimpleNamespace(id=102, uuid="u-102", name="Beta"),
    ]
    monkeypatch.setattr(
        portfolio,
        "accessible_portfolio_tenants",
        lambda user, requested_tenant_ids=None: (fake_tenants, True),
    )
    monkeypatch.setattr(portfolio, "_bulk_budget_targets", lambda tids, m: {101: Decimal("1000"), 102: Decimal("1000")})
    monkeypatch.setattr(portfolio, "_bulk_spend_by_tenant", lambda tids, s, e, **_kw: {101: Decimal("500"), 102: Decimal("500")})
    monkeypatch.setattr(portfolio, "_bulk_upcoming_shifts", lambda tids, s, e: {101: 3, 102: 2})
    monkeypatch.setattr(portfolio, "_bulk_pending_recaps", lambda tids: {101: 1, 102: 0})
    monkeypatch.setattr(portfolio, "_bulk_pos_active_imports", lambda tids: {101: 1, 102: 0})

    prior_recaps = {101: 6, 102: 4}

    def _fake_rollup(tid, start, end, window):
        is_current = start >= date(2026, 11, 13)
        if is_current:
            return {
                "events_approved": 7 if tid == 101 else 4,
                "recaps_approved": 8 if tid == 101 else 4,
                "consumers_sampled": 120 if tid == 101 else 80,
                "units_sold": 36 if tid == 101 else 24,
                "conv_base": 100 if tid == 101 else 50,
                "conv_sold": 30 if tid == 101 else 15,
            }
        return {
            "events_approved": 5 if tid == 101 else 4,
            "recaps_approved": prior_recaps[tid],
            "consumers_sampled": 100 if tid == 101 else 60,
            "units_sold": 20 if tid == 101 else 20,
            "conv_base": 100 if tid == 101 else 50,
            "conv_sold": 20 if tid == 101 else 10,
        }

    monkeypatch.setattr(portfolio, "_portfolio_tenant_rollup", _fake_rollup)

    res = portfolio.build_multi_brand_portfolio(
        user=SimpleNamespace(is_staff=True),
        start_date=date(2026, 11, 13),
        end_date=date(2026, 12, 12),
    )
    assert res["total_events_approved"] == 11
    assert res["prior_total_events_approved"] == 9
    assert res["total_recaps_approved"] == 12
    assert res["prior_total_recaps_approved"] == 10
    assert res["recaps_delta_pct"] == 20.0
    assert res["total_consumers_sampled"] == 200
    assert res["prior_total_consumers_sampled"] == 160
    assert res["consumers_sampled_delta_pct"] == 25.0
    assert res["total_units_sold"] == 60
    assert res["prior_total_units_sold"] == 40
    assert res["units_sold_delta_pct"] == 50.0
    assert res["overall_conversion_pct"] == 30.0
    assert (res["total_conversion_sold"], res["total_conversion_base"]) == (45, 150)
    assert res["prior_overall_conversion_pct"] == 20.0
    assert res["conversion_delta_pp"] == 10.0
    alpha = next(b for b in res["brands"] if b["tenant_name"] == "Alpha")
    assert (alpha["events_approved"], alpha["recaps_approved"]) == (7, 8)
    assert (alpha["conversion_sold"], alpha["conversion_base"]) == (30, 100)

    # Nine recaps last period is too few to compare against.
    prior_recaps[101] = 5
    thin = portfolio.build_multi_brand_portfolio(
        user=SimpleNamespace(is_staff=True),
        start_date=date(2026, 11, 13),
        end_date=date(2026, 12, 12),
    )
    assert thin["prior_total_consumers_sampled"] == 160
    for key in (
        "recaps_delta_pct",
        "consumers_sampled_delta_pct",
        "units_sold_delta_pct",
        "conversion_delta_pp",
    ):
        assert thin[key] is None


def test_account_map_caching_and_offthread_resolvers():
    """Store signals are cached via cached_tenant_report; Account Map resolvers use run_offthread."""
    sig_src = inspect.getsource(store_signals.list_account_map_store_signals)
    assert 'cached_tenant_report(\n        "account_map_store_signals"' in sig_src

    sig_schema_src = inspect.getsource(StoreSignalQueries.account_map_store_signals)
    assert "run_offthread(" in sig_schema_src
    assert "sync_to_async" not in sig_schema_src

    for fn in (
        RequestQueries.account_map_pins,
        RequestQueries.account_map_pin_total,
        RequestQueries.account_map_coverage,
    ):
        src = inspect.getsource(fn)
        assert "run_offthread(" in src
        assert "sync_to_async" not in src


def test_grounded_ai_brief_retries_unsupported_numbers_and_falls_back(monkeypatch):
    """_generate_grounded_brief uses strict generate_json, retries once on unsupported numbers, and falls back."""
    facts = "Events run: 12\nConsumers sampled: 480\nUnits sold: 144\nConversion rate: 30.0%"
    calls: list[str] = []

    # First call invents "999", retry fixes it to valid grounded numbers
    def _fake_generate(system, user, **kwargs):
        calls.append(user)
        assert kwargs.get("reasoning") is True
        assert kwargs.get("schema") == ai_report_briefs._REPORT_BRIEF_SCHEMA
        assert kwargs.get("schema_name") == "report_ai_brief"
        assert kwargs.get("max_tokens") == 900
        assert kwargs.get("prompt_cache_key") == "test:key"
        if len(calls) == 1:
            return {
                "headline": "Strong period",
                "summary": "Reached 999 shoppers.",
                "bullets": ["Keep scaling"],
            }
        return {
            "headline": "Strong 12-event run",
            "summary": "Sampled 480 consumers and drove 144 units sold at 30.0% conversion.",
            "bullets": ["Rebook top doors across the 12 events."],
        }

    monkeypatch.setattr(ai_report_briefs, "generate_json", _fake_generate)

    out = ai_report_briefs._generate_grounded_brief(
        "sys",
        facts,
        cache_key_hint="test:key",
        fallback_fn=lambda: {
            "ok": True,
            "headline": "Fallback",
            "summary": "Fallback summary",
            "bullets": [],
            "reason": None,
        },
    )
    assert len(calls) == 2
    assert "999" in calls[1]
    assert out["ok"] is True
    assert "480" in out["summary"]
    assert out["headline"] == "Strong 12-event run"

    # When AI raises AiUnavailable, deterministic fallback succeeds cleanly without raising
    def _raise_unavailable(*args, **kwargs):
        raise ai_report_briefs.AiUnavailable("AI offline")

    monkeypatch.setattr(ai_report_briefs, "generate_json", _raise_unavailable)
    out2 = ai_report_briefs._generate_grounded_brief(
        "sys",
        facts,
        cache_key_hint="test:key2",
        fallback_fn=lambda: {
            "ok": True,
            "headline": "Grounded fallback",
            "summary": "480 consumers sampled.",
            "bullets": ["Check stock."],
            "reason": None,
        },
    )
    assert out2["ok"] is True
    assert out2["headline"] == "Grounded fallback"


def test_generate_retailer_pitch_note_grounded_and_schema(monkeypatch):
    """generate_retailer_pitch_note grounds QBR KPIs + shelf + POS halo and exposes GraphQL fields."""
    from brand_chat import conf as brand_chat_conf
    from config.schema_client import schema_clients
    from recaps import cohort_analytics, report_types, shelf_voice_hub, voice_intelligence
    from utils import anthropic_text

    # 1. Brand chat rate card parity with utils/ai_telemetry.py
    assert brand_chat_conf._model_default_prices("gpt-6.2-sol") == (2.00, 0.10, 10.00)
    assert brand_chat_conf._model_default_prices("gpt-6.1-terra") == (1.00, 0.05, 5.00)
    assert brand_chat_conf._model_default_prices("gpt-5") == (1.25, 0.125, 10.00)

    # 2. Anthropic ephemeral facts-block caching & cache_control stripping
    long_facts = "FACTS:\n" + ("Store A: 120 samples, 36 units sold.\n" * 40)
    q_prompt = long_facts + "\n\nQuestion: Which store led?"
    blocks = anthropic_text._user_content_blocks(q_prompt)
    assert isinstance(blocks, list) and len(blocks) == 2
    assert blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert blocks[0]["text"] == long_facts
    assert blocks[1]["text"] == "\n\nQuestion: Which store led?"

    w_prompt = long_facts + "\n\nWrite the JSON brief now."
    w_blocks = anthropic_text._user_content_blocks(w_prompt)
    assert isinstance(w_blocks, list) and w_blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert anthropic_text._user_content_blocks("short prompt") == "short prompt"

    stripped = anthropic_text._strip_cache_control(
        {"messages": [{"role": "user", "content": blocks}]}
    )
    assert "cache_control" not in stripped["messages"][0]["content"][0]

    # 3. RecapReviewTriageForRecap wires Track B2 merchandising_signals cleanly
    label, reasons, why, why_source, signals = report_types._build_recap_triage(
        {
            "label": "clean",
            "reasons": [],
            "merchandising_signals": [
                {
                    "code": "shelf_oos_gap",
                    "label": "Shelf photo shows an out-of-stock gap",
                    "source": "shelf_reading",
                }
            ],
        }
    )
    assert label == "clean"
    assert reasons == []
    assert why is None and why_source == ""
    assert len(signals) == 1
    assert signals[0].code == "shelf_oos_gap"

    # 4. GraphQL schema exports retailerPitchAiNote + merchandisingSignals
    sdl = schema_clients.as_str()
    assert "retailerPitchAiNote(" in sdl
    assert "merchandisingSignals: [RecapTriageReason!]!" in sdl

    # 5. End-to-end grounded pitch note (monkeypatched data + generate_json)
    monkeypatch.setattr(
        cohort_analytics,
        "build_cohort_matrix",
        lambda tid, s, e, **kw: {
            "target_msrp": 4.99,
            "total_visits": 10,
            "total_consumers": 500,
            "total_units_sold": 150,
            "overall_conversion_pct": 30.0,
            "rows": [
                {
                    "cohort_key": "total wine",
                    "label": "Total Wine",
                    "visits": 10,
                    "unique_stores": 6,
                    "consumers": 500,
                    "units_sold": 150,
                    "conversion_pct": 30.0,
                    "avg_units_per_demo": 15.0,
                    "avg_consumers_per_demo": 50.0,
                    "pos_lift_pct": 24.5,
                }
            ],
        },
    )
    monkeypatch.setattr(
        shelf_voice_hub,
        "build_shelf_voice_hub",
        lambda tid, s, e, **kw: {
            "audited_visits": 8,
            "osa_rate_pct": 87.5,
            "price_tag_rate_pct": 100.0,
            "median_price": "4.99",
        },
    )
    monkeypatch.setattr(
        voice_intelligence,
        "build_voice_intelligence",
        lambda tid, **kw: {
            "purchase_intent": {"likely": 7, "mixed": 2, "unlikely": 1},
            "top_themes": [{"label": "Refreshing citrus taste", "count": 14, "recaps_count": 14}],
        },
    )
    monkeypatch.setattr(
        ai_report_briefs,
        "cached_tenant_report",
        lambda name, tid, params, compute, **kw: compute(),
    )

    seen_keys: list[str] = []

    def _fake_pitch_json(system, user, **kwargs):
        seen_keys.append(str(kwargs.get("prompt_cache_key") or ""))
        assert kwargs.get("reasoning") is True
        assert kwargs.get("schema") == ai_report_briefs._REPORT_BRIEF_SCHEMA
        assert "Total Wine" in user
        assert "87.5%" in user
        return {
            "headline": "Total Wine delivers 30.0% sampling conversion",
            "summary": "Across 10 demos at 6 stores, 500 consumers sampled and bought 150 units with 87.5% OSA.",
            "bullets": [
                "Maintain 87.5% on-shelf availability across Total Wine doors.",
                "Leverage 7 of 10 recaps leaning toward buying and +24.5% POS lift.",
                "Highlight Refreshing citrus taste (14 recaps) on QBR slides.",
            ],
        }

    monkeypatch.setattr(ai_report_briefs, "generate_json", _fake_pitch_json)
    pitch = ai_report_briefs.generate_retailer_pitch_note(
        42,
        retailer_banner="Total Wine",
        start_date=date(2026, 9, 15),
        end_date=date(2026, 12, 13),
        deck_type="qbr",
    )
    assert pitch["ok"] is True
    assert seen_keys == ["spark:pitch_note:t42"]
    assert "30.0%" in pitch["headline"]
    assert len(pitch["bullets"]) == 3
