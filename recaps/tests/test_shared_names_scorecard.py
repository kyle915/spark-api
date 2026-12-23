"""The product scorecard when two product lines share a product name.

Every brand, store and number here is made up.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest

from recaps.sku_scorecard import _compute_scorecard_uncached
from recaps.tenant_overview import conversion_window_totals
from ambassadors.tests.two_line_brand import END, LAGOON, START, STORES, SUMMIT, TwoLineBrand, ticked

BEFORE = START - timedelta(days=28)
OLD, NEW = (LAGOON, "Quince"), (SUMMIT, "Quince")
KELP, BIRCH = (LAGOON, "Kelp"), (SUMMIT, "Birch")


@pytest.mark.django_db(transaction=True)
class TestScorecardWithSharedNames(TwoLineBrand):
    def card(self, **scope):
        return _compute_scorecard_uncached(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            start_d=START,
            end_d=END,
            states=None,
            chains=None,
            product_ids=scope.get("product_ids"),
            limit=50,
            cache_state={"ai_failed": False},
            skip_ai_themes=True,
        )

    def items(self, card):
        return {(item.category, item.product_name): item for item in card.items}

    def adds_up(self, card):
        """Nothing of the brand is lost: units, and the dashboard's rate."""
        main = conversion_window_totals(self.tenant.id, START, END)
        assert sum(i.units_sold for i in card.items) == card.total_units_sold
        assert card.total_units_sold + card.unattributed_units_sold == main["sold"]
        return main

    @pytest.mark.parametrize("dash", [" — ", " – ", " - ", "—", ": ", "  "])
    def test_the_line_on_the_tick_gets_the_demo(self, dash):
        self.demo(ticks=[ticked(*NEW, dash)], total=10, sampled=50)
        self.demo(ticks=[ticked(*OLD, dash).upper()], total=6, sampled=20)
        card = self.card()
        items = self.items(card)
        assert set(items) == {OLD, NEW}
        new, old = items[NEW], items[OLD]
        assert (new.demos_count, new.samples_count, new.units_sold) == (1, 50, 10)
        assert (old.demos_count, old.samples_count, old.units_sold) == (1, 20, 6)
        assert (new.conversion_pct, old.conversion_pct) == (20.0, 30.0)
        assert card.unattributed_units_sold == 0
        self.adds_up(card)

    @pytest.mark.parametrize(
        "facts",
        [
            {"poured": {NEW: 40}},
            {"ticks": [ticked(*NEW)], "sampled": 40},
            {"ticks": [ticked(*BIRCH)], "sampled": 40},
            {"form": "summit", "sampled": 40},
            {"booked": [NEW], "sampled": 40},
            {"booked": [BIRCH], "sampled": 40},
        ],
    )
    def test_a_sold_line_without_a_line_goes_where_the_recap_points(self, facts):
        facts = dict(facts)
        if facts.pop("form", None):
            facts["form"] = self.summit_form
        facts["booked"] = [self.products[pair] for pair in facts.pop("booked", ())]
        self.demo(sold={"Quince": 8}, **facts)
        card = self.card()
        items = self.items(card)
        assert OLD not in items
        assert items[NEW].units_sold == 8
        self.adds_up(card)

    def test_a_tick_without_a_line_follows_the_form(self):
        self.demo(ticks=["Quince"], total=10, sampled=50, form=self.summit_form)
        assert set(self.items(self.card())) == {NEW}

    def test_a_sold_line_that_names_the_line(self):
        self.demo(
            poured={OLD: 10, NEW: 30},
            sold={ticked(*NEW): 9, ticked(*OLD): 1},
        )
        card = self.card()
        items = self.items(card)
        assert (items[NEW].units_sold, items[OLD].units_sold) == (9, 1)
        assert (items[NEW].conversion_pct, items[OLD].conversion_pct) == (30.0, 10.0)
        self.adds_up(card)

    def test_an_open_name_is_given_to_neither_line_and_nothing_is_lost(self):
        self.demo(ticks=[ticked(*KELP)], total=5, sampled=25)
        self.demo(ticks=["Quince"], total=10, sampled=50)
        card = self.card()
        items = self.items(card)
        assert set(items) == {KELP}
        assert (items[KELP].demos_count, items[KELP].units_sold) == (1, 5)
        assert card.total_skus == 1
        assert (card.total_demos, card.total_samples) == (2, 75)
        assert (card.total_units_sold, card.unattributed_units_sold) == (5, 10)
        assert (card.retailers[0].demos_count, card.retailers[0].units_sold) == (2, 15)
        self.adds_up(card)

    def test_an_open_name_keeps_its_share_from_the_products_beside_it(self):
        ticks = [ticked(*KELP), ticked(*BIRCH), "Quince"]
        self.demo(ticks=ticks, sold={"Kelp": 3, "Birch": 2, "Quince": 4}, sampled=60)
        card = self.card()
        items = self.items(card)
        assert set(items) == {KELP, BIRCH}
        assert [items[p].samples_count for p in (KELP, BIRCH)] == [20, 20]
        assert [items[p].units_sold for p in (KELP, BIRCH)] == [3, 2]
        assert [items[p].conversion_pct for p in (KELP, BIRCH)] == [15.0, 10.0]
        assert card.total_samples == 60
        assert (card.total_units_sold, card.unattributed_units_sold) == (5, 4)
        self.adds_up(card)

    def test_units_nobody_can_place_never_show_as_a_rate_of_zero(self):
        self.demo(poured={OLD: 20, NEW: 20, KELP: 10}, sold={"Quince": 6, "Kelp": 1})
        self.demo(poured={NEW: 40}, sold={"Quince": 10})
        card = self.card()
        items = self.items(card)
        assert (items[NEW].units_sold, items[NEW].conversion_pct) == (10, 25.0)
        assert (items[OLD].units_sold, items[OLD].conversion_pct) == (0, None)
        assert (items[NEW].rated_demos, items[NEW].unrated_demos) == (1, 1)
        assert items[KELP].conversion_pct == 10.0
        assert (items[OLD].samples_count, items[NEW].samples_count) == (20, 60)
        assert (card.total_units_sold, card.unattributed_units_sold) == (11, 6)
        self.adds_up(card)

    def test_the_period_before_is_read_the_same_way(self):
        for day, units in ((START, 10), (BEFORE, 5)):
            self.demo(ticks=[ticked(*NEW)], total=units, sampled=50, day=day)
            self.demo(ticks=[ticked(*OLD)], total=2 * units, sampled=50, day=day)
            self.demo(ticks=["Quince"], total=7, sampled=50, day=day)
        items = self.items(self.card())
        new, old = items[NEW], items[OLD]
        assert (new.prior_demos_count, new.prior_units_sold) == (1, 5)
        assert (old.prior_demos_count, old.prior_units_sold) == (1, 10)
        assert (new.prior_conversion_pct, old.prior_conversion_pct) == (10.0, 20.0)

    def test_a_bare_sold_name_takes_no_share_beside_the_lines_that_were_poured(self):
        self.demo(ticks=[ticked(*OLD), ticked(*NEW)], sold={"Quince": 6}, sampled=60)
        card = self.card()
        items = self.items(card)
        assert (items[OLD].samples_count, items[NEW].samples_count) == (30, 30)
        assert (items[OLD].units_sold, items[NEW].units_sold) == (0, 0)
        assert (card.total_demos, card.total_samples) == (1, 60)
        assert card.unattributed_units_sold == 6
        self.adds_up(card)

    def test_a_line_that_is_gone_is_not_read_as_another_line(self):
        """The line was renamed after the recap came in."""
        label = "Old Lagoon — Quince"
        self.demo(ticks=[label], total=5, sampled=50)
        self.demo(ticks=[ticked(*KELP)], sold={label: 4}, sampled=50)
        card = self.card()
        assert OLD not in self.items(card) and NEW not in self.items(card)
        assert (card.total_demos, card.total_samples) == (2, 100)
        assert card.total_units_sold + card.unattributed_units_sold == 9
        self.adds_up(card)

    def test_a_product_that_moved_to_the_other_line(self):
        """Its old labels name a line that no longer has it."""
        kelp = self.products[KELP]
        kelp.product_type = self.lines[SUMMIT]
        kelp.save()
        self.product(LAGOON, "Moss")
        self.demo(ticks=[ticked(*KELP)], total=5, sampled=50)
        self.demo(ticks=[ticked(SUMMIT, "Kelp")], total=6, sampled=50)
        card = self.card()
        (item,) = card.items
        assert (item.category, item.demos_count, item.units_sold) == (SUMMIT, 2, 11)
        self.adds_up(card)

    def test_a_dose_is_not_another_dose(self):
        for line, name in ((LAGOON, "Moss 75mg"), (SUMMIT, "Moss 75mg"), (LAGOON, "Moss 7.5mg")):
            self.products[line, name] = self.product(line, name)
        self.demo(ticks=[ticked(LAGOON, "Moss 7.5mg")], total=5, sampled=50)
        self.demo(ticks=[ticked(LAGOON, "Moss 75mg")], total=7, sampled=50)
        items = self.items(self.card())
        assert {name: item.units_sold for (_line, name), item in items.items()} == {
            "Moss 7.5mg": 5,
            "Moss 75mg": 7,
        }

    def test_texts_without_a_category_name_the_line(self):
        from spark_mcp import tools

        self.demo(ticks=[ticked(*NEW)], total=10, sampled=50)
        self.demo(ticks=[ticked(*BIRCH)], total=5, sampled=50)
        card = self.card()
        assert {item.product_name for item in card.items} == {"Quince", "Birch"}
        ctx = tools.ToolContext(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            user_id=1,
            connection=None,
        )
        with patch("recaps.sku_scorecard._compute_scorecard_sync", return_value=card):
            out, _count = tools.get_sku_scorecard(ctx, {})
        assert {row["sku"] for row in out["skus"]} == {ticked(*NEW), "Birch"}

    def test_the_weekly_card_names_the_line(self):
        from brand_insights import weekly_detectors

        for _demo in range(3):
            self.demo(ticks=[ticked(*NEW)], total=20, sampled=50)
            self.demo(ticks=[ticked(*OLD)], total=5, sampled=50)
        with patch("recaps.sku_scorecard._compute_scorecard_sync", return_value=self.card()):
            ((finding, *_rest), *_more) = weekly_detectors.detect_sku_retailer_mismatch(
                self.tenant.id, END, START, END
            )
        assert finding.template.startswith(f"{ticked(*NEW)} converted 40.0% over 3 demos")
        assert finding.facts["product_name"] == ticked(*NEW)

    def test_one_product_on_its_own_page(self):
        self.demo(ticks=[ticked(*NEW)], total=10, sampled=50)
        self.demo(ticks=[ticked(*OLD)], total=3, sampled=30)
        self.demo(ticks=["Quince"], total=7, sampled=70)
        card = self.card(product_ids=[self.products[OLD].id])
        (item,) = card.items
        assert (item.demos_count, item.samples_count, item.units_sold) == (1, 30, 3)
        assert (card.total_demos, card.total_samples) == (1, 30)
        assert card.unattributed_units_sold == 0

    def test_a_comment_goes_to_the_line_the_demo_poured(self):
        self.demo(ticks=[ticked(*NEW)], sampled=10, comment="The quince was lovely and light.")
        self.demo(
            ticks=[ticked(*OLD), ticked(*NEW)],
            sampled=10,
            comment="They liked The Summit Tonic Quince more than anything.",
        )
        self.demo(
            ticks=[ticked(*OLD), ticked(*NEW)],
            sampled=10,
            comment="Quince went down well with everyone.",
        )
        items = self.items(self.card())
        assert {q.text for q in items[NEW].sample_quotes} == {
            "The quince was lovely and light.",
            "They liked The Summit Tonic Quince more than anything.",
        }
        assert items[OLD].sample_quotes == []

    def test_a_product_entered_twice_in_one_line_is_credited_as_before(self):
        again = self.product(LAGOON, "Kelp")
        self.demo(ticks=[ticked(*KELP)], total=4, sampled=20)
        (item,) = self.card().items
        assert item.product_id == str(self.products[KELP].id)
        assert item.product_id != str(again.id)

    def test_an_archived_product_still_makes_the_name_a_shared_one(self):
        old = self.products[OLD]
        old.is_archived = True
        old.save()
        self.demo(ticks=["Quince"], total=4, sampled=20)
        card = self.card()
        assert card.items == []
        assert (card.total_demos, card.total_samples) == (1, 20)
        assert card.unattributed_units_sold == 4

    def test_stores_count_every_demo_once(self):
        self.demo(ticks=[ticked(*NEW)], total=10, sampled=50, store=STORES[1])
        self.demo(ticks=["Quince"], total=2, sampled=10, store=STORES[1])
        card = self.card()
        (store,) = card.retailers
        assert (store.demos_count, store.samples_count, store.units_sold) == (2, 60, 12)
        assert store.conversion_pct == 20.0
