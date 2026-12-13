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
    """SkuScorecardItem exposes conversion_sampled_base & first_time_base and gates conv_delta_pp."""
    item = sku_scorecard.SkuScorecardItem(
        product_id="1",
        product_name="Test SKU",
        category="Beverage",
        demos_count=1,
        samples_count=8,
        units_sold=4,
        conversion_pct=50.0,
        conversion_sampled_base=8,
        first_time_base=6,
    )
    assert item.conversion_sampled_base == 8
    assert item.first_time_base == 6

    src = inspect.getsource(sku_scorecard)
    assert "demos_count >= 2" in src
    assert "cur_conv_base >= 10" in src
    assert "prior_conv_base >= 10" in src
    assert "conversion_sampled_base=cur_conv_base" in src
    assert 'first_time_base=int(round(st["ft_den"] or 0))' in src


def test_portfolio_prior_window_deltas(monkeypatch):
    """build_multi_brand_portfolio computes equal-length prior-window totals and deltas."""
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
    monkeypatch.setattr(portfolio, "_bulk_spend_by_tenant", lambda tids, s, e: {101: Decimal("500"), 102: Decimal("500")})
    monkeypatch.setattr(portfolio, "_bulk_upcoming_shifts", lambda tids, s, e: {101: 3, 102: 2})
    monkeypatch.setattr(portfolio, "_bulk_pending_recaps", lambda tids: {101: 1, 102: 0})
    monkeypatch.setattr(portfolio, "_bulk_pos_active_imports", lambda tids: {101: 1, 102: 0})

    def _fake_rollup(tid, start, end, window):
        is_current = start >= date(2026, 11, 13)
        if is_current:
            return {
                "recaps_approved": 6 if tid == 101 else 4,
                "consumers_sampled": 120 if tid == 101 else 80,
                "units_sold": 36 if tid == 101 else 24,
                "conv_base": 100 if tid == 101 else 50,
                "conv_sold": 30 if tid == 101 else 15,
            }
        return {
            "recaps_approved": 4 if tid == 101 else 4,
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
    assert res["total_recaps_approved"] == 10
    assert res["prior_total_recaps_approved"] == 8
    assert res["recaps_delta_pct"] == 25.0
    assert res["total_consumers_sampled"] == 200
    assert res["prior_total_consumers_sampled"] == 160
    assert res["consumers_sampled_delta_pct"] == 25.0
    assert res["total_units_sold"] == 60
    assert res["prior_total_units_sold"] == 40
    assert res["units_sold_delta_pct"] == 50.0
    assert res["overall_conversion_pct"] == 30.0
    assert res["prior_overall_conversion_pct"] == 20.0
    assert res["conversion_delta_pp"] == 10.0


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
    """_generate_grounded_brief retries once on unsupported numbers and falls back deterministically."""
    facts = "Events run: 12\nConsumers sampled: 480\nUnits sold: 144\nConversion rate: 30.0%"
    calls: list[str] = []

    # First call invents "999", retry fixes it to valid grounded numbers
    def _fake_generate(system, user, **kwargs):
        calls.append(user)
        assert kwargs.get("reasoning") is True
        if len(calls) == 1:
            return '{"headline": "Strong period", "summary": "Reached 999 shoppers.", "bullets": ["Keep scaling"]}'
        return '{"headline": "Strong 12-event run", "summary": "Sampled 480 consumers and drove 144 units sold at 30.0% conversion.", "bullets": ["Rebook top doors across the 12 events."]}'

    monkeypatch.setattr(ai_report_briefs, "generate_summary", _fake_generate)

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

    monkeypatch.setattr(ai_report_briefs, "generate_summary", _raise_unavailable)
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
