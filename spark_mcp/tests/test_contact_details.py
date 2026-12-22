"""Contact details typed into a comment or a store note are left out of what a
brand reads, in every usual written form. Codes, prices, dates, counts and
sizes stay as typed."""

from __future__ import annotations

import json

import pytest
from django.core.cache import cache
from django.test import Client

from recaps import models as recap_models
from spark_mcp.privacy import remove_contact_details

from .test_mcp import call, connect

REMOVED = [
    ("Call 312-555-0142 today", "0142"),
    ("Call (312) 555-0142 today", "0142"),
    ("Call +1 312 555 0142 today", "0142"),
    ("Call 3125550142 today", "0142"),
    ("They want 3 cases plus 3125550142 for the buyer", "0142"),
    ("Ask about the item 3125550142 today", "0142"),
    ("THEY WANT 3 CASES PLUS 3125550142 TODAY", "0142"),
    ("Call 312 - 555 - 0142 today", "0142"),
    ("Call 312\u2013555\u20130142 today", "0142"),
    ("Call 312\u2014555\u20140142 today", "0142"),
    ("Call 312 \u2013 555 \u2013 0142 today", "0142"),
    ("Call 312 -- 555 -- 0142 today", "0142"),
    ("Call ( 312 ) 555 0142 today", "0142"),
    ("Call 312/555/0142 today", "0142"),
    ("Call 312.555.0142 today", "0142"),
    ("Call 3125550142x12 today", "0142"),
    ("Call 312-555-0142 ext. 12 today", "0142"),
    ("Call +44 7700 900123 today", "900123"),
    ("Write to quinn@mail.com today", "quinn"),
    ("Write to quinn @ mail.com today", "quinn"),
    ("Write to quinn (at) mail.com today", "quinn"),
    ("Write to quinn [at] mail [dot] com today", "quinn"),
    ("SSN 123-45-6789 on file", "6789"),
    ("SSN 123 45 6789 on file", "6789"),
    ("SSN 123\u201345\u20136789 on file", "6789"),
    ("SSN: 123456789 on file", "6789"),
    ("Has SSN123-45-6789 on file", "6789"),
    ("SSN #123-45-6789 on file", "6789"),
]

KEPT = [
    "UPC 012345678905 was missing",
    "UPC 0 12345 67890 5 was missing",
    "UPC 0123456789 was missing",
    "SKU #4155550134 was missing",
    "GTIN 00012345678905 was missing",
    "Item 0123456789 was missing",
    "Item number 4155550134 was missing",
    "Two packs plus 0123456789 on the shelf tag",
    "PLUs 4011 and 4131, PLU 4155550134",
    "Sold at $19.99, was $1,234.56",
    "Priced $250/300/1000 by size",
    "Demo on 12/22/2026 and 2026-12-23",
    "Demo on 12-22-2026",
    "From 12/20/2026 - 12/22/2026",
    "Up +45 12/20/2026 to 12/22/2026",
    "Up +45 2026-12-20 to 2026-12-22",
    "Open 10:30 - 14:00 and 9:00-5:00",
    "About 45% to 50% of 1200 shoppers",
    "Store #1234 and store 0415",
    "Sampled 120, sold 45, reached 1300",
    "Counts were 250 / 300 / 1000",
    "Cans of 355 / 473 / 1000 ml",
    "24 cans of 12 oz, 4-pack, 355 ml",
    "ZIP 92101-1234",
    "Met us @ store.We had fun",
    "Demo @ 3pm",
]


@pytest.mark.parametrize(("text", "gone"), REMOVED)
def test_contact_details_are_removed_in_every_written_form(text, gone):
    cleaned = remove_contact_details(text)
    assert gone not in cleaned
    assert "removed]" in cleaned
    # The words round it stay.
    assert cleaned.split()[0] == text.split()[0]
    assert cleaned.split()[-1] == text.split()[-1]


@pytest.mark.parametrize("text", KEPT)
def test_codes_prices_dates_counts_and_sizes_stay(text):
    assert remove_contact_details(text) == text


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("_mcp_settings")
class TestInTheConnector:
    def _recap_with(self, world, answers):
        recap = recap_models.CustomRecap.objects.filter(
            tenant=world.tenant, approved=True
        ).first()
        kind = recap_models.CustomRecapFieldType.objects.create(
            name="Text", created_by=world.sys
        )
        for name, value in answers.items():
            field = recap_models.CustomField.objects.create(
                name=name,
                custom_recap_template=world.template,
                custom_field_type=kind,
                recap_section=world.sampled.recap_section,
                created_by=world.sys,
            )
            recap_models.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=field, value=value, created_by=world.sys
            )
        cache.clear()
        return recap

    def _read(self, world, tool, **args):
        c = Client()
        token = connect(c, "maya@alphabrew.test", "pw-alpha-123", world.tenant)
        result = call(c, token["access_token"], tool, args)
        assert not result.get("isError"), result
        return json.dumps(result["structuredContent"], ensure_ascii=False)

    @pytest.mark.parametrize(
        ("typed", "gone"),
        [
            ("plus 3125550142", "3125550142"),
            ("item 3125550142", "3125550142"),
            ("at 312 - 555 - 0142", "0142"),
            ("at 312\u2013555\u20130142", "0142"),
            ("at 312/555/0142", "0142"),
            ("at quinn @ mail.com", "quinn"),
            ("at quinn (at) mail.com", "quinn"),
            ("with 123-45-6712", "6712"),
        ],
    )
    def test_comments_and_store_signals_use_one_cleaner(self, world, typed, gone):
        self._recap_with(
            world,
            {
                "Consumer feedback": f"Shoppers loved the mango, reach me {typed}",
                "Store notes": f"Down to 6 cans of UPC 0123456789 {typed}",
            },
        )
        comments = self._read(world, "search_consumer_comments", query="mango")
        assert "Shoppers loved the mango" in comments
        assert gone not in comments
        signals = self._read(world, "get_store_signals")
        assert "Down to 6 cans of UPC 0123456789" in signals
        assert gone not in signals
