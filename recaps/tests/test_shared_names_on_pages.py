"""Pages that read sold lines by name, when two product lines share the name.

Every brand, store and number here is made up.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from django.utils import timezone
import pytest

from ambassadors.tests.two_line_brand import (
    END,
    LAGOON,
    START,
    STORES,
    SUMMIT,
    TwoLineBrand,
    ticked,
)
from recaps import comment_insights, field_sampling_report, store_playbook
from recaps.explain_facts import product_facts
from recaps.field_sampling_report import sku_breakdown
from recaps.shared_names import RecapLines, SharedNames
from recaps.models import RecapAiReview
from recaps.recap_ai import comment_hashes
from recaps.store_profile import _products
from recaps.voice_intelligence import (
    build_voice_intelligence,
    custom_products,
    legacy_products,
)

OLD, NEW = (LAGOON, "Quince"), (SUMMIT, "Quince")
KELP, BIRCH = (LAGOON, "Kelp"), (SUMMIT, "Birch")


@pytest.mark.django_db(transaction=True)
class TestPagesWithSharedNames(TwoLineBrand):
    def window(self):
        first = timezone.make_aware(datetime.combine(START, time()))
        return first, timezone.make_aware(datetime.combine(END + timedelta(days=1), time()))

    # What changed, callouts: products with the units recaps logged for them.

    def test_the_units_follow_the_line(self):
        self.demo(poured={OLD: 50}, sold={"Quince": 5})
        self.demo(poured={NEW: 40}, sold={"Quince": 12})
        self.demo(poured={OLD: 10, NEW: 10}, sold={ticked(*NEW): 3})
        facts = {row["label"]: row for row in product_facts(self.tenant.id, START, END)}
        assert facts[ticked(*OLD)]["sold"] == 5
        assert facts[ticked(*NEW)]["sold"] == 15
        assert facts[ticked(*NEW)]["sold_recaps"] == 2
        assert facts[ticked(*NEW)]["unrated_sold"] == 0

    def test_units_of_an_open_name_are_left_out_like_an_unknown_product(self):
        self.demo(poured={OLD: 50, NEW: 50, KELP: 5}, sold={"Quince": 9, "Kelp": 2, "Other": 4})
        facts = {row["label"]: row for row in product_facts(self.tenant.id, START, END)}
        assert facts[ticked(*OLD)]["sold"] is None
        assert facts[ticked(*NEW)]["sold"] is None
        assert facts[ticked(*KELP)]["sold"] == 2

    def test_a_sold_line_keeps_its_product_once_the_name_is_no_longer_shared(self):
        """Its label still says the line; the other Quince was renamed."""
        demos = [self.demo(poured={NEW: 40}, sold={ticked(*NEW): 12})]
        other = self.products[OLD]
        other.name = "Pear"
        other.save()
        facts = {row["label"]: row for row in product_facts(self.tenant.id, START, END)}
        assert facts[ticked(*NEW)]["sold"] == 12
        rows = _products(self.tenant.id, [demo.id for demo in demos], [])
        assert [row["sold"] for row in rows] == [12]
        sold = {
            line["product"]: line["units"]
            for line in comment_insights.product_lines(self.tenant.id, START, END)
            if line["measure"] == "sold"
        }
        assert sold == {"Quince": 12}

    def test_one_recap_counts_once_however_many_fields_it_has(self):
        self.demo(poured={NEW: 40}, sold={ticked(*NEW): 2, "Quince": 3})
        facts = {row["label"]: row for row in product_facts(self.tenant.id, START, END)}
        assert (facts[ticked(*NEW)]["sold"], facts[ticked(*NEW)]["sold_recaps"]) == (5, 1)

    # What shoppers said, by product.

    def test_the_voice_of_shoppers_keeps_the_lines_apart(self):
        recaps = [
            (OLD, self.demo(poured={OLD: 10}, comment="Loved it.")),
            (NEW, self.demo(poured={NEW: 10}, comment="Loved it.")),
            (KELP, self.demo(poured={KELP: 10}, comment="Loved it.")),
        ]
        for _pair, recap in recaps:
            RecapAiReview.objects.create(
                is_custom=True,
                recap_id=recap.id,
                feedback_source_hash=comment_hashes([recap.id], True)[recap.id],
                feedback_extract={"purchase_intent": "likely", "themes": ["Loved it"]},
            )
        voice = build_voice_intelligence(self.tenant.id, start=START, end=END, staff=True)
        assert {row["label"] for row in voice["by_sku"]} == {ticked(*OLD), ticked(*NEW), "Kelp"}

    # One store's page.

    def test_a_stores_products(self):
        ids = [
            self.demo(poured={OLD: 50}, sold={"Quince": 5}).id,
            self.demo(poured={NEW: 40}, sold={"Quince": 12}).id,
            self.demo(poured={OLD: 1, NEW: 1}, sold={"Quince": 70}).id,
        ]
        rows = {row["label"]: row["sold"] for row in _products(self.tenant.id, ids, [])}
        assert rows == {ticked(*OLD): 5, ticked(*NEW): 12}

    def test_a_stores_playbook(self, monkeypatch):
        demos = [
            self.demo(poured={OLD: 50}, sold={"Quince": 5}),
            self.demo(poured={NEW: 40}, sold={"Quince": 12}),
            self.demo(poured={OLD: 1, NEW: 1}, sold={"Quince": 70}),
        ]
        monkeypatch.setattr(
            store_playbook,
            "_matching_prior_event_ids",
            lambda _event: [demo.event.pk for demo in demos],
        )
        playbook = store_playbook.build_store_playbook_for_event(demos[0].event) or {}
        rows = {row["name"]: row["sold"] for row in playbook["topSkus"]}
        assert rows == {ticked(*OLD): 5, ticked(*NEW): 12}

    # What sells where.

    def region(self, **more):
        return comment_insights.get_product_regions(self.tenant.id, START, END, **more)

    def test_each_line_is_its_own_product_in_a_state(self):
        for store in (*STORES, STORES[0]):
            self.demo(poured={OLD: 50, KELP: 60}, sold={"Quince": 5, "Kelp": 6}, store=store)
            self.demo(poured={NEW: 40}, sold={"Quince": 5}, store=store)
        (state,) = self.region()["states"]
        # Together the two would have led with 270 samples and 30 units.
        assert (state["sampled"]["product"], state["sampled"]["units"]) == ("Kelp", 180)
        assert (state["sold"]["product"], state["sold"]["units"]) == ("Kelp", 18)

    def test_a_leader_is_named_with_its_line(self):
        for store in (*STORES, STORES[0]):
            self.demo(poured={NEW: 40, BIRCH: 5}, sold={"Quince": 5, "Birch": 1}, store=store)
        (state,) = self.region()["states"]
        assert state["sampled"]["product"] == ticked(*NEW)
        assert (state["sold"]["product"], state["sold"]["units"]) == (ticked(*NEW), 15)

    def test_no_unit_is_lost_when_the_line_stays_open(self):
        self.demo(poured={OLD: 10, NEW: 10}, sold={"Quince": 7, "Kelp": 1})
        sold = [
            (line["product"], line["units"])
            for line in comment_insights.product_lines(self.tenant.id, START, END)
            if line["measure"] == "sold"
        ]
        assert sorted(sold) == [("Kelp", 1), ("Quince", 7)]

    def test_what_people_said_goes_to_the_line_the_demo_had(self, monkeypatch):
        recap_ids = [
            self.demo(poured={pair: 10}, comment="Loved the quince.").id
            for pair in (NEW, NEW, OLD)
        ]
        tags = [[f"C{pk}", "Quince", comment_insights.FEELING_POSITIVE] for pk in recap_ids]
        monkeypatch.setattr(
            comment_insights,
            "_product_feelings",
            lambda *args, **more: (comment_insights.COMMENTS_READY, tags, None),
        )
        (state,) = self.region()["states"]
        assert (state["spoken"]["product"], state["spoken"]["positive"]) == (ticked(*NEW), 2)

    # Field sampling.

    def test_samples_by_product_keep_the_lines_apart(self):
        self.demo(poured={OLD: 50, KELP: 5})
        self.demo(poured={NEW: 40})
        breakdown = sku_breakdown(self.tenant.id, *self.window())
        assert breakdown == {
            "mode": "quantity",
            "items": [
                {"product": ticked(*OLD), "total": 50},
                {"product": ticked(*NEW), "total": 40},
                {"product": "Kelp", "total": 5},
            ],
        }


@pytest.mark.django_db(transaction=True)
class TestTheFactsOnPostgres(TwoLineBrand):
    """The rule's own queries, on real rows."""

    def reader(self, *recaps):
        return RecapLines(SharedNames.for_tenant(self.tenant.id), [r.id for r in recaps])

    def ids(self, *pairs):
        return [self.products[pair].id for pair in pairs]

    def test_every_fact_is_read(self):
        poured = self.demo(poured={NEW: 1})
        tick = self.demo(ticks=[ticked(*NEW)])
        beside = self.demo(ticks=["Birch"])
        form = self.demo(form=self.summit_form)
        booked = self.demo(booked=[self.products[NEW]])
        nothing = self.demo()
        reader = self.reader(poured, tick, beside, form, booked, nothing)
        for recap in (poured, tick, beside, form, booked):
            assert reader.products("Quince", f"C{recap.id}") == self.ids(NEW)
        assert reader.products("Quince", f"C{nothing.id}") == []

    def test_a_legacy_recap(self):
        from recaps import models as recap_models

        event = self.demo(booked=[self.products[BIRCH]]).event
        recaps = [
            recap_models.Recap.objects.create(
                name="Old", approved=True, event=event, created_by=self.sys
            )
            for _ in range(2)
        ]
        recap_models.ProductSamples.objects.create(
            recap=recaps[0], product=self.products[OLD], quantity=3, created_by=self.sys
        )
        names = SharedNames.for_tenant(self.tenant.id)
        reader = RecapLines(names, legacy_ids=[r.id for r in recaps])
        assert reader.products("Quince", f"L{recaps[0].id}") == self.ids(OLD)
        assert reader.products("Quince", f"L{recaps[1].id}") == self.ids(NEW)

    def test_nothing_is_read_before_a_name_needs_it(self, django_assert_num_queries):
        reader = self.reader(self.demo(poured={NEW: 1}))
        with django_assert_num_queries(0):
            assert reader.products(ticked(*OLD), "C1") == self.ids(OLD)
            assert reader.products("Kelp", "C1") is None


@pytest.mark.parametrize("query", [custom_products, legacy_products])
def test_the_voice_queries_compile(query):
    sql, params = query([1, 2]).query.get_compiler("default").as_sql()
    assert "product_id" in sql and params == (1, 2)


def test_the_sampling_query_compiles():
    from recaps.models import CustomRecap

    query = field_sampling_report.samples_by_product(CustomRecap.objects.filter(tenant_id=1))
    sql, _params = query.query.get_compiler("default").as_sql()
    assert "GROUP BY" in sql
