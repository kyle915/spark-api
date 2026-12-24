"""A report cleans each written store name once.

A brand's recaps name the same few hundred stores thousands of times, and the
reports clean every one of those names. The brand's own map of store names
remembers what it already answered; it is made anew for every calculation, so
nothing is remembered after a name changes.
"""

from __future__ import annotations

import pickle

import pytest

from events.retailer_aliases import StoreNames
from recaps import chain_names
from recaps.catalog_hygiene import clean_store_display_name

NAMES = [
    "",
    None,
    "  ",
    "Liquors",
    "Store",
    "heb",
    "H-E-B #614",
    "HEB 725",
    "Total Wine",
    "total wines & more #903",
    "Total O'Fallon",
    "lol liquor",
    "LOL Liquors (Foster)",
    "LOL Liquors - Foster",
    "Hotel Austin",
    "Trader Joe's",
    "TRADER JOES",
    "7-eleven",
    "Kroger #055",
    "kroger store 55",
    "Northgate Gonzales Market",
    "Café (Tampa)",
    "Giant - Eagle",
    "Giant York",
    "Walmart Supercenter",
    "WALMART Austin",
    "x" * 400,
]
TOWNS = ["", None, "1 Main St, Austin, TX 78701", "Tampa, FL", "Foster, CA"]
ACCEPTED = {"heb": "H-E-B", "trader joes": "Trader Joe's", "total wine": "Total Wine"}
SPELLINGS = {
    "names": {"lol liquors foster": "LOL Liquors (Foster)", "hotel": "Hotel"},
    "apart": ["trader joes"],
    "placed": {"lol liquors foster": "LOL Liquors (Foster)"},
}


def _all(names):
    return [
        clean_store_display_name(n, names(), strip_store_number=strip, address=town)
        for n in NAMES
        for town in TOWNS
        for strip in (False, True)
    ]


def test_a_remembered_answer_is_the_answer():
    kept = StoreNames(ACCEPTED, SPELLINGS)
    fresh = _all(lambda: StoreNames(ACCEPTED, SPELLINGS))
    assert _all(lambda: kept) == fresh
    assert _all(lambda: kept) == fresh  # now from memory
    assert any(fresh)


def test_each_name_is_worked_out_once_per_town(monkeypatch):
    asked = []
    real = chain_names.chain_label
    monkeypatch.setattr(
        chain_names, "chain_label", lambda *a, **k: asked.append(a) or real(*a, **k)
    )
    names = StoreNames(ACCEPTED, SPELLINGS)
    for _ in range(3):
        for town in ("Austin, TX", "Tampa, FL"):
            clean_store_display_name(
                "Hotel Austin", names, strip_store_number=True, address=town
            )
    assert len(asked) == 2


def test_one_brands_names_are_not_anothers():
    one = StoreNames({"heb": "H-E-B"})
    two = StoreNames({"heb": "Heb Foods"})
    assert clean_store_display_name("heb", one) == "H-E-B"
    assert clean_store_display_name("heb", two) == "Heb Foods"
    assert clean_store_display_name("heb", StoreNames({})) != "Heb Foods"


@pytest.mark.parametrize("aliases", [None, {}, {"heb": "H-E-B"}])
def test_a_plain_map_is_not_changed(aliases):
    before = dict(aliases) if aliases is not None else None
    clean_store_display_name("heb", aliases)
    assert aliases == before


def test_remembering_does_not_change_the_map_itself():
    names = StoreNames(ACCEPTED, SPELLINGS)
    _all(lambda: names)
    assert dict(names) == ACCEPTED
    assert clean_store_display_name("heb", pickle.loads(pickle.dumps(names))) == "H-E-B"
