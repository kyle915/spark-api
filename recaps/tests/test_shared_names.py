"""One rule for a product name that two product lines of a brand share.

Every brand, product line, product and number here is made up.
"""

from __future__ import annotations

import pytest

from recaps import shared_names
from recaps.shared_names import RecapLines, SharedNames, Written

LAGOON, SUMMIT = "Lagoon Fizz", "The Summit Tonic"
CATALOG = [
    (1, "Quince", LAGOON),
    (2, "Fig", LAGOON),
    (3, "Quince", SUMMIT),
    (4, "Fig", SUMMIT),
    (5, "Kelp", LAGOON),
    (6, "Birch", SUMMIT),
    (7, "Moss", "Lagoon Fizz Zero"),
]


@pytest.fixture
def names():
    return SharedNames(CATALOG)


class TestTheLineInTheLabelWins:
    @pytest.mark.parametrize(
        "label",
        [
            "The Summit Tonic — Quince",
            "The Summit Tonic – Quince",
            "The Summit Tonic - Quince",
            "The Summit Tonic- Quince",
            "The Summit Tonic—Quince",
            "the summit tonic — QUINCE",
            "THE  SUMMIT   TONIC  —  quince ",
            "The Summit Tonic: Quince",
            "The Summit Tonic Quince",
            "TheSummitTonic — Quince",
            "Quince (The Summit Tonic)",
            "Quince - The Summit Tonic",
            "Summit Tonic — Quince",
        ],
    )
    def test_however_it_is_written(self, names, label):
        assert names.read(label) == Written("quince", "the summit tonic")
        assert RecapLines(names).products(label, "C1") == [3]

    def test_the_other_line_is_as_good(self, names):
        assert RecapLines(names).products("Lagoon Fizz — Quince", "C1") == [1]

    def test_a_label_without_a_line_leaves_it_open(self, names):
        assert names.read("Quince") == Written("quince", None)
        assert RecapLines(names).products("Quince", "C1") == []

    def test_a_line_without_that_product_never_gives_it_to_another_line(self, names):
        assert names.read("Lagoon Fizz Zero — Quince") == Written(
            "quince", None, wrong_line=True
        )
        assert RecapLines(names).products("Lagoon Fizz Zero — Quince", "C1") == []

    def test_a_longer_line_name_is_not_read_as_the_shorter_one(self):
        names = SharedNames([*CATALOG, (8, "Quince", "Lagoon Fizz Zero")])
        assert RecapLines(names).products("Lagoon Fizz Zero — Quince", "C1") == [8]
        assert RecapLines(names).products("Lagoon Fizz — Quince", "C1") == [1]

    def test_a_line_called_just_that_keeps_its_own_name(self):
        names = SharedNames([*CATALOG, (8, "Quince", "Summit Tonic")])
        assert RecapLines(names).products("Summit Tonic — Quince", "C1") == [8]
        assert RecapLines(names).products("The Summit Tonic — Quince", "C1") == [3]

    def test_a_line_named_like_a_product(self):
        names = SharedNames(
            [(1, "Quince", "Quince Fizz"), (2, "Quince", SUMMIT), (3, "Fig", SUMMIT)]
        )
        assert RecapLines(names).products("Quince Fizz — Quince", "C1") == [1]
        assert RecapLines(names).products("Quince", "C1") == []

    def test_words_that_could_be_split_two_ways_take_the_longer_line(self):
        names = SharedNames(
            [
                (1, "Berry Mix", "Red"),
                (2, "Berry Mix", "Blue"),
                (3, "Mix", "Red Berry"),
                (4, "Mix", "Blue"),
            ]
        )
        assert RecapLines(names).products("Red Berry — Mix", "C1") == [3]

    @pytest.mark.parametrize(
        ("label", "line"),
        [
            ("Lagoon Fizz Hard Seltzer — Quince", "lagoon fizz"),
            ("Quince 4 pack, The Summit Tonic", "the summit tonic"),
            ("Something Else Quince", None),
            ("Quince", None),
        ],
    )
    def test_a_line_in_longer_wording(self, names, label, line):
        assert names.written_line(label, "quince") == Written("quince", line)

    @pytest.mark.parametrize("label", ["Old Lagoon — Quince", "Old Lagoon — Quince 12oz"])
    def test_a_line_that_was_renamed_or_emptied_is_not_another_line(self, names, label):
        assert names.written_line(label, "quince") == Written("quince", None, wrong_line=True)
        assert RecapLines(names).right_product(label, 1, "C1") is None

    @pytest.mark.parametrize("dash", [" — ", " - ", ": ", " "])
    def test_a_line_with_only_a_placeholder_is_a_line_too(self, dash):
        names = SharedNames([*CATALOG, (8, "Nonactive", "Old Meadow")])
        assert names.read(f"Old Meadow{dash}Quince") == Written("quince", None, wrong_line=True)
        assert RecapLines(names).products(f"Old Meadow{dash}Kelp", "C1") is None

    def test_a_renamed_line_is_not_decided_by_the_recap(self, names, monkeypatch):
        monkeypatch.setattr(shared_names, "custom_recap_links", lambda ids: [(1, 9, None)])
        monkeypatch.setattr(shared_names, "form_lines", lambda ids: [(9, {"lagoon fizz"})])
        monkeypatch.setattr(shared_names, "custom_samples", lambda ids: [])
        monkeypatch.setattr(shared_names, "ticked_answers", lambda *args: [])
        lines = RecapLines(names, [1])
        assert lines.products("Quince", "C1") == [1]
        assert lines.products("Old Lagoon — Quince", "C1") == []

    @pytest.mark.parametrize(
        ("label", "product"),
        [("Hard — 12oz", 1), ("12oz — Hard", 2), ("Red — Berry Mix", 5), ("Red Berry — Mix", 6)],
    )
    def test_the_dash_tells_line_and_product_apart(self, label, product):
        names = SharedNames(
            [
                (1, "12oz", "Hard"),
                (2, "Hard", "12oz"),
                (3, "Hard", "Red"),
                (4, "12oz", "Red"),
                (5, "Berry Mix", "Red"),
                (6, "Mix", "Red Berry"),
                (7, "Mix", "Hard"),
                (8, "Berry Mix", "Hard"),
            ]
        )
        assert RecapLines(names).products(label, "C1") == [product]

    def test_two_lines_in_one_label_stay_open(self, names):
        written = names.written_line("Lagoon Fizz or The Summit Tonic quince", "quince")
        assert written == Written("quince", None, wrong_line=True)


class TestASoldLineAfterARename:
    """A sold field written with its line, once no other line has the name."""

    def test_the_full_label_still_finds_the_product(self):
        names = SharedNames([(1, "Quince", LAGOON), (3, "Pear", SUMMIT)])
        assert not names
        assert names.labelled("The Summit Tonic — Pear") == [3]
        assert names.labelled("Lagoon Fizz — Quince") == [1]
        assert names.labelled("The Summit Tonic — Quince") == []
        assert names.labelled("Quince") == []


class TestALooserMatchIsPutRight:
    @pytest.mark.parametrize(
        ("label", "found", "right"),
        [
            ("Summit tonic quince 12oz", 1, 3),
            ("Summit tonic quince 12oz", 3, 3),
            ("Quince 12oz", 1, None),
            ("Anything", 5, 5),
        ],
    )
    def test_by_the_label(self, names, label, found, right):
        assert RecapLines(names).right_product(label, found) == right

    def test_the_copy_that_was_found_stays(self):
        names = SharedNames([*CATALOG, (8, "quince", SUMMIT)])
        assert RecapLines(names).right_product("The Summit Tonic quince", 8) == 8

    @pytest.mark.parametrize(
        ("on_sale", "products"), [([1, 5], [1]), ([1, 3], []), ([5], []), ([3], [3])]
    )
    def test_without_a_recap_the_only_line_still_sold_has_the_name(self, names, on_sale, products):
        assert shared_names.catalog_products(names, on_sale, "Quince") == products
        assert shared_names.catalog_products(names, on_sale, "Summit Tonic Quince") == [3]
        assert shared_names.catalog_products(names, on_sale, "Kelp") is None


class TestWhatIsLeftAlone:
    def test_a_name_only_one_line_has(self, names):
        assert RecapLines(names).products("Kelp", "C1") is None
        assert names.shared_name(5) is None
        assert names.label(5) == "Kelp"

    def test_a_brand_without_shared_names(self):
        names = SharedNames([(1, "Quince", LAGOON), (2, "Birch", SUMMIT)])
        assert not names
        assert RecapLines(names, [1]).products("Quince", "C1") is None
        assert names.undecided_ids() == frozenset()

    def test_a_product_twice_in_one_line_is_not_a_shared_name(self):
        assert not SharedNames([(1, "Quince", LAGOON), (2, "QUINCE", "lagoon  fizz")])

    def test_both_copies_come_back_when_the_other_line_has_it_too(self):
        names = SharedNames([*CATALOG, (8, "quince", SUMMIT)])
        assert RecapLines(names).products("The Summit Tonic — Quince", "C1") == [3, 8]

    def test_a_retired_placeholder_is_no_name(self):
        assert not SharedNames([(1, "Nonactive", LAGOON), (2, "Nonactive", SUMMIT)])

    def test_two_strengths_are_two_names(self):
        assert not SharedNames([(1, "Quince 7.5mg", LAGOON), (2, "Quince 75mg", SUMMIT)])


class TestIdsForAnOpenName:
    def test_they_are_no_product_and_not_the_matchers_own_mark(self, names):
        ids = names.undecided_ids()
        assert len(ids) == 2
        assert max(ids) < -1

    def test_what_an_open_name_could_be(self, names):
        assert names.unsure_beside([names.undecided_id("quince"), 5]) == {1, 3}
        assert names.unsure_beside([1, 3, 5]) == frozenset()

    def test_the_line_is_shown_only_for_a_shared_name(self, names):
        assert names.label(3) == "The Summit Tonic — Quince"
        assert names.label(3, "Quince 12oz") == "The Summit Tonic — Quince 12oz"


# ─── the facts on one recap ─────────────────────────────────────────


def _facts(names, *, form=(), sampled=(), booked=()):
    reader = RecapLines(names)
    reader._facts = {
        "C1": shared_names._Facts(
            form={shared_names._words(line) for line in form},
            sampled={names.pair(pid) for pid in sampled},
            booked={names.pair(pid) for pid in booked},
        )
    }
    return reader.products("Quince", "C1")


class TestTheFactsOfTheRecap:
    @pytest.mark.parametrize(
        ("facts", "products"),
        [
            # That very product was sampled or ticked there.
            ({"sampled": [3]}, [3]),
            ({"sampled": [1, 6]}, [1]),
            ({"sampled": [3], "booked": [1]}, [3]),
            # The form offers one line.
            ({"form": [SUMMIT]}, [3]),
            ({"form": [SUMMIT, "Lagoon Fizz Zero"]}, [3]),
            # It was the only one booked, or its line the only one there.
            ({"booked": [1]}, [1]),
            ({"sampled": [6]}, [3]),
            ({"booked": [5]}, [1]),
            ({"booked": [1, 3], "sampled": [6]}, [3]),
            ({"form": [LAGOON, SUMMIT], "sampled": [5]}, [1]),
            # A line that has no such product says nothing.
            ({"form": ["Lagoon Fizz Zero"], "sampled": [6]}, [3]),
        ],
    )
    def test_exactly_one_line_is_left(self, names, facts, products):
        assert _facts(names, **facts) == products

    @pytest.mark.parametrize(
        "facts",
        [
            {},
            {"form": [LAGOON, SUMMIT]},
            {"sampled": [1, 3]},
            {"sampled": [1, 3], "booked": [1]},
            {"sampled": [1, 3], "form": [LAGOON]},
            {"sampled": [5, 6]},
            {"sampled": [5, 6], "booked": [5]},
            {"booked": [1, 3]},
            {"booked": [5, 6]},
            # Two facts that say different things settle nothing.
            {"booked": [1], "sampled": [6]},
            {"form": [LAGOON], "sampled": [6]},
        ],
    )
    def test_more_than_one_line_is_left(self, names, facts):
        assert _facts(names, **facts) == []

    def test_a_recap_nothing_is_known_about(self, names):
        reader = RecapLines(names)
        assert reader.products("Quince", "C9") == []


@pytest.mark.parametrize(
    "query",
    [
        lambda: shared_names.brand_products(1),
        lambda: shared_names.custom_recap_links([1]),
        lambda: shared_names.legacy_recap_links([1]),
        lambda: shared_names.form_layouts([1]),
        lambda: shared_names.form_fields([1]),
        lambda: shared_names.custom_samples([1]),
        lambda: shared_names.legacy_samples([1]),
        lambda: shared_names.booked_products([1]),
        lambda: shared_names.answers_to([1], [1]),
    ],
)
def test_the_queries_compile(query):
    sql, _params = query().query.get_compiler("default").as_sql()
    assert sql.startswith("SELECT")
