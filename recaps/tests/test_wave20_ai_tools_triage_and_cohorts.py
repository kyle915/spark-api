"""Wave 20 backend unit tests: strict json_schema briefs, retailer pitch AI note,
rate-card parity, 5 new Ask Spark tools, non-blocking retail shelf triage signals,
and repeat-visit curve fatigued door detection.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from brand_chat import conf as chat_conf
from brand_chat import tools as chat_tools
from recaps import ai_report_briefs, cohort_analytics, review_triage
from spark_mcp import tools as mcp_tools
from utils import ai_telemetry


def test_brand_chat_rate_card_matches_ai_telemetry():
    assert chat_conf._model_default_prices("gpt-6.2-sol") == (2.00, 0.10, 10.00)
    assert chat_conf._model_default_prices("gpt-6.1-terra") == (1.00, 0.05, 5.00)
    assert (
        chat_conf._model_default_prices("gpt-6.2-sol")
        == ai_telemetry._MODEL_PRICING_PER_M["gpt-6.2-sol"]
    )
    assert (
        chat_conf._model_default_prices("gpt-6.1-terra")
        == ai_telemetry._MODEL_PRICING_PER_M["gpt-6.1-terra"]
    )


def test_strict_json_schema_brief_and_retailer_pitch_note(monkeypatch):
    captured: list[dict] = []

    def _fake_generate_json(system, user, **kwargs):
        captured.append(kwargs)
        return {
            "headline": "Strong Sprouts velocity across 12 demos",
            "summary": "Across 12 demos, Sprouts sampled 480 consumers and drove 144 units sold at 30.0% conversion.",
            "bullets": [
                "Expand weekend activations across top Sprouts doors based on 30.0% conversion.",
                "Highlight 144 units sold across 12 demos in the upcoming buyer review.",
                "Maintain consistent shelf presence across the 480 sampled shoppers.",
            ],
        }

    monkeypatch.setattr(ai_report_briefs, "generate_json", _fake_generate_json)
    out = ai_report_briefs._generate_grounded_brief(
        "sys",
        "Demos: 12\nConsumers sampled: 480\nUnits sold: 144\nConversion rate: 30.0%",
        cache_key_hint="spark:pitch_note:t1",
        fallback_fn=lambda: {
            "ok": True,
            "headline": "Fallback",
            "summary": "Fallback",
            "bullets": [],
            "reason": None,
        },
    )
    assert out["ok"] is True
    assert captured[0]["schema"] is ai_report_briefs._REPORT_BRIEF_SCHEMA
    assert captured[0]["schema_name"] == "report_ai_brief"
    assert captured[0]["reasoning"] is True
    assert captured[0]["prompt_cache_key"] == "spark:pitch_note:t1"


def test_five_new_ask_spark_tools_and_cost_bucket_totals():
    new_brand_tools = {
        "get_store_signals",
        "get_budget_pacing_and_roi_leaderboard",
        "get_buyer_report_and_merchandising_lift",
        "get_store_dossier_and_coverage",
    }
    assert new_brand_tools.issubset(set(mcp_tools.TOOLS.keys()))
    assert new_brand_tools.issubset(set(chat_tools.CHAT_TOOLS.keys()))

    # Admin-only ops tool isolation
    assert "ops_clean_recap_triage_queue" in chat_tools.ADMIN_OPS_TOOLS
    assert "ops_clean_recap_triage_queue" not in chat_tools.CHAT_TOOLS
    assert "ops_clean_recap_triage_queue" not in mcp_tools.TOOLS
    assert chat_tools.get_tool("ops_clean_recap_triage_queue", is_admin=False) is None
    assert chat_tools.get_tool("ops_clean_recap_triage_queue", is_admin=True) is not None

    # Fixed _cost_bucket_totals unit cost math
    totals = mcp_tools._cost_bucket_totals(
        [
            {
                "visit_count": 4,
                "complete_visit_count": 4,
                "incomplete_visit_count": 0,
                "known_total_cost": "1000.00",
                "supported_cost": "1000.00",
                "samples_distributed": 500,
                "rep_observed_units": 200,
            }
        ]
    )
    assert totals["cost_per_sample"] == "2.00"
    assert totals["cost_per_observed_unit"] == "5.00"


def test_review_triage_separates_non_blocking_merchandising_signals():
    fake_file_oos = SimpleNamespace(
        shelf_reading=SimpleNamespace(
            status="read",
            product_on_shelf="yes",
            out_of_stock_gap="yes",
            price_tag_visible="no",
        ),
        shelf_correction=None,
    )
    fake_file_missing = SimpleNamespace(
        shelf_reading=SimpleNamespace(
            status="read",
            product_on_shelf="no",
            out_of_stock_gap="no",
            price_tag_visible="yes",
        ),
        shelf_correction=None,
    )

    def _effective(reading, correction):
        src = correction or reading
        return {
            "product_on_shelf": src.product_on_shelf,
            "out_of_stock_gap": src.out_of_stock_gap,
            "price_tag_visible": src.price_tag_visible,
        }

    blocking_1, merch_1 = review_triage._shelf_reasons_from_files(
        [fake_file_oos], "read", "yes", "no", _effective
    )
    assert blocking_1 == []
    assert {m["code"] for m in merch_1} == {
        "shelf_oos_gap",
        "shelf_missing_price_tag",
    }

    blocking_2, merch_2 = review_triage._shelf_reasons_from_files(
        [fake_file_missing], "read", "yes", "no", _effective
    )
    assert {r["code"] for r in blocking_2} == {"shelf_product_missing"}
    assert merch_2 == []


def test_repeat_visit_curve_detects_fatigued_stores():
    rows = [
        # Over-rotated door: Visit #1-2 at 40% conv, Visit #3-4 drops to 15% (-25pp)
        {
            "store_key": "store:fatigued",
            "store": "Whole Foods Lamar",
            "banner": "Whole Foods",
            "city": "Austin",
            "state": "TX",
            "day": date(2026, 8, 1),
            "recap_key": "C1",
            "in_window": True,
            "consumers": 50,
            "base": 50,
            "units": 20,
        },
        {
            "store_key": "store:fatigued",
            "store": "Whole Foods Lamar",
            "banner": "Whole Foods",
            "city": "Austin",
            "state": "TX",
            "day": date(2026, 9, 1),
            "recap_key": "C2",
            "in_window": True,
            "consumers": 50,
            "base": 50,
            "units": 20,
        },
        {
            "store_key": "store:fatigued",
            "store": "Whole Foods Lamar",
            "banner": "Whole Foods",
            "city": "Austin",
            "state": "TX",
            "day": date(2026, 10, 1),
            "recap_key": "C3",
            "in_window": True,
            "consumers": 50,
            "base": 50,
            "units": 8,
        },
        {
            "store_key": "store:fatigued",
            "store": "Whole Foods Lamar",
            "banner": "Whole Foods",
            "city": "Austin",
            "state": "TX",
            "day": date(2026, 11, 1),
            "recap_key": "C4",
            "in_window": True,
            "consumers": 50,
            "base": 50,
            "units": 7,
        },
    ]
    res = cohort_analytics.compute_repeat_visit_curve_from_rows(rows)
    fatigued = res["fatigued_stores"]
    assert len(fatigued) == 1
    assert fatigued[0]["store_key"] == "store:fatigued"
    assert fatigued[0]["visits"] == 4
    assert fatigued[0]["early_conversion_pct"] == 40.0
    assert fatigued[0]["recent_conversion_pct"] == 15.0
    assert fatigued[0]["conversion_drop_pp"] == 25.0
