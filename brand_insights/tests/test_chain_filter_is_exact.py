"""Choosing a store or a chain shows that store or chain, nothing else.

"Target" is not "Target Liquor", "HEB" is "H-E-B #614", and a store whose
visits and sales were saved under two spellings is found by either one. A
buyer's deck must never carry another chain's results.
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone

from ambassadors.models import FileType
from brand_insights.photo_wall import _photo_matches_scope
from brand_insights.pitch_qbr_data import (
    build_native_recap_buyer_rollup,
    build_pitch_pos_halo,
    build_pitch_shelf_compliance,
    build_pitch_shopper_voice,
    scoped_canonical_visits,
)
from brand_insights.tests.test_one_name_per_store import _Base
from events import models as em
from pilot.actions import build_weekly_buyer_store_report
from pilot.models import (
    CanonicalVisit,
    FinanceException,
    RetailerSalesImport,
    RetailerSalesRow,
    StoreRecommendationAction,
)
from pilot.tests.test_milestone1_workspaces_and_isolation import _gql_exec
from recaps import models as recap_models
from recaps.program_dashboard_insights import compute_program_dashboard_insights

START, END = date(2026, 11, 1), date(2026, 11, 30)
DAY = date(2026, 11, 4)
WEEK = date(2026, 11, 2)


class _Seeded(_Base):
    def _visit(self, key, label, chain, units, address=""):
        return CanonicalVisit.objects.create(
            tenant=self.tenant,
            visit_date=DAY,
            store_key=key,
            store_label=label,
            chain_key=key.split("#")[0],
            chain_label=chain,
            address=address,
            state_code="TX",
            status=CanonicalVisit.STATUS_COMPLETED,
            rep_observed_units=units,
            cached_supported_cost=Decimal("100.00"),
            cached_total_cost=Decimal("100.00"),
            cached_cost_incomplete=False,
        )

    def _sale(self, n, key, label, week, units, status=None):
        RetailerSalesRow.objects.create(
            sales_import=self.imp,
            tenant=self.tenant,
            row_number=n,
            store_key=key,
            store_label=label,
            raw_retailer=label.split(" #")[0],
            chain_key=key.split("#")[0],
            product=self.product,
            week_start=week,
            week_end=week,
            register_units=units,
            baseline_units=20,
            match_status=status or RetailerSalesRow.MATCH_MATCHED,
        )

    def _seed(self):
        self.product = em.Product.objects.create(
            name="Peach",
            tenant=self.tenant,
            created_by=self.staff,
            product_type=em.ProductType.objects.create(
                name="Seltzer", tenant=self.tenant, created_by=self.staff
            ),
        )
        self.imp = RetailerSalesImport.objects.create(
            tenant=self.tenant,
            retailer_banner="",
            owner=self.staff,
            period_start=START,
            period_end=END,
            filename="pos.csv",
            file_sha256="c" * 64,
            total_rows=4,
            matched_rows=2,
        )
        self.typed = self._visit("totalwine#903", "Total Wine #903", "Total Wine", 5)
        self.again = self._visit(
            "totalwineandmore#903", "Total Wine & More #903", "Total Wine & More", 7
        )
        self.bar = self._visit(
            "totalwinebar#905", "Total Wine Bar #905", "Total Wine Bar", 11
        )
        self._sale(1, "totalwineandmore#903", "Total Wine & More #903", WEEK, 40)
        self._sale(2, "totalwinebar#905", "Total Wine Bar #905", WEEK, 90)
        unmatched = RetailerSalesRow.MATCH_UNMATCHED_PRODUCT
        self._sale(3, "totalwine#903", "Total Wine #903", WEEK, 1, unmatched)
        self._sale(4, "totalwinebar#905", "Total Wine Bar #905", WEEK, 1, unmatched)
        cache.clear()


@pytest.mark.django_db
class TestBuyerReport(_Seeded):
    def _rows(self, **filters: Any):
        report = build_weekly_buyer_store_report(
            self.access, period_start=START, period_end=END, **filters
        )
        return {r["store_label"]: r for r in report["rows"]}

    def test_a_chain_is_its_own_stores_only(self):
        self._seed()
        for chosen in ("Total Wine", "total wine & more", "TotalWine"):
            assert set(self._rows(retailer_filter=chosen)) == {
                "Total Wine & More #903"
            }, chosen
        assert set(self._rows(retailer_filter="Total Wine Bar")) == {
            "Total Wine Bar #905"
        }
        assert self._rows(retailer_filter="Wine") == {}

    def test_a_store_with_only_an_open_action_follows_the_same_filters(self):
        self._seed()
        for n, name in ((906, "Total Wine Bar"), (907, "Total Wine")):
            StoreRecommendationAction.objects.create(
                tenant=self.tenant,
                store_key=f"{name.replace(' ', '').lower()}#{n}",
                store_label=f"{name} #{n}",
                action_type=StoreRecommendationAction.ACTION_HOLD,
                idempotency_key=str(n),
                owner=self.staff,
            )
        asked: list[dict[str, Any]] = [
            {"retailer_filter": "Total Wine"},
            {"chains": ["Total Wine & More"]},
        ]
        for filters in asked:
            rows = self._rows(**filters)
            assert set(rows) == {"Total Wine & More #903", "Total Wine #907"}, filters
            assert {r["retailer_banner"] for r in rows.values()} == {
                "Total Wine & More"
            }

    def test_the_chain_column_has_no_store_number_or_town(self):
        self._seed()
        self._visit("heb#614", "HEB #614", "HEB #614", 3, "1 A St, Austin, TX 78701")
        self._visit(
            "walmartaustin", "Walmart Austin", "Walmart Austin", 3, "2 B St, Austin, TX"
        )
        banners = {r["retailer_banner"] for r in self._rows().values()}
        assert banners == {"Total Wine & More", "Total Wine Bar", "H-E-B", "Walmart"}


@pytest.mark.django_db
class TestDeckScope(_Seeded):
    def test_visits_and_sales_meet_under_either_spelling(self):
        self._seed()
        visits = scoped_canonical_visits(
            self.tenant,
            period_start=START,
            period_end=END,
            retailer_filter="Total Wine",
        )
        assert {v.pk for v in visits} == {self.typed.pk, self.again.pk}
        assert {v.store_key for v in visits} == {"totalwineandmore#903"}
        # The sales file says "Total Wine & More"; one visit says "Total Wine".
        halo = build_pitch_pos_halo(
            self.tenant,
            visits=[CanonicalVisit.objects.get(pk=self.typed.pk)],
            period_start=START,
            period_end=END,
            scoped=True,
        )
        assert halo["matchedStores"] == 1
        self.typed.refresh_from_db()
        assert self.typed.store_key == "totalwine#903"

    def test_demo_spend_is_the_chains_own(self):
        self._seed()
        self._recaps()
        spent = {
            chain: compute_program_dashboard_insights(
                self.tenant.id, START, END, chains=[chain]
            )["funnel"]["brand_spend"]
            for chain in ("Target", "Total Wine")
        }
        assert spent == {"Target": None, "Total Wine": 200.0}

    def _recaps(self):
        request = em.Request.objects.create(
            name="Retail Tour",
            address="1 Main St",
            tenant=self.tenant,
            created_by=self.sys,
            status=self.create_request_status(
                name="Approved", tenant=self.tenant, slug="approved"
            ),
            request_type=self.create_request_type(name="Retail", tenant=self.tenant),
        )
        when = timezone.make_aware(datetime.combine(DAY, time(15)))
        for store, sold, quote in (
            ("Target #10", 4, "I would buy this peach one again."),
            ("Super Target", 5, "The peach is the best one here."),
            ("Target Liquor", 9, "This was far too sweet for me."),
            ("Total Wine #903", 6, "I love the bubbles in this one."),
        ):
            event = self.create_event(
                name="Demo", tenant=self.tenant, date=when, start_time=when
            )
            em.Event.objects.filter(pk=event.pk).update(
                request=request,
                retailer=em.Retailer.objects.create(
                    name=store, tenant=self.tenant, created_by=self.sys
                ),
            )
            recap = recap_models.Recap.objects.create(
                name="Target Liquor recap",
                event=event,
                approved=True,
                submited_at=when,
                products_sold=sold,
                created_by=self.sys,
                updated_by=self.sys,
            )
            recap_models.ConsumerEngagements.objects.create(
                recap=recap,
                total_consumer=50,
                created_by=self.sys,
                updated_by=self.sys,
            )
            recap_models.ConsumerFeedback.objects.create(
                recap=recap, quotes=quote, created_by=self.sys, updated_by=self.sys
            )

    def test_a_deck_from_recaps_is_the_chains_own(self):
        self._recaps()
        rollup = build_native_recap_buyer_rollup(
            self.tenant.id, period_start=START, period_end=END, retailer_filter="target"
        )
        everything = build_native_recap_buyer_rollup(
            self.tenant.id, period_start=START, period_end=END
        )
        whole = {
            r["retailerBanner"]: (r["visits"], r["repObservedUnits"])
            for r in everything["retailerBreakdown"]
        }
        assert set(whole) == {"Target", "Target Liquor", "Total Wine & More"}
        assert whole["Target"] == (2, 9)
        # The filter returns exactly what the chain's own row counted.
        assert (rollup["totalVisits"], rollup["repObservedUnits"]) == whole["Target"]
        assert [r["retailerBanner"] for r in rollup["retailerBreakdown"]] == ["Target"]

    def test_a_deck_never_quotes_another_chains_shoppers(self):
        self._recaps()
        voice = str(
            build_pitch_shopper_voice(
                self.tenant.id,
                period_start=START,
                period_end=END,
                retailer_filter="Target",
            )
        )
        assert "peach" in voice
        assert "too sweet" not in voice and "bubbles" not in voice

    def test_shelf_checks_are_the_chains_own(self):
        when = timezone.make_aware(datetime.combine(DAY, time(15)))
        retail = em.EventType.objects.create(
            name="Retail Sampling",
            slug="exact-retail-sampling",
            tenant=self.tenant,
            created_by=self.sys,
        )
        template = recap_models.CustomRecapTemplate.objects.create(
            name="Retail recap",
            event_type=retail,
            tenant=self.tenant,
            created_by=self.sys,
        )
        shelf = recap_models.FileRecapCategory.objects.create(
            name="On Shelf", tenant=self.tenant, created_by=self.sys
        )
        file_type = FileType.objects.create(name="Image", created_by=self.sys)
        for store, answer in (("Target #10", "yes"), ("Target Liquor", "no")):
            event = self.create_event(
                name="Target demo", tenant=self.tenant, date=when, start_time=when
            )
            em.Event.objects.filter(pk=event.pk).update(
                event_type=retail,
                retailer=em.Retailer.objects.create(
                    name=store, tenant=self.tenant, created_by=self.sys
                ),
            )
            recap = recap_models.CustomRecap.objects.create(
                name="Target recap",
                event=event,
                tenant=self.tenant,
                approved=True,
                custom_recap_template=template,
                created_by=self.sys,
            )
            photo = recap_models.CustomRecapFile.objects.create(
                name="shelf.jpg",
                url="recap_files/shelf.jpg",
                custom_recap=recap,
                file_type=file_type,
                file_recap_category=shelf,
                created_by=self.sys,
            )
            recap_models.ShelfReading.objects.create(
                custom_recap_file=photo,
                status="read",
                product_on_shelf=answer,
                price_tag_visible="unclear",
            )
        window: dict[str, Any] = {"period_start": START, "period_end": END}
        both = build_pitch_shelf_compliance(self.tenant.id, **window)
        assert (both["onShelfCount"], both["notFoundCount"]) == (1, 1)
        target = build_pitch_shelf_compliance(
            self.tenant.id, retailer_filter="Target", **window
        )
        assert (target["onShelfCount"], target["notFoundCount"]) == (1, 0)


@pytest.mark.parametrize(
    "retailer,chosen,shown",
    [
        ("Target", "target", True),
        ("Target Liquor", "Target", False),
        ("H-E-B", "HEB", True),
        ("Total Wine & More", "Total Wine", True),
        ("Total Wine Bar", "Total Wine", False),
        ("", "Target", False),
    ],
)
def test_a_deck_photo_is_from_the_chosen_chain(retailer, chosen, shown):
    assert (
        _photo_matches_scope(
            {"retailer": retailer, "store": f"{retailer} #4", "state": "TX"},
            retailer_filter=chosen,
            market_filter="",
            aliases={},
        )
        is shown
    )


@pytest.mark.django_db(transaction=True)
class TestThroughTheSchema(_Seeded):
    def _ask(self, query, **variables) -> dict[str, Any]:
        result = _gql_exec(
            query, user=self.staff, tenant=self.tenant, variables=variables
        )
        assert result.errors is None, result.errors
        assert result.data is not None
        return result.data

    def test_a_store_is_found_by_every_key_it_was_saved_under(self):
        self._seed()
        StoreRecommendationAction.objects.create(
            tenant=self.tenant,
            store_key="totalwine#903",
            store_label="Total Wine #903",
            action_type=StoreRecommendationAction.ACTION_RESTOCK,
            idempotency_key="restock",
            owner=self.staff,
        )
        FinanceException.objects.create(
            tenant=self.tenant,
            canonical_visit=self.typed,
            exception_type=FinanceException.TYPE_MISSING_PROOF,
            explanation="No receipt",
            dedupe_key="one",
        )
        for key in ("totalwine#903", "totalwineandmore#903"):
            data = self._ask(
                """query($k: String) {
                  canonicalVisits(storeKey: $k) { uuid }
                  storeRecommendationActions(storeKey: $k) { storeKey }
                  financeExceptionQueue(storeKey: $k) { exceptions { uuid } }
                }""",
                k=key,
            )
            assert {v["uuid"] for v in data["canonicalVisits"]} == {
                str(self.typed.uuid),
                str(self.again.uuid),
            }, key
            assert len(data["storeRecommendationActions"]) == 1, key
            assert len(data["financeExceptionQueue"]["exceptions"]) == 1, key

    def test_the_sales_page_shows_one_chain(self):
        self._seed()
        query = """query($c: [String!]) {
          retailerPosDashboard(
            periodStart: "2026-11-01", periodEnd: "2026-11-30", chains: $c
          ) { registerUnits unmatchedRows { rawRetailer } halo { matchedStores } }
        }"""
        for chosen, units, unmatched in (
            ("Total Wine", 40, ["Total Wine"]),
            ("Total Wine Bar", 90, ["Total Wine Bar"]),
        ):
            page = self._ask(query, c=[chosen])["retailerPosDashboard"]
            assert page["registerUnits"] == units
            assert [r["rawRetailer"] for r in page["unmatchedRows"]] == unmatched
            assert page["halo"]["matchedStores"] == 1
