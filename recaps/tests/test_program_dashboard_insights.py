"""Unit tests for Program Dashboard Insights, saved view filter keys,
and logged-in multi-receipt enforcement parity."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from graphql import GraphQLError

from ambassadors.checkin_receipt_ocr import (
    find_multiple_receipt_blobs,
    lookup_receipt_count_verdict,
    record_receipt_count_verdict,
)
from pilot.saved_views import sanitize_saved_view_filters
from recaps.mutations import _assert_ba_recap_no_multiple_receipts
from recaps.program_dashboard_insights import (
    _extract_receipt_brand_unit_prices,
    build_msrp_dispersion,
    build_pos_halo_curve,
    build_price_elasticity,
    build_shelf_before_after,
    build_shelf_placement_lift,
    build_sku_quadrant,
    build_store_action_matrix,
    build_weekly_sales_series,
)


def test_extract_receipt_brand_unit_prices_filters_non_brand_and_outliers():
    items = [
        {"name": "Brand Can", "qty": 2, "unitPrice": 3.49, "amount": 6.98, "isBrand": True},
        {"name": "Ice Bag", "qty": 1, "unitPrice": 2.99, "amount": 2.99, "isBrand": False},
        {"name": "Brand 4pk", "qty": 2, "unitPrice": None, "amount": 19.98, "isBrand": True},
        {"name": "Bad OCR", "qty": 1, "unitPrice": 9999.0, "amount": 9999.0, "isBrand": True},
    ]
    assert _extract_receipt_brand_unit_prices(items) == [3.49, 9.99]


def test_build_msrp_dispersion_computes_range_median_and_variance():
    res = build_msrp_dispersion(
        chain_observations={
            "H-E-B": {
                "shelf_prices": [3.49, 3.79],
                "receipt_prices": [3.49],
                "missing_price_tag_count": 1,
                "audited_shelf_photos": 3,
            },
            "Whole Foods": {
                "shelf_prices": [4.49, 4.99],
                "receipt_prices": [],
                "missing_price_tag_count": 0,
                "audited_shelf_photos": 2,
            },
        },
        target_msrp=3.99,
    )
    assert res["target_msrp"] == 3.99
    assert res["total_observations"] == 5
    assert res["total_missing_price_tags"] == 1
    assert len(res["chains"]) == 2
    heb = res["chains"][0]
    assert heb["chain"] == "H-E-B"
    assert heb["min_price"] == 3.49
    assert heb["median_price"] == 3.49
    assert heb["max_price"] == 3.79
    assert heb["variance_pct"] == round(((3.49 - 3.99) / 3.99) * 100, 1)
    assert heb["missing_price_tag_count"] == 1


def test_build_sku_quadrant_assigns_all_four_quadrants():
    res = build_sku_quadrant(
        [
            {"product_id": "1", "product_name": "Lime", "category": "Energy", "demos_count": 10, "samples_count": 400, "units_sold": 160, "conversion_pct": 40.0},
            {"product_id": "2", "product_name": "Peach", "category": "Energy", "demos_count": 4, "samples_count": 80, "units_sold": 36, "conversion_pct": 45.0},
            {"product_id": "3", "product_name": "Berry", "category": "Energy", "demos_count": 9, "samples_count": 350, "units_sold": 35, "conversion_pct": 10.0},
            {"product_id": "4", "product_name": "Citrus", "category": "Energy", "demos_count": 3, "samples_count": 60, "units_sold": 6, "conversion_pct": 10.0},
        ]
    )
    by_id = {i["product_id"]: i["quadrant"] for i in res["items"]}
    assert by_id == {
        "1": "workhorse_winner",
        "2": "hidden_gem",
        "3": "traffic_driver",
        "4": "slow_mover",
    }


def test_build_store_action_matrix_buckets_shelf_readiness_and_conversion():
    res = build_store_action_matrix(
        [
            {
                "store_key": "s1",
                "store_name": "H-E-B #1",
                "chain": "H-E-B",
                "state": "TX",
                "visits_count": 3,
                "audited_visits": 3,
                "consumers_sampled": 120,
                "units_sold": 60,
                "conversion_pct": 50.0,
                "in_stock_pct": 100.0,
                "avg_facings": 4.0,
                "oos_count": 0,
                "missing_price_tag_count": 0,
            },
            {
                "store_key": "s2",
                "store_name": "H-E-B #2",
                "chain": "H-E-B",
                "state": "TX",
                "visits_count": 2,
                "audited_visits": 2,
                "consumers_sampled": 80,
                "units_sold": 36,
                "conversion_pct": 45.0,
                "in_stock_pct": 50.0,
                "avg_facings": 1.0,
                "oos_count": 1,
                "missing_price_tag_count": 0,
            },
            {
                "store_key": "s3",
                "store_name": "Tom Thumb #3",
                "chain": "Tom Thumb",
                "state": "TX",
                "visits_count": 2,
                "audited_visits": 2,
                "consumers_sampled": 90,
                "units_sold": 10,
                "conversion_pct": 11.1,
                "in_stock_pct": 100.0,
                "avg_facings": 3.0,
                "oos_count": 0,
                "missing_price_tag_count": 1,
            },
            {
                "store_key": "s4",
                "store_name": "Kroger #4",
                "chain": "Kroger",
                "state": "TX",
                "visits_count": 2,
                "audited_visits": 2,
                "consumers_sampled": 70,
                "units_sold": 5,
                "conversion_pct": 7.1,
                "in_stock_pct": 50.0,
                "avg_facings": 1.0,
                "oos_count": 1,
                "missing_price_tag_count": 0,
            },
        ]
    )
    assert res["scale_count"] == 1
    assert res["restock_count"] == 1
    assert res["fix_placement_count"] == 1
    assert res["deprioritize_count"] == 1
    by_key = {r["store_key"]: r["bucket"] for r in res["rows"]}
    assert by_key == {
        "s1": "scale_rebook",
        "s2": "restock_first",
        "s3": "fix_placement_price",
        "s4": "deprioritize",
    }


def _matrix_store(key, base, conv, visits=2):
    return {
        "store_key": key, "store_name": key, "chain": "", "state": "TX",
        "visits_count": visits, "audited_visits": 0, "consumers_sampled": base,
        "units_sold": 1, "conv_base": base, "conversion_pct": conv,
    }


def test_store_with_few_samples_is_never_told_to_rebook_or_stop():
    res = build_store_action_matrix([
        _matrix_store("lucky", 4, 100.0, visits=1),
        _matrix_store("blank", 0, None),
        _matrix_store("strong", 100, 30.0, visits=1),
        _matrix_store("weak", 100, 10.0),
    ])
    by_key = {r["store_key"]: r for r in res["rows"]}
    assert by_key["lucky"]["bucket"] == by_key["blank"]["bucket"] == "needs_data"
    assert res["needs_data_count"] == 2
    # The lucky store's 100% does not drag the median up.
    assert res["median_conversion_pct"] == 20.0
    assert by_key["strong"]["bucket"] == "scale_rebook"
    assert "second" in by_key["strong"]["reason"]
    assert by_key["weak"]["bucket"] == "fix_placement_price"


@pytest.mark.parametrize("conv,start", [
    (30.0, "Strong conversion (30%), but "), (10.0, "Below-median conversion and "),
])
def test_a_shelf_gap_is_called_repeated_only_when_it_was(conv, start):
    def reason(oos):
        store = {
            **_matrix_store("a", 100, conv, visits=4), "audited_visits": 4,
            "in_stock_pct": 50.0, "oos_count": oos,
        }
        rows = build_store_action_matrix(
            [store, _matrix_store("b", 100, 20.0), _matrix_store("c", 100, 20.0)]
        )["rows"]
        return next(r["reason"] for r in rows if r["store_key"] == "a")

    # No gap was seen: the photos only did not show it clearly.
    assert reason(0).startswith(start + "no shelf photo that clearly shows it in stock")
    assert "gap" not in reason(0) and "restock" not in reason(0)
    assert reason(1).startswith(start + "a shelf gap at 1 visit")
    assert "repeated" not in reason(1)
    assert reason(2).startswith(start + "repeated shelf gaps")


def test_build_shelf_before_after_computes_facings_delta_and_photos():
    out = build_shelf_before_after(
        [
            {
                "store_key": "s1",
                "store_name": "H-E-B #1",
                "chain": "H-E-B",
                "state": "TX",
                "snapshots": [
                    {
                        "recap_id": "10",
                        "visit_date": "2026-10-01",
                        "facings": 2,
                        "in_stock": True,
                        "price": 3.49,
                        "photo_url": "https://cdn.example/before.jpg",
                    },
                    {
                        "recap_id": "20",
                        "visit_date": "2026-11-15",
                        "facings": 5,
                        "in_stock": True,
                        "price": 3.49,
                        "photo_url": "https://cdn.example/after.jpg",
                    },
                ],
            },
            {
                "store_key": "single",
                "store_name": "One Visit",
                "chain": "Kroger",
                "state": "TX",
                "snapshots": [
                    {
                        "recap_id": "30",
                        "visit_date": "2026-11-01",
                        "facings": 2,
                        "in_stock": True,
                        "price": 3.99,
                        "photo_url": "https://cdn.example/only.jpg",
                    }
                ],
            },
        ]
    )
    assert len(out) == 1
    row = out[0]
    assert row["store_key"] == "s1"
    assert row["first_facings"] == 2
    assert row["latest_facings"] == 5
    assert row["facings_delta"] == 3
    assert row["before_photo_url"] == "https://cdn.example/before.jpg"
    assert row["after_photo_url"] == "https://cdn.example/after.jpg"


def test_sanitize_saved_view_filters_preserves_program_report_controls():
    cleaned = sanitize_saved_view_filters(
        {
            "range": "90",
            "comparePrior": "1",
            "photos": "all",
            "lens": "stores",
            "chains": "H-E-B",
            "unknownJunk": "drop-me",
        }
    )
    assert cleaned["range"] == "90"
    assert cleaned["comparePrior"] == "1"
    assert cleaned["photos"] == "all"
    assert cleaned["lens"] == "stores"
    assert cleaned["chains"] == "H-E-B"
    assert "unknownJunk" not in cleaned


def test_logged_in_user_verdict_cache_and_recap_submit_guard():
    blob = "recap_files/tenant_1/two-receipts-test.jpg"
    record_receipt_count_verdict(
        event_id=None,
        user_id=77,
        blob_name=blob,
        receipt_count=2,
    )
    verdict = lookup_receipt_count_verdict(
        event_id=None,
        user_id=77,
        blob_name=blob,
    )
    assert verdict == 2

    fake_event = SimpleNamespace(id=999, tenant_id=1)
    hits = find_multiple_receipt_blobs(
        event=fake_event,
        user_id=77,
        file_entries=[{"blob_name": blob, "is_receipt": True}],
    )
    assert hits == [blob]

    fake_file = SimpleNamespace(
        file_recap_category_id="2",
        file=blob,
    )
    with pytest.raises(GraphQLError, match="separate photo for each receipt"):
        _assert_ba_recap_no_multiple_receipts(
            fake_event,
            [fake_file],
            user_id=77,
        )


def test_build_weekly_sales_series_sorts_mondays_and_computes_conversion():
    series = build_weekly_sales_series(
        {
            "2026-11-09": {
                "demos_count": 4,
                "consumers_sampled": 200,
                "units_sold": 80,
                "conv_units": 80,
                "conv_base": 200,
            },
            "2026-11-02": {
                "demos_count": 2,
                "consumers_sampled": 100,
                "units_sold": 30,
                "conv_units": 30,
                "conv_base": 100,
            },
        }
    )
    assert [w["week_start"] for w in series] == ["2026-11-02", "2026-11-09"]
    assert series[0]["avg_units_per_demo"] == 15.0
    assert series[0]["conversion_pct"] == 30.0
    assert series[1]["avg_units_per_demo"] == 20.0
    assert series[1]["conversion_pct"] == 40.0


def test_build_shelf_placement_lift_quantifies_display_promo_and_competitors():
    res = build_shelf_placement_lift(
        [
            {
                "shelf_level": "cooler",
                "promo_tag_visible": "yes",
                "adjacent_competitors": ["Celsius", "Alani Nu"],
                "units_sold": 42,
                "conv_units": 42,
                "conv_base": 84,
            },
            {
                "shelf_level": "endcap",
                "promo_tag_visible": "yes",
                "adjacent_competitors": ["celsius"],
                "units_sold": 38,
                "conv_units": 38,
                "conv_base": 95,
            },
            {
                "shelf_level": "mid",
                "promo_tag_visible": "no",
                "adjacent_competitors": ["Red Bull"],
                "units_sold": 20,
                "conv_units": 20,
                "conv_base": 80,
            },
            {
                "shelf_level": "bottom",
                "promo_tag_visible": "no",
                "adjacent_competitors": [],
                "units_sold": 16,
                "conv_units": 16,
                "conv_base": 80,
            },
        ]
    )
    assert res["audited_visits"] == 4
    # Aisle avg = (20 + 16) / 2 = 18.0; Secondary avg = (42 + 38) / 2 = 40.0 -> 2.22x
    assert res["aisle_avg_units"] == 18.0
    assert res["secondary_display_multiplier"] == 2.22
    by_lvl = {p["level"]: p for p in res["placements"]}
    assert by_lvl["cooler"]["lift_vs_aisle_pct"] == 133.3
    assert by_lvl["bottom"]["lift_vs_aisle_pct"] == -11.1

    promo = res["promo_tag"]
    assert promo["promo_visits"] == 2
    assert promo["regular_visits"] == 2
    assert promo["promo_avg_units"] == 40.0
    assert promo["regular_avg_units"] == 18.0
    assert promo["units_multiplier"] == 2.22
    assert promo["conversion_delta_pts"] is not None and promo["conversion_delta_pts"] > 20

    comps = res["adjacent_competitors"]
    assert comps[0]["brand"].lower() == "celsius"
    assert comps[0]["sightings"] == 2
    assert comps[0]["share_pct"] == 50.0


def test_build_price_elasticity_computes_tiers_and_volume_multiplier():
    res = build_price_elasticity(
        visit_prices=[
            {"price": 2.99, "units_sold": 45, "conv_units": 45, "conv_base": 90},
            {"price": 3.29, "units_sold": 39, "conv_units": 39, "conv_base": 85},
            {"price": 3.99, "units_sold": 26, "conv_units": 26, "conv_base": 80},
            {"price": 4.79, "units_sold": 14, "conv_units": 14, "conv_base": 70},
        ],
        target_msrp=3.99,
    )
    assert res["reference_price"] == 3.99
    assert res["reference_source"] == "target_msrp"
    assert res["total_priced_visits"] == 4
    assert len(res["tiers"]) == 3
    promo_tier, msrp_tier, above_tier = res["tiers"]
    assert promo_tier["tier_key"] == "promo"
    assert promo_tier["avg_units_per_demo"] == 42.0
    assert above_tier["avg_units_per_demo"] == 14.0
    assert promo_tier["volume_multiplier"] == 3.0
    assert msrp_tier["volume_multiplier"] == round(26.0 / 14.0, 2)
    assert res["promo_vs_premium_multiplier"] == 3.0
    assert "Promo" in (res["optimal_tier_label"] or "")


def test_build_pos_halo_curve_aligns_pre_during_post_demo_weeks():
    demo_monday = date(2026, 10, 19)
    res = build_pos_halo_curve(
        store_demo_weeks={"heb-1": {demo_monday}},
        pos_rows=[
            # Week -2 & -1 (using Sunday start date to verify Monday normalization)
            {"store_key": "heb-1", "week_start": date(2026, 10, 5), "register_units": 18, "baseline_units": 20.0},
            {"store_key": "heb-1", "week_start": date(2026, 10, 12), "register_units": 22, "baseline_units": 20.0},
            # Demo week (2 SKUs summed -> 54 register units vs 20 baseline)
            {"store_key": "heb-1", "week_start": date(2026, 10, 19), "register_units": 34, "baseline_units": 12.0},
            {"store_key": "heb-1", "week_start": date(2026, 10, 19), "register_units": 20, "baseline_units": 8.0},
            # Post-demo weeks +1, +2
            {"store_key": "heb-1", "week_start": date(2026, 10, 26), "register_units": 30, "baseline_units": 20.0},
            {"store_key": "heb-1", "week_start": date(2026, 11, 2), "register_units": 26, "baseline_units": 20.0},
        ],
    )
    assert res["matched_stores"] == 1
    assert res["pre_demo_avg_units"] == 20.0
    assert res["demo_week_avg_units"] == 54.0
    assert res["post_demo_avg_units"] == 28.0
    assert res["during_demo_lift_pct"] == 170.0
    assert res["post_demo_halo_pct"] == 40.0
    by_off = {p["offset_weeks"]: p for p in res["points"]}
    assert by_off[0]["avg_register_units"] == 54.0
    assert by_off[1]["lift_pct"] == 50.0


def test_new_orm_queries_compile_sql():
    from ambassadors.models import PushNotification
    from brand_insights.models import BuyerPitchDeck
    from pilot.models import RetailerSalesRow
    from recaps.models import CustomRecapFile
    from recaps.shelf_check import _image_q
    from tenants.models import TenantedUser

    pos_qs = RetailerSalesRow.objects.filter(
        tenant_id=1,
        sales_import__is_active_version=True,
        match_status=RetailerSalesRow.MATCH_MATCHED,
        store_key__in=["s1"],
        week_start__isnull=False,
        register_units__isnull=False,
    ).values_list("store_key", "week_start", "register_units", "baseline_units")
    sql_pos, _ = pos_qs.query.get_compiler("default").as_sql()
    assert "retailer_sales" in sql_pos.lower() or "pilot_retailersalesrow" in sql_pos.lower()

    file_qs = (
        CustomRecapFile.objects.filter(custom_recap_id__in=[1, 2])
        .exclude(library_tag__status="excluded")
        .filter(_image_q())
        .select_related("file_recap_category")
    )
    sql_files, _ = file_qs.query.get_compiler("default").as_sql()
    assert "customrecapfile" in sql_files.lower()

    member_qs = TenantedUser.objects.filter(
        tenant_id=1,
        is_active=True,
        user__is_active=True,
    ).values_list("user_id", flat=True)
    sql_members, _ = member_qs.query.get_compiler("default").as_sql()
    assert "tenanteduser" in sql_members.lower()

    deck_qs = BuyerPitchDeck.objects.filter(pk=1).values_list("view_count", flat=True)
    sql_deck, _ = deck_qs.query.get_compiler("default").as_sql()
    assert "buyerpitchdeck" in sql_deck.lower()

    notif_qs = PushNotification.objects.filter(user_id=1, kind="buyer_deck_opened")
    sql_notif, _ = notif_qs.query.get_compiler("default").as_sql()
    assert "pushnotification" in sql_notif.lower()

    from pilot.models import WorkspaceMembership

    ws_qs = WorkspaceMembership.objects.filter(
        tenant_id=1,
        status=WorkspaceMembership.STATUS_ACTIVE,
        provider__isnull=True,
        workspace_role__in=list(WorkspaceMembership.BRAND_ROLES),
        user__is_active=True,
    ).values_list("user_id", flat=True)
    sql_ws, _ = ws_qs.query.get_compiler("default").as_sql()
    assert "workspacemembership" in sql_ws.lower()


def test_notify_pitch_deck_opened_throttles_duplicate_alerts(monkeypatch):
    from django.core.cache import cache

    from ambassadors.models import PushNotification
    from brand_insights import pitch_decks
    from pilot.models import WorkspaceMembership
    from tenants.models import TenantedUser, User

    cache.clear()
    created_rows: list[PushNotification] = []

    class _ExistsQS:
        def filter(self, *_a, **_kw):
            return self

        def exclude(self, *_a, **_kw):
            return self

        def exists(self) -> bool:
            return True

    class _FakeQS:
        def __init__(self, values: list[int]):
            self._values = values

        def filter(self, *_a, **_kw):
            return _FakeQS([])

        def values_list(self, *_a, **_k):
            return list(self._values)

    monkeypatch.setattr(
        "events.distributor_scope.hears_about_brand", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(User.objects, "filter", lambda **_kw: _ExistsQS())
    monkeypatch.setattr(
        TenantedUser.objects,
        "filter",
        lambda *_a, **_kw: _FakeQS([201]),
    )
    monkeypatch.setattr(
        WorkspaceMembership.objects,
        "filter",
        lambda *_a, **kw: _FakeQS([201, 202] if kw.get("status") == WorkspaceMembership.STATUS_ACTIVE else []),
    )
    monkeypatch.setattr(
        PushNotification.objects,
        "bulk_create",
        lambda rows: created_rows.extend(rows) or rows,
    )

    fake_deck = SimpleNamespace(
        pk=8841,
        uuid="deck-uuid-8841",
        created_by_id=101,
        tenant_id=55,
        title="H-E-B Category Review Proof Pack",
        buyer_name="Sarah Jenkins",
        retailer_filter="H-E-B",
    )

    first_count = pitch_decks._notify_pitch_deck_opened(fake_deck, new_view_count=1)
    assert first_count == 3
    assert [r.user_id for r in created_rows] == [101, 201, 202]
    assert "Sarah Jenkins" in created_rows[0].body
    assert created_rows[0].data == {
        "screen": "reports",
        "deckUuid": "deck-uuid-8841",
        "retailer": "H-E-B",
        "tenantId": "55",
    }

    # Immediate repeat within 4h is throttled via cache.add
    second_count = pitch_decks._notify_pitch_deck_opened(fake_deck, new_view_count=2)
    assert second_count == 0
    assert len(created_rows) == 3
