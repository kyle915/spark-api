"""How the weekly summary words its figures, without a database.

Each total is handed over and written once, the conversion base keeps its own
name, and what the model returns is checked before it is kept: a number that
is not in the facts, a note to staff, or the same total twice.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from recaps.weekly_narration import numbers_are_grounded
from recaps.weekly_summary import (
    _SYSTEM,
    _SYSTEM_MONTH,
    FACTS_FORMAT,
    FACTS_FORMAT_KEY,
    REASON_UNAVAILABLE,
    REASON_UNGROUNDED,
    _facts_changed,
    _repeated_totals,
    compose_summary,
    fallback_weekly_summary,
    samples_handed_out,
)
from utils.ai_text import AiUnavailable

FACTS = {
    "brand": "Alpha Brand",
    "week": "Nov 16 to Nov 22, 2026",
    "events_run": 5,
    "approved_recaps": 6,
    "consumers_sampled": 1232,
    "units_sold": 116,
}
GOOD = (
    "Alpha Brand ran 5 events. The program sampled 1,232 consumers and sold 116 units."
)


def _compose(*replies, facts=FACTS):
    """``compose_summary`` with the model's replies given; also what it was asked."""
    with patch("recaps.weekly_summary.generate_summary", side_effect=replies) as model:
        result = compose_summary(facts)
    return result, [call.args[1] for call in model.call_args_list]


# ─── Facts ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "samples, reached, sampled, expected",
    [
        (232, 232, 232, None),  # one sample per person: the same figure
        (232, 230, 230, None),  # still counted from the people sampled
        (240, 0, 0, 240),  # nobody counted people, so this is its own figure
        (0, 0, 0, None),
        (90, 0, 90, None),
    ],
)
def test_samples_handed_out_only_when_it_is_its_own_figure(
    samples, reached, sampled, expected
):
    kpis = SimpleNamespace(samples_distributed=samples, consumers_reached=reached)
    assert samples_handed_out(kpis, sampled) == expected


def test_prompts_speak_to_the_brand_and_ask_for_each_figure_once():
    for prompt in (_SYSTEM, _SYSTEM_MONTH):
        assert "Ignite staff will check" not in prompt
        assert "The brand reads exactly what you write." in prompt
        assert "State each figure once" in prompt
        assert "call it a retailer, not a store" in prompt
        assert "'counted for conversion'" in prompt


# ─── The summary written without the model ──────────────────────────


def test_fallback_states_each_total_once():
    facts = {
        **FACTS,
        "stores": [{"store": "H-E-B", "consumers_sampled": 700}],
        "conversion": {
            "conversion_percent": 20.7,
            "covers": "retail and on-premise events only",
            "conversion_counted_on": 560,
        },
        "previous_week": {"week": "Nov 9 to Nov 15, 2026", "events_run": 3},
    }
    text = fallback_weekly_summary(facts)
    assert _repeated_totals(text, facts) == []
    # One row is a chain with all of its stores.
    assert "Retailers included H-E-B." in text
    assert (
        "Conversion was 20.7% at retail and on-premise events, "
        "on 560 counted for conversion."
    ) in text
    assert "consumers sampled at retail" not in text
    # Nothing was recorded for the week before, so no zero is printed for it.
    assert text.endswith("the program ran 3 events.")
    assert numbers_are_grounded(text, facts)


def test_fallback_keeps_the_percent_beside_the_counts_it_was_made_from():
    facts = {
        **FACTS,
        "units_sold": 740,
        "conversion": {
            "conversion_percent": 20.7,
            "units_sold": 701,
            "conversion_counted_on": 3393,
        },
    }
    text = fallback_weekly_summary(facts)
    assert "701 sold of 3393 counted for conversion." in text
    assert "sold 740 units" in text


def test_fallback_does_not_print_zero_for_a_count_nobody_recorded():
    facts = {
        k: v for k, v in FACTS.items() if k not in ("consumers_sampled", "units_sold")
    }
    assert "The program handed out 240 samples." in fallback_weekly_summary(
        {**facts, "samples_handed_out": 240}
    )
    text = fallback_weekly_summary(facts)
    assert "no consumers sampled and no units sold" in text
    assert " 0 " not in text


def test_fallback_calls_a_festival_a_location():
    facts = {
        **FACTS,
        "stores": [
            {"store": "Harvest Fest", "consumers_sampled": 700, "event_venue": True}
        ],
    }
    assert "Locations included Harvest Fest." in fallback_weekly_summary(facts)


# ─── Checking what the model wrote ──────────────────────────────────


def test_a_good_draft_is_kept_on_the_first_try():
    result, asked = _compose(GOOD)
    assert result == (GOOD, None)
    assert len(asked) == 1


def test_a_note_to_staff_gets_a_second_try_and_is_never_kept():
    noted = GOOD + "\n\nInternal note: check the Omaha count before sending."
    result, asked = _compose(noted, GOOD)
    assert result == (GOOD, None)
    assert "note to staff" in asked[1] and "Omaha" in asked[1]

    # Written again anyway: the text is kept, the note is not.
    result, asked = _compose(noted, noted)
    assert result == (GOOD, None)
    assert len(asked) == 2


def test_a_number_that_is_only_in_the_note_does_not_lose_the_text():
    noted = GOOD + "\n\nInternal note: 98765 looks wrong."
    assert _compose(noted, noted)[0] == (GOOD, None)


def test_a_draft_that_is_only_a_note_is_not_kept():
    note = "Internal note: nothing to report."
    assert _compose(note, note)[0] == (None, REASON_UNGROUNDED)


def test_a_total_stated_twice_gets_a_second_try():
    twice = GOOD + " In all, 1232 consumers were sampled."
    result, asked = _compose(twice, GOOD)
    assert result == (GOOD, None)
    assert "more than one sentence (1232)" in asked[1]
    # A repeat is clumsy, not wrong: the second attempt is kept with one.
    assert _compose(twice, twice)[0] == (twice, None)


def test_a_number_that_is_not_in_the_facts_is_never_kept():
    wrong = "The program sampled 98765 consumers."
    result, asked = _compose(wrong, wrong)
    assert result == (None, REASON_UNGROUNDED)
    assert "98765" in asked[1]


@pytest.mark.parametrize("second", ["Sampled 98765 people.", "", AiUnavailable("down")])
def test_a_usable_first_draft_survives_a_failed_second_try(second):
    twice = GOOD + " In all, 1232 consumers were sampled."
    assert _compose(twice, second)[0] == (twice, None)


def test_a_model_that_cannot_be_reached_says_so():
    assert _compose(AiUnavailable("down"))[0] == (None, REASON_UNAVAILABLE)
    assert _compose("")[0] == (None, REASON_UNAVAILABLE)


@pytest.mark.parametrize(
    "text, facts, repeated",
    [
        ("Sampled 1,232 people. Of the 1232, most came back.", {}, ["1232"]),
        ("Sampled 1,232 people and 1,232 cups went out.", {}, []),  # one sentence
        ("Sold 16 units. The week of Nov 16 was busy.", {"units_sold": 16}, []),
        ("Sold 6 units. 6 events ran.", {"units_sold": 6}, []),
        ("Sold 116 units. Another 1,116 came by. It cost 116.50.", {}, []),
        ("Sold 116 units. Conversion was 116%.", {}, []),
    ],
)
def test_repeated_totals(text, facts, repeated):
    assert _repeated_totals(text, {**FACTS, **facts}) == repeated


# ─── A published week is not rewritten for a new facts format ───────


def test_only_changed_results_count_against_a_row_in_another_format():
    old = {
        **FACTS,
        "samples_handed_out": 1232,
        "conversion": {"units_sold": 116, "sampled_at_those_events": 560, "note": "x"},
        "stores": [{"store": "H-E-B #614", "consumers_sampled": 700}],
    }
    new = {**FACTS, "stores": [{"store": "H-E-B", "consumers_sampled": 700}]}
    assert _facts_changed(old, new) is False
    for key in ("approved_recaps", "events_run", "consumers_sampled", "units_sold"):
        assert _facts_changed(old, {**new, key: 9000}) is True, key
    # "Not recorded" used to be stored as 0 and is now left out.
    assert _facts_changed({"consumers_sampled": 0}, {}) is False


def test_every_change_counts_against_a_row_in_this_format():
    stored = {**FACTS, FACTS_FORMAT_KEY: FACTS_FORMAT}
    assert _facts_changed(stored, FACTS) is False
    assert _facts_changed(stored, {**FACTS, "comment_count": 2}) is True
