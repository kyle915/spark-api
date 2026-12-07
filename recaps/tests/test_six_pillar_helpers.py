"""Pure-Python unit tests for dynamic per-SKU sales guards, walkup draft productSales, and buyer inquiry parsing."""

from __future__ import annotations

import json
from types import SimpleNamespace

from django.test import RequestFactory

from ambassadors.walkup_draft import clean_walkup_draft
from brand_insights.pitch_views import _parse_inquiry_payload
from recaps import metric_mapping
from recaps.types import _sold_unit_lines


def test_sold_unit_lines_avoids_double_counting_confirmed_aggregate_with_per_sku_lines():
    pairs = [
        (
            metric_mapping.MappedName(
                "How many single cans did consumers purchase?",
                metric_mapping.UNITS_SOLD_SINGLE,
            ),
            "12",
        ),
        (
            metric_mapping.MappedName(
                "Total cans sold",
                metric_mapping.UNITS_SOLD_SINGLE,
            ),
            "12",
        ),
        ("Units sold: Severed Lime", "7"),
        ("Units sold: Killer Cola", "5"),
    ]
    lines = _sold_unit_lines(pairs)
    assert lines == [("Units sold: Severed Lime", 7), ("Units sold: Killer Cola", 5)]
    assert sum(u for _, u in lines) == 12


def test_sold_unit_lines_keeps_confirmed_named_sku_alongside_units_sold_lines():
    pairs = [
        (
            metric_mapping.MappedName(
                "Mango Chill Retail Movement",
                metric_mapping.UNITS_SOLD_SINGLE,
            ),
            "4",
        ),
        ("Units sold: Severed Lime", "7"),
    ]
    lines = _sold_unit_lines(pairs)
    assert sum(u for _, u in lines) == 11


def test_walkup_draft_preserves_product_sales_map():
    event = SimpleNamespace(uuid="ev-123")
    cleaned = clean_walkup_draft(
        {
            "savedAt": 1700000000,
            "values": {"1": "hello"},
            "samples": {"10": "20"},
            "productSales": {"10": "6", "11": "4"},
            "engagements": "25",
            "usedCorpoCard": True,
        },
        event=event,
    )
    assert cleaned["productSales"] == {"10": "6", "11": "4"}
    assert cleaned["samples"] == {"10": "20"}


def test_parse_inquiry_payload_validates_and_normalizes():
    rf = RequestFactory()
    ok_req = rf.post(
        "/api/public/pitch/tok/inquiry",
        data=json.dumps(
            {
                "name": "  Jordan Buyer  ",
                "email": "jordan@wholefoods.com",
                "company": "Whole Foods Market",
                "intent": "expansion_doors",
                "storesCount": "45 doors",
                "note": "Interested in Q1 launch.",
            }
        ),
        content_type="application/json",
    )
    parsed, err = _parse_inquiry_payload(ok_req)
    assert err is None
    assert parsed == {
        "name": "Jordan Buyer",
        "email": "jordan@wholefoods.com",
        "company": "Whole Foods Market",
        "intent": "expansion_doors",
        "stores_count": "45 doors",
        "note": "Interested in Q1 launch.",
    }

    bad_req = rf.post(
        "/api/public/pitch/tok/inquiry",
        data=json.dumps({"name": "Jordan", "email": "not-an-email"}),
        content_type="application/json",
    )
    parsed_bad, err_bad = _parse_inquiry_payload(bad_req)
    assert parsed_bad is None
    assert err_bad is not None
    assert err_bad.status_code == 400
