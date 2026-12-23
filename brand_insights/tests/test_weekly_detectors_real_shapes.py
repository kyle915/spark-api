"""Regression tests for brand_insights.weekly_detectors against real service payload shapes.

Guards against mocked-key drift:
- ``compute_repeat_visit_curve_from_rows`` emits ``by_visit_ordinal`` entries keyed
  by ``"key"`` (not ``"bucket"``) and full-sentence ``recommended_cadence``.
- ``build_shelf_voice_hub`` emits string ``"median_price"``, string ``"latest_price"``,
  and ``"store_name"`` (not ``"store_label"``).
- ``_compute_scorecard_sync`` emits ``SkuRetailerPerformance(retailer_name=...)``
  objects (not ``.name``).
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from brand_insights import detectors as insight_detectors, weekly_detectors
from recaps.cohort_analytics import compute_repeat_visit_curve_from_rows
from recaps.explain_text import unsupported_numbers, wrong_direction
from recaps.sku_scorecard import SkuRetailerPerformance, SkuScorecardItem, TenantSkuScorecard


JARGON = re.compile(
    r"\b(sku|banners?|cadence|breakout|under-indexed|rebook\w*|doors?|fatigued?|"
    r"compound\w*|audited|msrp|median|est|avg|pts|wks)\b",
    re.I,
)


def _assert_plain(finding):
    for text in (finding.template, finding.facts_text, finding.subject):
        assert JARGON.search(text) is None, text


def _assert_finding_numbers_valid(finding):
    _assert_plain(finding)
    assert unsupported_numbers(finding.template, finding.facts_text) == []
    assert wrong_direction(finding.template, finding.directions) is False
    assert ".." not in finding.template


def test_store_fatigue_rebook_handles_real_repeat_visit_curve_shape_fatigue_and_compounding():
    today = date(2026, 12, 8)
    rec_start = date(2026, 12, 7)
    rec_end = today

    # Build real curve rows via compute_repeat_visit_curve_from_rows (no hand-rolled dict keys):
    # 5 stores each visited 4 times so visit_1 has 5 demos and visit_4_plus has 5 demos.
    fatigue_rows = []
    for s_idx in range(1, 6):
        sk = f"sprouts:{100 + s_idx}"
        for v_idx in range(4):
            visit_day = today - timedelta(days=(3 - v_idx) * 28 + s_idx)
            units = 40 if v_idx == 0 else (28 if v_idx < 3 else 18)
            fatigue_rows.append(
                {
                    "store_key": sk,
                    "store": f"Sprouts #{100 + s_idx}",
                    "banner": "Sprouts",
                    "day": visit_day,
                    "in_window": True,
                    "consumers": 100,
                    "units": units,
                    "base": 100,
                    "ft_num": 50,
                    "ft_den": 100,
                }
            )

    real_fatigue_curve = compute_repeat_visit_curve_from_rows(fatigue_rows)
    assert all("key" in row and "bucket" not in row for row in real_fatigue_curve["by_visit_ordinal"])

    with patch(
        "recaps.cohort_analytics.build_repeat_visit_curve",
        return_value=real_fatigue_curve,
    ):
        findings = weekly_detectors.detect_store_fatigue_rebook(1, today, rec_start, rec_end)

    assert len(findings) == 1
    finding, s_d, e_d = findings[0]
    assert (s_d, e_d) == (rec_start, rec_end)
    assert finding.code == insight_detectors.CODE_STORE_FATIGUE_REBOOK
    assert finding.directions == {"conversion": "down"}
    assert finding.template == (
        "Repeat visits convert less: 18.0% on the fourth visit or later (5 demos), "
        "against 40.0% on the first (5 demos). Sprouts #101 fell the most, from 34.0% "
        "on its first two visits to 23.0% on its last two: "
        "book other stores before it. Go back to a store after 3–5 weeks: return visits "
        "then converted best, at 24.7% over 15 visits."
    )
    _assert_finding_numbers_valid(finding)

    # Compounding lift case (Visit #4+ >= 1.15x Visit #1)
    compounding_rows = []
    for s_idx in range(1, 6):
        sk = f"heb:{200 + s_idx}"
        for v_idx in range(4):
            visit_day = today - timedelta(days=(3 - v_idx) * 28 + s_idx)
            units = 25 if v_idx == 0 else (30 if v_idx < 3 else 38)
            compounding_rows.append(
                {
                    "store_key": sk,
                    "store": f"H-E-B #{200 + s_idx}",
                    "banner": "H-E-B",
                    "day": visit_day,
                    "in_window": True,
                    "consumers": 100,
                    "units": units,
                    "base": 100,
                    "ft_num": 40,
                    "ft_den": 100,
                }
            )
    real_lift_curve = compute_repeat_visit_curve_from_rows(compounding_rows)
    with patch(
        "recaps.cohort_analytics.build_repeat_visit_curve",
        return_value=real_lift_curve,
    ):
        lift_findings = weekly_detectors.detect_store_fatigue_rebook(1, today, rec_start, rec_end)

    assert len(lift_findings) == 1
    lift_finding = lift_findings[0][0]
    assert lift_finding.directions == {"conversion": "up"}
    assert lift_finding.template == (
        "Repeat visits convert more: 38.0% on the fourth visit or later (5 demos), "
        "against 25.0% on the first (5 demos). Book another visit at the stores that "
        "sold the most. Go back to a store after 3–5 weeks: return "
        "visits then converted best, at 32.7% over 15 visits."
    )
    _assert_finding_numbers_valid(lift_finding)

    # A store with one good visit is named, with its town.
    compounding_rows.append(
        {**compounding_rows[0], "store_key": "heb:300", "store": "H-E-B #300",
         "city": "Waco", "state": "TX", "day": today, "units": 45}
    )
    with patch(
        "recaps.cohort_analytics.build_repeat_visit_curve",
        return_value=compute_repeat_visit_curve_from_rows(compounding_rows),
    ):
        named = weekly_detectors.detect_store_fatigue_rebook(1, today, rec_start, rec_end)[0][0]
    assert (
        "H-E-B #300 — Waco, TX has had one visit, at 45.0% conversion: book it again."
        in named.template
    )
    _assert_finding_numbers_valid(named)


def test_msrp_price_drift_handles_string_median_price_and_store_name():
    today = date(2026, 12, 8)
    week_start = date(2026, 11, 30)
    week_end = date(2026, 12, 6)
    fake_tenant = SimpleNamespace(id=1, name="Shelf Brand")

    # Exact shape emitted by recaps.shelf_voice_hub._build_shelf_voice_hub_uncached
    real_hub_payload = {
        "status": "ready",
        "median_price": "3.49",
        "stores": [
            {
                "store_key": "whole-foods-lamar",
                "store_name": "Whole Foods Lamar",
                "market": "Austin, TX",
                "state_code": "TX",
                "latest_price": "4.29",
            },
            {
                "store_key": "unpriced-door",
                "store_name": "Sprouts South",
                "market": "Austin, TX",
                "state_code": "TX",
                "latest_price": None,
            },
        ],
    }

    with (
        patch("tenants.models.Tenant.objects.filter") as mock_tf,
        patch("tenants.brand_kit.effective_target_msrp", return_value=None),
        patch("recaps.shelf_voice_hub.build_shelf_voice_hub", return_value=real_hub_payload),
    ):
        mock_tf.return_value.first.return_value = fake_tenant
        findings = weekly_detectors.detect_msrp_price_drift(1, today, week_start, week_end)

    assert len(findings) == 1
    finding = findings[0][0]
    assert finding.subject == "Whole Foods Lamar"
    assert finding.template == (
        "The shelf price at Whole Foods Lamar was $4.29, 22.9% above the middle price "
        "across your stores ($3.49). Ask the store to check it."
    )
    _assert_finding_numbers_valid(finding)


def test_stock_runway_says_what_is_left_and_what_to_do():
    item = SimpleNamespace(
        id=7, market="Austin", sku_label="Classic Lemon", quantity_on_hand=6, unit_type="cases"
    )
    runway = {
        7: {
            "upcoming_demos_in_market": 1,
            "estimated_cases_needed": 8,
            "estimated_weeks_of_supply": 1.5,
            "projected_runout_date": "2026-12-19",
        }
    }
    with (
        patch("tenants.models.Tenant.objects.filter"),
        patch("inventory.models.StorageStockItem.objects.filter") as stock,
        patch("inventory.service.compute_stock_runway", return_value=runway),
    ):
        stock.return_value.select_related.return_value.order_by.return_value = [item]
        found = weekly_detectors.detect_market_stock_runway(
            1, date(2026, 12, 8), date(2026, 11, 30), date(2026, 12, 6)
        )
    finding = found[0][0]
    assert finding.template == (
        "Austin has 6 cases of Classic Lemon left, about 1.5 weeks of supply. 1 demo "
        "coming up there will need about 8.0 cases. Send more before Dec 19, when it is "
        "due to run out."
    )
    _assert_finding_numbers_valid(finding)


def test_sku_retailer_mismatch_reads_sku_retailer_performance_retailer_name():
    today = date(2026, 12, 8)
    rec_start = date(2026, 12, 7)
    rec_end = today
    fake_tenant = SimpleNamespace(id=1, name="SKU Brand")

    real_scorecard = TenantSkuScorecard(
        items=[
            SkuScorecardItem(
                product_id="101",
                product_name="Blood Orange",
                category="Beverage",
                demos_count=8,
                samples_count=400,
                units_sold=160,
                conversion_pct=40.0,
                top_retailers=[
                    SkuRetailerPerformance(
                        retailer_name="Total Wine & More",
                        demos_count=5,
                        samples_count=260,
                        units_sold=115,
                        units_per_demo=23.0,
                    )
                ],
            ),
            SkuScorecardItem(
                product_id="102",
                product_name="Classic Lemon",
                category="Beverage",
                demos_count=7,
                samples_count=350,
                units_sold=70,
                conversion_pct=20.0,
                top_retailers=[
                    SkuRetailerPerformance(
                        retailer_name="Kroger",
                        demos_count=7,
                        samples_count=350,
                        units_sold=70,
                        units_per_demo=10.0,
                    )
                ],
            ),
        ],
        total_skus=2,
        total_demos=15,
        total_samples=750,
        total_units_sold=230,
    )

    with (
        patch("tenants.models.Tenant.objects.filter") as mock_tf,
        patch("recaps.sku_scorecard._compute_scorecard_sync", return_value=real_scorecard),
    ):
        mock_tf.return_value.first.return_value = fake_tenant
        findings = weekly_detectors.detect_sku_retailer_mismatch(1, today, rec_start, rec_end)

    assert len(findings) == 1
    finding = findings[0][0]
    assert finding.facts["lead_banner"] == "Total Wine & More"
    assert finding.template == (
        "Blood Orange converted 40.0% over 8 demos, against an average of 30.0% for your "
        "products with 3 or more demos. It sold the most at Total Wine & More. Demo it "
        "at more of your retailers."
    )
    assert finding.subject == "Blood Orange at Total Wine & More"
    _assert_finding_numbers_valid(finding)
