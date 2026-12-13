"""Wave 24 backend unit tests: Field Events vs. In-Store & On-Premise Channel Split."""

from __future__ import annotations

from recaps.recap_types import (
    CHANNEL_ALL,
    CHANNEL_FIELD,
    CHANNEL_ONPREM,
    CHANNEL_RETAIL,
    CHANNEL_STORE,
    CONVERSION_RECAP_TYPES,
    FIELD_RECAP_TYPES,
    RECAP_TYPE_EVENT,
    RECAP_TYPE_GUERILLA,
    RECAP_TYPE_ONPREM,
    RECAP_TYPE_RETAIL,
    RECAP_TYPE_SEEDING,
    classify_recap_type_from_names,
    map_pin_channel_for_type_name,
    normalize_channel_filter,
)
from recaps.tenant_overview import _conversion_type_q
from recaps.weekly_summary import fallback_weekly_summary


def test_normalize_channel_filter_handles_all_lenses():
    assert normalize_channel_filter(None) == (CHANNEL_ALL, None)
    assert normalize_channel_filter("all") == (CHANNEL_ALL, None)
    assert normalize_channel_filter("store") == (CHANNEL_STORE, CONVERSION_RECAP_TYPES)
    assert normalize_channel_filter("retail") == (
        CHANNEL_RETAIL,
        frozenset({RECAP_TYPE_RETAIL}),
    )
    assert normalize_channel_filter("in_store") == (
        CHANNEL_RETAIL,
        frozenset({RECAP_TYPE_RETAIL}),
    )
    assert normalize_channel_filter("onprem") == (
        CHANNEL_ONPREM,
        frozenset({RECAP_TYPE_ONPREM}),
    )
    assert normalize_channel_filter("field") == (CHANNEL_FIELD, FIELD_RECAP_TYPES)
    assert normalize_channel_filter("events") == (CHANNEL_FIELD, FIELD_RECAP_TYPES)
    assert normalize_channel_filter("unknown-value") == (CHANNEL_ALL, None)


def test_classify_recap_type_and_map_pin_channel():
    assert classify_recap_type_from_names("On-Premise Bar Night", "Retail") == RECAP_TYPE_ONPREM
    assert classify_recap_type_from_names(None, "Festival Pop-Up Activation") == RECAP_TYPE_EVENT
    assert classify_recap_type_from_names("Guerilla Street Sampling") == RECAP_TYPE_GUERILLA
    assert classify_recap_type_from_names("Product Seeding Drop") == RECAP_TYPE_SEEDING
    assert classify_recap_type_from_names(None, "") == RECAP_TYPE_RETAIL

    assert map_pin_channel_for_type_name("Retail Demo", "Whole Foods") == "retail"
    assert map_pin_channel_for_type_name("On-Premise Tasting", "Bar") == "onprem"
    assert map_pin_channel_for_type_name("Event Activation", "ACL Fest") == "event"
    assert map_pin_channel_for_type_name("Guerilla Sampling", "Wynwood") == "event"


def test_conversion_type_q_separates_retail_and_onprem():
    q_retail = str(_conversion_type_q("_conv_type", "retail"))
    q_onprem = str(_conversion_type_q("_conv_type", "onprem"))
    q_store = str(_conversion_type_q("_conv_type", "store"))

    assert "retail" in q_retail.lower()
    assert "on" in q_onprem.lower()
    assert "retail" in q_store.lower() and "on" in q_store.lower()


def test_fallback_weekly_summary_reports_channel_split_when_multi_channel():
    facts = {
        "brand": "Liquid Death",
        "week": "Dec 7 to Dec 13, 2026",
        "events_run": 11,
        "consumers_sampled": 1820,
        "units_sold": 195,
        "conversion": {
            "conversion_percent": 27.9,
            "units_sold": 195,
            "sampled_at_those_events": 700,
        },
        "channel_split": {
            "in_store_and_on_premise": {
                "events": 8,
                "consumers_sampled": 700,
                "units_sold": 195,
                "conversion_percent": 27.9,
            },
            "field_events": {
                "events": 3,
                "consumers_sampled": 1120,
                "people_engaged": 1400,
                "samples_per_hour": 62.2,
            },
        },
    }
    text = fallback_weekly_summary(facts)
    assert "in-store and on-premise samplings accounted for 700 sampled across 8 demos" in text
    assert "field events reached 1120 sampled across 3 events (62.2 samples/hr)" in text
