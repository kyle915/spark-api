"""Unit tests for Program Dashboard Insights, saved view filter keys,
and logged-in multi-receipt enforcement parity."""

from __future__ import annotations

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
    build_shelf_before_after,
    build_sku_quadrant,
    build_store_action_matrix,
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
