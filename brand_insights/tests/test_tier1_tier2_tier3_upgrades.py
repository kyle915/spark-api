"""Pure-Python & GraphQL schema unit tests for Tier 1, Tier 2, and Tier 3 Spark upgrades."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest import mock

from brand_insights.pitch_decks import (
    DEFAULT_SLIDE_KEYS,
    build_pitch_merchandising_lift,
    sanitize_slide_config,
)
from brand_insights.roi_pacing import compute_ntb_economics
from config.schema_client import schema_clients
from digest.envelopes import ExecutiveSummaryMailer
from digest.exec_services import (
    ExecutiveFieldLead,
    ExecutivePhotoThumbnail,
    ExecutiveSummary,
    TopRow,
)
from events.live_board import classify_latest_store_stock_risk
from recaps.cohort_analytics import compute_repeat_visit_curve_from_rows
from recaps.program_dashboard_insights import (
    build_sku_quadrant,
    build_top_ntb_retailers,
)
from recaps.store_profile import (
    aggregate_store_field_signals,
    build_store_shelf_before_after,
)


def test_pitch_slide_config_auto_enables_merchandising_lift_on_legacy_configs():
    assert "merchandising_lift" in DEFAULT_SLIDE_KEYS

    legacy_order = [k for k in DEFAULT_SLIDE_KEYS if k != "merchandising_lift"]
    upgraded = sanitize_slide_config(
        {
            "enabledSlides": ["kpis", "shelf_compliance", "photos"],
            "slideOrder": legacy_order,
        }
    )
    assert "merchandising_lift" in upgraded["enabledSlides"]
    assert "merchandising_lift" in upgraded["slideOrder"]

    # Explicit opt-out when slideOrder already includes merchandising_lift is respected.
    explicit_off = sanitize_slide_config(
        {
            "enabledSlides": ["kpis", "photos"],
            "slideOrder": list(DEFAULT_SLIDE_KEYS),
        }
    )
    assert "merchandising_lift" not in explicit_off["enabledSlides"]


def test_build_pitch_merchandising_lift_shapes_camel_case_payload():
    fake_insights = {
        "shelf_placement_lift": {
            "audited_visits": 18,
            "aisle_avg_units": 14.0,
            "secondary_display_multiplier": 1.65,
            "placements": [
                {
                    "level": "cooler",
                    "label": "Cold Cooler",
                    "visits": 7,
                    "units_sold": 161,
                    "avg_units_per_demo": 23.0,
                    "conversion_pct": 48.5,
                    "lift_vs_aisle_pct": 64.3,
                },
                {
                    "level": "main_aisle",
                    "label": "Main Aisle",
                    "visits": 11,
                    "units_sold": 154,
                    "avg_units_per_demo": 14.0,
                    "conversion_pct": 31.2,
                    "lift_vs_aisle_pct": 0.0,
                },
            ],
            "promo_tag": {
                "promo_visits": 8,
                "promo_avg_units": 22.4,
                "promo_conversion_pct": 46.0,
                "regular_visits": 10,
                "regular_avg_units": 13.8,
                "regular_conversion_pct": 30.5,
                "units_multiplier": 1.62,
                "conversion_delta_pts": 15.5,
            },
        },
        "price_elasticity": {
            "reference_price": 3.49,
            "optimal_tier_label": "Promo (<$3.15)",
            "promo_vs_premium_multiplier": 1.8,
            "tiers": [
                {
                    "tier_key": "promo",
                    "label": "Promo (<$3.15)",
                    "visits": 6,
                    "avg_price": 2.99,
                    "avg_units_per_demo": 24.0,
                    "conversion_pct": 49.0,
                    "volume_multiplier": 1.5,
                }
            ],
        },
        "shelf_before_after": [
            {
                "store_name": "Whole Foods Lamar",
                "chain": "Whole Foods",
                "state": "TX",
                "visit_count": 3,
                "first_date": "2026-10-01",
                "latest_date": "2026-11-15",
                "first_facings": 2,
                "latest_facings": 5,
                "facings_delta": 3,
                "before_photo_url": "https://cdn.example.com/before.jpg",
                "after_photo_url": "https://cdn.example.com/after.jpg",
                "before_photo_date": "2026-10-01",
                "after_photo_date": "2026-11-15",
            }
        ],
    }
    with mock.patch(
        "recaps.program_dashboard_insights.compute_program_dashboard_insights",
        return_value=fake_insights,
    ):
        payload = build_pitch_merchandising_lift(
            42,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 30),
            retailer_filter="Whole Foods",
        )

    assert payload["available"] is True
    assert payload["secondaryDisplayMultiplier"] == 1.65
    assert payload["placements"][0]["label"] == "Cold Cooler"
    assert payload["promoTag"]["conversionDeltaPts"] == 15.5
    assert payload["priceElasticity"]["optimalTierLabel"] == "Promo (<$3.15)"
    assert payload["beforeAfterPairs"][0]["facingsDelta"] == 3


def test_executive_digest_template_and_client_deep_links():
    summary = ExecutiveSummary(
        tenant_id=7,
        tenant_name="Aura Bora",
        period_label="Week of Nov 30 – Dec 06, 2026",
        recap_count=14,
        consumer_reach=820,
        samples_distributed=940,
        units_sold=312,
        conversion_pct=38.0,
        top_stores=[TopRow(label="Sprouts #104", primary_metric=140, secondary_metric="2 samplings")],
        photo_thumbnails=[
            ExecutivePhotoThumbnail(
                url="https://api.igniteproductions.co/api/public/media/o/durable-tok/shelf.jpg",
                store="Sprouts #104",
                event_date="Dec 04",
            )
        ],
        field_leads=[
            ExecutiveFieldLead(
                store="Whole Foods Domain",
                kind="Reorder",
                detail="Grocery buyer asked for 6 cases of Cactus Rose before Friday.",
            ),
            ExecutiveFieldLead(
                store="HEB Mueller",
                kind="Low stock",
                detail="Down to 4 cans on warm shelf at demo wrap.",
            ),
        ],
        recap_count_delta=4,
        consumer_reach_delta=120,
        samples_distributed_delta=140,
        units_sold_delta=62,
        conversion_pct_delta=4.5,
    )
    assert summary.units_delta_chip == "↑ 25% vs prior week"
    assert summary.conversion_delta_chip == "↑ 4.5 pp vs prior week"

    from django.test import override_settings

    with (
        override_settings(ADMIN_FRONTEND_URL="https://admin.igniteproductions.co"),
        mock.patch("digest.envelopes.with_tenant", side_effect=lambda url, **_: f"{url}?t=uuid-7"),
    ):
        client_mailer = ExecutiveSummaryMailer(
            summary=summary,
            to_emails=["founder@aurabora.com"],
            include_ba_names=False,
        )
        staff_mailer = ExecutiveSummaryMailer(
            summary=summary,
            to_emails=["ops@igniteproductions.co"],
            include_ba_names=True,
        )
        client_env = client_mailer.envelope()
        staff_env = staff_mailer.envelope()

    assert client_env.context["reports_url"].startswith(
        "https://client.igniteproductions.co/reports"
    )
    assert staff_env.context["reports_url"].startswith(
        "https://admin.igniteproductions.co/reports"
    )
    assert "312 units sold" in client_env.subject

    html = client_env.render_template()
    assert "312" in html
    assert "38.0%" in html
    assert "↑ 4.5 pp vs prior week" in html
    assert "durable-tok/shelf.jpg" in html
    assert "Grocery buyer asked for 6 cases" in html
    assert "Open Program Report" in html
    assert "cost per sample" not in html.lower()


def test_ntb_economics_and_quadrant_enrichment():
    ntb_c, ntb_pct, cost_ntb = compute_ntb_economics(
        ft_num=150, ft_den=200, spend=Decimal("450.00")
    )
    assert ntb_c == 150
    assert ntb_pct == 75.0
    assert cost_ntb == Decimal("3.00")

    top_ret = build_top_ntb_retailers(
        {
            "Sprouts": {"visits": 5, "ft_num": 180, "ft_den": 200},
            "Whole Foods": {"visits": 8, "ft_num": 160, "ft_den": 250},
        }
    )
    assert top_ret[0]["retailer"] == "Sprouts"
    assert top_ret[0]["ntb_share_pct"] == 90.0
    assert top_ret[1]["ntb_share_pct"] == 64.0

    quad = build_sku_quadrant(
        [
            {
                "product_id": "10",
                "product_name": "Mango Chili",
                "category": "Sparkling",
                "demos_count": 6,
                "samples_count": 240,
                "units_sold": 110,
                "conversion_pct": 45.8,
                "first_time_pct": 82.4,
            }
        ]
    )
    assert quad["items"][0]["first_time_pct"] == 82.4


def test_72h_low_stock_guardrail_classification():
    # 1. Explicit OOS shelf audit triggers oos_shelf alert.
    oos = classify_latest_store_stock_risk(
        shelf_answers=[
            {
                "product_on_shelf": "no",
                "price_tag_visible": "yes",
                "out_of_stock_gap": "yes",
                "facings": 0,
            }
        ],
        shelf_date="2026-12-06",
    )
    assert oos is not None
    assert oos["risk_source"] == "oos_shelf"
    assert "off shelf" in oos["risk_detail"]

    # 2. Clean newer shelf photo clears an older stockout note (prevents stale false positives).
    cleared = classify_latest_store_stock_risk(
        shelf_answers=[
            {
                "product_on_shelf": "yes",
                "price_tag_visible": "yes",
                "out_of_stock_gap": "no",
                "facings": 4,
            }
        ],
        shelf_date="2026-12-07",
        stockout_detail="Sold out completely by 2pm.",
        signal_date="2026-12-01",
    )
    assert cleared is None

    # 3. Same-day or newer stockout signal triggers stockout_signal alert.
    flagged_note = classify_latest_store_stock_risk(
        shelf_answers=None,
        stockout_detail="Only 5 cans left on shelf at demo close.",
        signal_date="2026-12-07",
    )
    assert flagged_note is not None
    assert flagged_note["risk_source"] == "stockout_signal"


def test_store_before_after_and_field_signals_builders():
    ba = build_store_shelf_before_after(
        [
            {
                "cid": 10,
                "event_date": "2026-10-05",
                "photo_url": "https://cdn.example.com/v1.jpg",
                "facings": 2,
            },
            {
                "cid": 22,
                "event_date": "2026-11-22",
                "photo_url": "https://cdn.example.com/v2.jpg",
                "facings": 5,
            },
        ]
    )
    assert ba is not None
    assert ba.before_date == "2026-10-05"
    assert ba.after_date == "2026-11-22"
    assert ba.facings_delta == 3
    assert ba.visit_count == 2

    sigs = aggregate_store_field_signals(
        [
            (
                "2026-11-22",
                {
                    "has_signal": True,
                    "manager_contact": {
                        "flagged": True,
                        "contact": "Grocery Manager Elena",
                        "detail": "Approved cold-box endcap for December.",
                    },
                    "reorder_opportunity": {
                        "flagged": True,
                        "detail": "Ordering 8 more cases via UNFI.",
                    },
                    "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
                    "stockout_risk": {"flagged": False, "detail": ""},
                },
            )
        ]
    )
    assert sigs is not None
    assert sigs.has_signals is True
    assert sigs.manager_contact == "Grocery Manager Elena"
    assert "UNFI" in sigs.reorder_detail


def test_repeat_visit_curve_one_visit_winners_and_sweet_spot():
    res = compute_repeat_visit_curve_from_rows(
        [
            # Repeat door (2 visits, 4 weeks apart) -> should NOT appear in one_visit_winners
            {
                "recap_key": "C1",
                "store_key": "s100",
                "store": "Sprouts Flagship",
                "banner": "Sprouts",
                "state": "CA",
                "day": date(2026, 10, 1),
                "in_window": True,
                "consumers": 50,
                "units": 15,
                "base": 50,
            },
            {
                "recap_key": "C2",
                "store_key": "s100",
                "store": "Sprouts Flagship",
                "banner": "Sprouts",
                "state": "CA",
                "day": date(2026, 10, 29),
                "in_window": True,
                "consumers": 60,
                "units": 27,
                "base": 60,
            },
            {
                "recap_key": "C3",
                "store_key": "s101",
                "store": "Sprouts Downtown",
                "banner": "Sprouts",
                "state": "CA",
                "day": date(2026, 10, 3),
                "in_window": True,
                "consumers": 40,
                "units": 12,
                "base": 40,
            },
            {
                "recap_key": "C4",
                "store_key": "s101",
                "store": "Sprouts Downtown",
                "banner": "Sprouts",
                "state": "CA",
                "day": date(2026, 10, 31),
                "in_window": True,
                "consumers": 50,
                "units": 24,
                "base": 50,
            },
            # High-converting 1-visit winner -> MUST appear in one_visit_winners
            {
                "recap_key": "C5",
                "store_key": "s202",
                "store": "Whole Foods Venice",
                "banner": "Whole Foods",
                "city": "Los Angeles",
                "state": "CA",
                "day": date(2026, 11, 12),
                "in_window": True,
                "consumers": 55,
                "units": 28,
                "base": 55,
            },
        ]
    )
    winners = res["one_visit_winners"]
    assert len(winners) == 1
    assert winners[0]["store_key"] == "s202"
    assert winners[0]["conversion_pct"] == 50.9
    assert "3–5 wks" in res["sweet_spot_callout"]
    assert "1 high-performing 1-visit door" in res["sweet_spot_callout"]


def test_graphql_client_schema_exposes_all_tier1_to_tier3_fields():
    sdl = schema_clients.as_str()
    for token in (
        "buyerInquiries(",
        "inquiryCount: Int!",
        "lastInquiryAt: String",
        "ntbSharePct: Float",
        "costPerNtbTrier:",
        "topNtbRetailers: [NtbRetailerShareRow!]!",
        "upcomingLowStockShifts(",
        "lowStockAlerts: [UpcomingLowStockShift!]!",
        "shelfBeforeAfter: StoreShelfBeforeAfter",
        "fieldSignals: StoreFieldSignals",
        "sweetSpotCallout: String!",
        "oneVisitWinners: [OneVisitWinnerStore!]!",
    ):
        assert token in sdl, f"Expected {token!r} in schema_clients SDL"
