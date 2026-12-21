"""Regression tests for engagement-led brand templates in KPI aggregation.

Brands without a literal "Consumers Sampled" field (Luckin Coffee, Bastion
Buntin, Brand Revolution, Breakaway, Dude Wipes, Sipli) previously returned
None from ``_consumers_sampled_from_fields``, zeroing out Program performance,
weekly/store/state charts, and Field events even while approved recaps and
hours worked existed.
"""

from __future__ import annotations

import pytest

from recaps import metric_mapping as mm
from recaps.report_service import _custom_engagement_totals
from recaps.tenant_overview import _CUSTOM_KPI_NAME_RE
from recaps.types import _consumers_sampled_from_fields


@pytest.mark.parametrize(
    ("label", "value", "expected"),
    [
        # Luckin Coffee
        ("Number of people approached and engaged", "60", 60),
        # Bastion Buntin / Brand Revolution
        ("How many people did you interact with?", "175", 175),
        # Breakaway
        (
            "How many people did you personally interact with about the brand / chips / disco?",
            "85",
            85,
        ),
        # Dude Wipes
        ("Consumer interaction count", "120", 120),
        # Sipli
        ("Number of unique people served", "42", 42),
    ],
)
def test_engaged_fallback_brands_match_and_pass_sql_gate(label, value, expected):
    assert _CUSTOM_KPI_NAME_RE.search(label), f"SQL gate dropped {label!r}"
    assert _consumers_sampled_from_fields([(label, value)]) == expected
    assert _custom_engagement_totals([(label, value)])["total_consumer"] == expected
    assert mm.vocabulary_metrics([label])[label] == mm.CONSUMERS_SAMPLED


def test_explicit_or_demographic_sampled_still_wins_over_engaged_fallback():
    pairs = [
        ("Number of people approached and engaged", "500"),
        ("Consumers Sampled", "90"),
    ]
    assert _consumers_sampled_from_fields(pairs) == 90

    gb_pairs = [
        ("Number of people approached and engaged", "500"),
        ("Men who sampled (Total)", "38"),
        ("Women who sampled (Total)", "52"),
    ]
    assert _consumers_sampled_from_fields(gb_pairs) == 90


def test_engaged_fallback_ignores_prose_and_demographics():
    assert (
        _consumers_sampled_from_fields(
            [("Number of people approached and engaged", "about 40 to 60")]
        )
        is None
    )
    assert (
        _consumers_sampled_from_fields(
            [("Demographics of unique people served", "25-45")]
        )
        is None
    )
    assert _consumers_sampled_from_fields([("Walk-by traffic", "1000")]) is None
    assert (
        _consumers_sampled_from_fields(
            [("Number of samples served even if someone receives two or more", "80")]
        )
        is None
    )
