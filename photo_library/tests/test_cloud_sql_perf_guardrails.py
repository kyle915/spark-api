"""Unit tests locking the Cloud SQL query-insights optimizations (no LOWER scan, scalar store roster)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from photo_library.tagging import pending_files
from pilot.actions import _compute_known_stores_map, build_known_stores_map


def test_pending_files_sql_omits_lower_on_content_sha256():
    sql = str(pending_files(tenant_id=7).query)
    assert "LOWER(" not in sql.upper()
    assert "content_sha256" in sql


def test_compute_known_stores_map_uses_scalar_values_list_and_merges_sources():
    visit_rows = [
        (
            "whole-foods-101",
            "Whole Foods #101",
            "whole-foods",
            "Whole Foods",
            55,
            "101 Main St",
            "Austin",
            "Austin",
            "TX",
        )
    ]
    retailer_rows = [
        (55, "Whole Foods #101", "101 Main St", "Austin", "TX"),
        (88, "Total Wine #4", "400 Oak Ave", "Dallas", "TX"),
    ]

    mock_cv_qs = MagicMock()
    mock_cv_qs.exclude.return_value = mock_cv_qs
    mock_cv_qs.order_by.return_value = mock_cv_qs
    mock_cv_qs.values_list.return_value = mock_cv_qs
    mock_cv_qs.iterator.return_value = iter(visit_rows)

    mock_ret_qs = MagicMock()
    mock_ret_qs.values_list.return_value = mock_ret_qs
    mock_ret_qs.iterator.return_value = iter(retailer_rows)

    mock_sales_qs = MagicMock()
    mock_sales_qs.exclude.return_value.values_list.return_value.distinct.return_value = []

    with (
        patch("pilot.actions.CanonicalVisit.objects.filter", return_value=mock_cv_qs),
        patch("pilot.actions.Retailer.objects.filter", return_value=mock_ret_qs),
        patch("pilot.actions.RetailerSalesRow.objects.filter", return_value=mock_sales_qs),
        patch("pilot.actions.accepted_alias_map", return_value={}),
    ):
        out = _compute_known_stores_map(7)

    assert "whole-foods-101" in out
    assert out["whole-foods-101"]["retailer_id"] == 55
    assert any(v["retailer_id"] == 88 for v in out.values())
    mock_ret_qs.values_list.assert_called_once_with(
        "id", "name", "address", "location__name", "location__state__code"
    )


def test_build_known_stores_map_uses_pilot_pos_report_cache():
    tenant = SimpleNamespace(id=7)
    sentinel = {"k": {"store_key": "k"}}
    with patch("recaps.report_cache.cached_tenant_report", return_value=sentinel) as mock_cache:
        out = build_known_stores_map(tenant)  # type: ignore[arg-type]

    assert out is sentinel
    assert mock_cache.call_args.args[0] == "known_stores_map_v2"
    assert mock_cache.call_args.args[1] == 7
    assert mock_cache.call_args.kwargs["domain"] == "pilot_pos"
    assert mock_cache.call_args.kwargs["ttl"] == 300
