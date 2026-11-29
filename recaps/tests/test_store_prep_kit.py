"""Store Prep Kit composition helpers."""

from __future__ import annotations

from recaps.store_prep_kit import prep_kit_is_empty, _stock_risk


def test_prep_kit_is_empty_when_blank():
    assert prep_kit_is_empty({}) is True
    assert prep_kit_is_empty(None) is True
    assert prep_kit_is_empty({"logisticsNotes": "", "skus": [], "resources": []}) is True
    assert (
        prep_kit_is_empty(
            {
                "logisticsNotes": "",
                "skus": [],
                "resources": [],
                "talkingPoints": "",
                "targetMsrp": None,
                "shopperFaqs": [],
            }
        )
        is True
    )


def test_prep_kit_not_empty_with_logistics_or_risk():
    assert prep_kit_is_empty({"logisticsNotes": "Cooler aisle 4"}) is False
    assert prep_kit_is_empty({"skus": ["Mango"]}) is False
    assert prep_kit_is_empty({"talkingPoints": "100mg caffeine, zero sugar."}) is False
    assert prep_kit_is_empty({"targetMsrp": "4.99"}) is False
    assert (
        prep_kit_is_empty(
            {"shopperFaqs": [{"question": "Is it vegan?", "answer": "Yes."}]}
        )
        is False
    )
    assert (
        prep_kit_is_empty(
            {"stockRisk": {"level": "high", "reason": "Last visit OOS"}}
        )
        is False
    )
    assert (
        prep_kit_is_empty(
            {"stockRisk": {"level": "none", "reason": "On shelf last time"}}
        )
        is True
    )


def test_stock_risk_levels():
    assert _stock_risk(None, None) is None
    high = _stock_risk(
        None,
        {
            "eventDate": "2026-11-01",
            "productOnShelf": "no",
            "priceTagVisible": "unclear",
        },
    )
    assert high["level"] == "high"
    watch_no_tag = _stock_risk(
        None,
        {
            "eventDate": "2026-11-01",
            "productOnShelf": "yes",
            "priceTagVisible": "no",
        },
    )
    assert watch_no_tag["level"] == "watch"
    watch_unclear_tag = _stock_risk(
        None,
        {
            "eventDate": "2026-11-01",
            "productOnShelf": "yes",
            "priceTagVisible": "unclear",
        },
    )
    assert watch_unclear_tag["level"] == "watch"
    ok = _stock_risk(
        None,
        {
            "eventDate": "2026-11-01",
            "productOnShelf": "yes",
            "priceTagVisible": "yes",
        },
    )
    assert ok["level"] == "none"


def test_kit_type_maps_brand_kit_fields():
    from recaps.shelf_schema import _kit_type

    kit = _kit_type(
        {
            "logisticsNotes": "Ask for Bev manager",
            "skus": ["Lime"],
            "resources": [],
            "talkingPoints": "Crisp lime flavor, 0g sugar.",
            "targetMsrp": "3.99",
            "shopperFaqs": [
                {"question": "Caffeine?", "answer": "Zero caffeine."}
            ],
        }
    )
    assert kit.talking_points == "Crisp lime flavor, 0g sugar."
    assert kit.target_msrp == "3.99"
    assert len(kit.shopper_faqs) == 1
    assert kit.shopper_faqs[0].question == "Caffeine?"
    assert kit.shopper_faqs[0].answer == "Zero caffeine."
