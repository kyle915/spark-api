"""What a brand reads of a stored client summary (``recaps.client_text``).

The two tables are the contract: a note to staff never gets through, and a
real shopper comment that merely sounds like one always does."""

import pytest

from recaps.client_text import split_staff_notes

KEEP = [
    "Note: Conversion counts retail and on-premise events only.",
    "Shoppers asked staff about sugar.",
    "Check out was slow at two stores.",
    "One shopper said please check the price before sharing it with friends.",
    "Let it chill before sharing.",
    "Please check the label before sharing with kids.",
    "Shoppers wanted to try it before passing it on to a friend.",
    "Two shoppers asked the team to confirm it is gluten free before they buy.",
    "People wanted to review the ingredients before buying.",
    "Several consumers said the brand should add a zero sugar can.",
    '"Please make sure the client brings back the lime one," one shopper said.',
    "The team sampled 232 consumers at 8 stores in St. Louis and Omaha.",
    "The team should check stock at Publix before the next event.",
    "Staff only had two cases on hand at H-E-B No. 5.",
    "Customers told the account manager at Kroger that they need to add a cooler.",
    "Reviews of the peach flavor were strong.",
    "Shoppers asked for a review of the price.",
    "The brand was new to most shoppers.",
    "People who passed said they never share drinks.",
    "Conversion was 20.7% at retail and on-premise events, based on 701 units across 3,393 counted for conversion.",
    "Hi team,",
    "Store staff noted that shoppers check the label before buying.",
    "One reason to look at: price came up on 12 recaps.",
    "The recaps show 12 mentions of price.",
    "Shoppers must be 21 to buy.",
    "Consumers need to check the date before opening.",
    "A shopper will chill it before sending it to her son.",
    "Please check the can before it is opened.",
    "Shoppers asked us to check the date before it goes out of date.",
    "Shelf was empty before it goes on sale.",
    "One store asked for more signs.",
    "Most people who tried it wanted a second can; the store manager wants to add a display.",
    "Ignite ambassadors sampled 232 consumers.",
    "Check the price before sharing samples, one shopper said.",
    "Buyers told the team to review the price.",
    "Please review the summary below and let us know if you have questions.",
    "Ask for ID and check it before pouring.",
    "Please review the numbers in this report before our call on Friday.",
    "Please confirm the new price with the team before Friday.",
    "To do: more sampling at Whole Foods.",
    "Editor: Whole Foods magazine featured the drink.",
    "The account team at Kroger must approve the display.",
    "Please confirm your December calendar with your account manager by Friday.",
    "The report shows 42 demos: check the photo gallery for highlights.",
    "Internal temperature of the cooler was checked at every store.",
    "Note to retailers: the new case pack ships in January.",
    "Note for Shoppers: the lime can is seasonal.",
    "Draft beer sales rose while the sampling ran.",
    "Draft: 12 accounts poured the new flavor.",
    "Shoppers do not mention the brand by name yet.",
    "Kroger (Dallas) to add a cooler in May.",
    "All 12 recaps are approved.",
    "Shoppers had not tried the brand yet.",
]

NOTES = [
    "Internal note: check the Omaha count before sending.",
    "Note to Ignite staff: the Omaha store looks high.",
    "Note for the team - Omaha looks high.",
    "Staff note: verify Omaha.",
    "FYI team, Omaha is off.",
    "TODO: add the Kroger number.",
    "Reviewer: is 232 right?",
    "Please verify the Omaha count before sending.",
    "Ignite staff should confirm the Omaha count.",
    "Please confirm with the account manager that 232 is right.",
    "Do not share this summary with the client until the Omaha count is checked.",
    "Please review before sharing with the brand.",
    "Note: please verify the Omaha count.",
    "Note: verify the Omaha count.",
    "(Internal only: Omaha looks high.)",
    "There is no store count in FACTS.",
    "The facts provided do not include a store count.",
    "Please double-check the recap for Omaha.",
    "Please check with the team that Omaha is right.",
    "The shopper count in Omaha looks high; please verify before sending to the client.",
    "The Omaha count needs review before this goes to the brand.",
    "Use this preview to review layout, pacing, and recommendations before live launch.",
    "This draft needs a review by Ignite staff.",
    "**Internal note:** Omaha looks high.",
    "[Note to reviewer: Omaha looks high.]",
    "One store reported 240 units; please verify before sending to the client.",
    "Shoppers asked for lime; please verify the Omaha count before sending to the client.",
    "This summary has a high Omaha count; please verify it.",
    "Ignite to confirm the Omaha count.",
    "Ignite should confirm the Omaha count.",
    "Ignite: Omaha looks high.",
    "For Ignite staff: the conversion figure covers retail only.",
    "The data provided does not include stores, so please confirm before passing it on.",
    "Worth double-checking the Omaha count before this is sent.",
    "Check the Omaha count before publishing.",
    "Do not send this to the client.",
    "## Internal notes",
    "Sales rose - internal note: Omaha looks high.",
    "Please verify the Omaha count and let me know before sending to the client.",
    "Staff notes",
    "Internal: Omaha looks padded.",
    "(internal) Omaha looks high.",
    "[Internal] Omaha looks high.",
    "Internal - Omaha looks high.",
    "Note to self: Omaha looks high.",
    "Note to Kyle: Omaha looks high.",
    "Note for Kyle C. - Omaha looks high.",
    "Draft - do not send.",
    "DRAFT, not for sharing",
    "[Kyle to confirm Omaha numbers]",
    "(Kyle to confirm)",
    "Do not tell the brand about the Omaha no-show.",
    "Please don't mention the no-show to the client.",
    "This includes two recaps we have not approved yet.",
    "Two recaps haven't been reviewed.",
    "Three recaps are still waiting for approval.",
    "Omaha is based on unapproved recaps.",
    "To do: verify the Omaha count.",
    "Editor: is 232 right?",
    "Please confirm the Omaha count with the team.",
    "Please have the team verify Omaha.",
]


@pytest.mark.parametrize("sentence", KEEP)
def test_text_for_the_brand_is_kept(sentence):
    _shown, held = split_staff_notes(sentence)
    assert held == []


@pytest.mark.parametrize("sentence", NOTES)
def test_a_note_to_staff_is_held_back(sentence):
    shown, held = split_staff_notes(sentence)
    assert shown == ""
    assert held


def test_text_with_no_note_is_returned_as_written():
    text = 'Hi team,\n\nSampled 232. "Loved it!" said one.  Two spaces.\nLine 2'
    assert split_staff_notes(text) == (text, [])


def test_a_note_in_the_middle_leaves_the_rest_of_the_text():
    shown, held = split_staff_notes(
        "Sales rose in St. Louis. Please verify the Omaha count before sending. "
        "Shoppers liked lime.\n\nMore next week."
    )
    assert shown == "Sales rose in St. Louis. Shoppers liked lime.\n\nMore next week."
    assert held == ["Please verify the Omaha count before sending."]


def test_a_labelled_note_takes_the_rest_of_its_paragraph_only():
    shown, held = split_staff_notes(
        "Sales rose. Internal note: check Omaha. It looks high.\n\nShoppers liked lime."
    )
    assert shown == "Sales rose.\n\nShoppers liked lime."
    assert held == ["Internal note: check Omaha.", "It looks high."]


def test_a_heading_labels_the_block_below_it():
    shown, held = split_staff_notes(
        "Internal notes:\n\n- check Omaha\n- 240 looks high\n\nShoppers liked lime."
    )
    assert shown == "Shoppers liked lime."
    assert held == ["Internal notes:", "- check Omaha", "- 240 looks high"]


def test_a_note_that_ends_in_a_colon_takes_the_block_below_it():
    shown, held = split_staff_notes(
        "Internal note: check these stores:\n\n- Omaha\n- Lincoln\n\nShoppers liked lime."
    )
    assert shown == "Shoppers liked lime."
    assert held == ["Internal note: check these stores:", "- Omaha", "- Lincoln"]


def test_a_plain_note_label_goes_and_its_sentence_stays():
    assert split_staff_notes("Note: conversion counts retail events only.") == (
        "Conversion counts retail events only.",
        [],
    )


@pytest.mark.parametrize("empty", ["", None, "  \n "])
def test_nothing_in_nothing_out(empty):
    assert split_staff_notes(empty) == ("", [])
