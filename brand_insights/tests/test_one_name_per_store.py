"""A store typed two ways is one store in what is saved about it.

Insights: a week run before and after two spellings became one name must not
save a finding twice, and one staff hid must stay hidden. ROI and the buyer
report: visits saved as "Total Wine" meet sales saved as "Total Wine & More".
Nothing saved is rewritten.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from brand_insights.facts import SavedKeys
from brand_insights.models import BrandInsight
from brand_insights.roi_pacing import compute_roi_leaderboard
from brand_insights.service import generate_for_tenant
from events import models as em
from events.retailer_aliases import alias_key
from pilot.actions import (
    build_store_evidence_batch,
    build_weekly_buyer_store_report,
    create_store_recommendation_action,
)
from pilot.models import (
    CanonicalVisit,
    RetailerSalesImport,
    RetailerSalesRow,
    StoreRecommendationAction,
)
from pilot.permissions import resolve_workspace_access
from pilot.pos import build_retailer_pos_measurement
from recaps import models as recap_models

TODAY = date(2026, 11, 18)  # a Wednesday


@contextmanager
def _names_as_typed():
    """Reports as they were before spellings and Total Wine became one name."""
    with (
        patch("recaps.chain_names.total_wine_name", return_value=""),
        patch(
            "events.retailer_aliases._spellings_for",
            side_effect=lambda ids: {t: {} for t in ids},
        ),
    ):
        yield


@pytest.mark.parametrize(
    "before,after",
    [
        (
            ("store:totalwine#903", "Total Wine #903"),
            ("store:totalwineandmore#903", "Total Wine & More #903"),
        ),
        (
            ("chain:totalwines", "Total Wines"),
            ("chain:totalwineandmore", "Total Wine & More"),
        ),
        # Built from the label when no store is known.
        (
            ("store:total-wine", "Total Wine"),
            ("store:total-wine-more", "Total Wine & More"),
        ),
        (("store:heb", "HEB"), ("store:h-e-b", "H-E-B")),
    ],
)
def test_a_finding_is_known_by_either_key(before, after):
    scope = SavedKeys({}).scope
    assert scope(*before) == scope(*after)


@pytest.mark.parametrize(
    "one,other",
    [
        (
            ("store:totalwine#903", "Total Wine #903"),
            ("store:totalwine#904", "Total Wine #904"),
        ),
        (
            ("store:totalwinebar@1 a st", "Total Wine Bar"),
            ("store:totalwine@1 a st", "Total Wine"),
        ),
        (("chain:giant", "Giant"), ("chain:gianteagle", "Giant Eagle")),
        (("store:s12", "Total Wine"), ("store:s13", "Total Wine")),
        (("market:tx", ""), ("market:ca", "")),
    ],
)
def test_different_stores_keep_different_keys(one, other):
    scope = SavedKeys({}).scope
    assert scope(*one) != scope(*other)


class _Base(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        settings.OPENAI_API_KEY = ""
        settings.BRAND_INSIGHTS_AUTO_PUBLISH_RECOMMENDATIONS = False
        self.roles = self.setup_default_roles()
        self.staff = self.create_user(
            username="one-name-staff",
            email="one-name-staff@test.com",
            role=self.roles["spark_admin"],
        )
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="One Name Brand")
        self.access = resolve_workspace_access(self.staff, tenant=self.tenant)


@pytest.mark.django_db
class TestInsightsAreSavedOnce(_Base):
    def _recap(self, store, days_ago, consumers, sold):
        when = timezone.make_aware(
            datetime.combine(TODAY - timedelta(days=days_ago), time(15))
        )
        event = self.create_event(
            name="Demo", tenant=self.tenant, date=when, start_time=when
        )
        retailer = em.Retailer.objects.create(
            name=store, tenant=self.tenant, created_by=self.sys
        )
        em.Event.objects.filter(pk=event.pk).update(
            retailer=retailer, request=self.request
        )
        recap = recap_models.Recap.objects.create(
            name="recap",
            event=event,
            approved=True,
            submited_at=when,
            products_sold=sold,
            created_by=self.sys,
            updated_by=self.sys,
        )
        recap_models.ConsumerEngagements.objects.create(
            recap=recap,
            total_consumer=consumers,
            created_by=self.sys,
            updated_by=self.sys,
        )

    def _seed(self):
        self.request = em.Request.objects.create(
            name="Retail Tour",
            address="1 Main St",
            tenant=self.tenant,
            created_by=self.sys,
            status=self.create_request_status(
                name="Approved", tenant=self.tenant, slug="approved"
            ),
            request_type=self.create_request_type(name="Retail", tenant=self.tenant),
        )
        for ago in (5, 20, 40):
            self._recap("Total Wine #903", ago, 50, 20)
        for ago in (6, 21):
            self._recap("Total Wines #904", ago, 50, 19)
        for ago in (8, 30):
            self._recap("TotalWine #500", ago, 150, 3)
        for i in range(8):
            self._recap(f"Target #{100 + i}", 10 + i, 50, 6)

    def _saved(self):
        return {
            r.pk: (r.scope_key, r.status)
            for r in BrandInsight.objects.filter(tenant=self.tenant).order_by("pk")
        }

    def test_a_week_run_before_and_after_saves_each_finding_once(self):
        self._seed()
        with _names_as_typed():
            generate_for_tenant(self.tenant.pk, TODAY, use_model=False)
        rows = {r.scope_key: r for r in BrandInsight.objects.filter(tenant=self.tenant)}
        assert {
            "store:totalwine#903",
            "store:totalwines#904",
            "store:totalwine#500",
        } <= set(rows)
        for key, status in (
            ("store:totalwine#903", BrandInsight.STATUS_HIDDEN),
            ("store:totalwines#904", BrandInsight.STATUS_PUBLISHED),
        ):
            BrandInsight.objects.filter(pk=rows[key].pk).update(status=status)
        before = self._saved()

        generate_for_tenant(self.tenant.pk, TODAY, use_model=False)
        # Same rows, same keys: the hidden one hidden, the draft still a draft.
        assert self._saved() == before
        draft = BrandInsight.objects.get(pk=rows["store:totalwine#500"].pk)
        assert draft.status == BrandInsight.STATUS_DRAFT
        assert draft.subject == "Total Wine & More #500"

        generate_for_tenant(self.tenant.pk, TODAY, use_model=False)
        assert self._saved() == before

    def test_a_new_week_saves_todays_name(self):
        self._seed()
        generate_for_tenant(self.tenant.pk, TODAY, use_model=False)
        subjects = set(
            BrandInsight.objects.filter(tenant=self.tenant).values_list(
                "subject", flat=True
            )
        )
        assert "Total Wine & More #903" in subjects
        assert not any(
            s.startswith(("Total Wine #", "Total Wines", "TotalWine")) for s in subjects
        )


@pytest.mark.django_db
class TestVisitsMeetTheirSales(_Base):
    """Visits typed one way, the retailer's file another."""

    def _visit(self, key, label, chain_key, chain, day, units):
        return CanonicalVisit.objects.create(
            tenant=self.tenant,
            visit_date=day,
            store_key=key,
            store_label=label,
            chain_key=chain_key,
            chain_label=chain,
            market="Tampa",
            state_code="FL",
            status=CanonicalVisit.STATUS_COMPLETED,
            rep_observed_units=units,
            cached_supported_cost=Decimal("100.00"),
            cached_total_cost=Decimal("100.00"),
            cached_cost_incomplete=False,
        )

    def _sale(self, n, key, label, chain_key, units, dollars):
        RetailerSalesRow.objects.create(
            sales_import=self.imp,
            tenant=self.tenant,
            row_number=n,
            store_key=key,
            store_label=label,
            chain_key=chain_key,
            product=self.product,
            week_start=date(2026, 11, 2),
            week_end=date(2026, 11, 8),
            register_units=units,
            sales_dollars=Decimal(dollars),
            match_status=RetailerSalesRow.MATCH_MATCHED,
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
            retailer_banner="Total Wine & More",
            owner=self.staff,
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            filename="pos.csv",
            file_sha256="b" * 64,
            total_rows=3,
            matched_rows=3,
        )
        day = date(2026, 11, 4)
        self._visit(
            "totalwine#903", "Total Wine #903", "totalwine", "Total Wine", day, 5
        )
        self._visit(
            "totalwines#904", "Total Wines #904", "totalwines", "Total Wines", day, 5
        )
        self._visit(
            "totalwinebar#905",
            "Total Wine Bar #905",
            "totalwinebar",
            "Total Wine Bar",
            day,
            5,
        )
        self._sale(
            1,
            "totalwineandmore#903",
            "Total Wine & More #903",
            "totalwineandmore",
            40,
            "400.00",
        )
        self._sale(
            2,
            "totalwineandmore#904",
            "Total Wine & More #904",
            "totalwineandmore",
            30,
            "300.00",
        )
        self._sale(
            3,
            "totalwineandmore#905",
            "Total Wine & More #905",
            "totalwineandmore",
            9,
            "90.00",
        )

    def _stored(self):
        return [
            list(
                m.objects.order_by("pk").values_list(
                    "store_key", "store_label", "chain_key"
                )
            )
            for m in (CanonicalVisit, RetailerSalesRow)
        ]

    def test_roi_counts_a_chains_visits_with_its_sales(self):
        self._seed()
        before = self._stored()
        rows = {
            r.group_label: r
            for r in compute_roi_leaderboard(
                self.access,
                month=date(2026, 11, 1),
                group_by="retailer",
                today=date(2026, 11, 20),
            )
        }
        assert set(rows) == {"Total Wine & More", "Total Wine Bar"}
        # Stores 903 and 904; 905 is another business with the same number.
        assert rows["Total Wine & More"].units == 70
        assert rows["Total Wine & More"].sales_dollars == Decimal("700.00")
        assert rows["Total Wine Bar"].sales_dollars is None
        assert self._stored() == before

    def test_the_store_report_puts_visit_and_sales_on_one_row(self):
        self._seed()
        before = self._stored()
        weeks = {
            w["store_key"]: w
            for w in build_retailer_pos_measurement(
                self.access,
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
            )["store_weeks"]
        }
        week = weeks["totalwineandmore#903"]
        assert (week["demo_count"], week["sku_cells"][0]["register_units"]) == (1, 40)
        assert weeks["totalwinebar#905"]["sku_cells"][0]["register_units"] is None
        # Asking for one store works with the key it was saved under, too.
        for key in ("totalwine#903", "totalwineandmore#903"):
            one = build_retailer_pos_measurement(
                self.access,
                store_key=key,
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
            )["store_weeks"]
            assert [(w["store_key"], w["demo_count"]) for w in one] == [
                ("totalwineandmore#903", 1)
            ]

        report = build_weekly_buyer_store_report(
            self.access, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)
        )
        rows = {r["store_label"]: r for r in report["rows"]}
        assert rows["Total Wine & More #903"]["adjusted_register_units"] == 40
        assert rows["Total Wine & More #903"]["retailer_banner"] == "Total Wine & More"
        assert self._stored() == before

    def test_a_finding_reads_the_visits_and_sales_of_its_store(self):
        self._seed()
        finding = BrandInsight.objects.create(
            tenant=self.tenant,
            kind=BrandInsight.KIND_RECOMMENDATION,
            code="top_store",
            scope_key="store:totalwineandmore#903",
            subject="Total Wine & More #903",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            template="t",
            body="b",
            facts_text="f",
            facts={},
            status=BrandInsight.STATUS_PUBLISHED,
            generated_at=timezone.now(),
        )
        evidence = build_store_evidence_batch(self.access, [finding])[finding.pk]
        assert evidence["visit_count"] == 1
        assert evidence["rep_observed_units"] == 5
        assert evidence["adjusted_register_units"] == 40

        from brand_insights.schema import _brand_item
        from pilot.actions import build_known_stores_map

        action = StoreRecommendationAction(
            tenant=self.tenant,
            store_key="totalwine#903",
            store_label="Total Wine #903",
            action_type=StoreRecommendationAction.ACTION_RESTOCK,
        )
        card = _brand_item(
            finding,
            latest_actions={action.store_key: action},
            known_stores=build_known_stores_map(self.tenant),
        )
        assert card.current_action_type == StoreRecommendationAction.ACTION_RESTOCK

    def test_choosing_a_chain_staff_renamed_still_finds_its_visits_and_sales(self):
        from pilot.costs import build_brand_cost_rollups

        self._seed()
        em.RetailerAlias.objects.create(
            tenant=self.tenant,
            alias_name="Total Wine",
            alias_key=alias_key("Total Wine"),
            canonical_name="TW Superstore",
            kind="chain",
            status="accepted",
            source="rule",
            group_key="tw",
        )
        cache.clear()
        window: dict[str, Any] = {
            "period_start": date(2026, 11, 1),
            "period_end": date(2026, 11, 30),
        }
        for chosen in ("TW Superstore", "Total Wine & More", "total wine"):
            pos = build_retailer_pos_measurement(self.access, chains=[chosen], **window)
            assert {w["store_label"].split(" #")[1] for w in pos["store_weeks"]} == {
                "903",
                "904",
                "905",
            }, chosen
            assert pos["totals"]["register_units"] == 79
            costs = build_brand_cost_rollups(self.access, chains=[chosen], **window)
            assert sorted(c["label"] for c in costs) == [
                "TW Superstore #903",
                "TW Superstore #904",
            ], chosen
        bar = build_brand_cost_rollups(self.access, chains=["Total Wine Bar"], **window)
        assert [c["label"] for c in bar] == ["Total Wine Bar #905"]

    def test_a_store_typed_two_ways_is_one_row_of_cost(self):
        from pilot.costs import build_brand_cost_rollups

        self._seed()
        day = date(2026, 11, 5)
        self._visit(
            "totalwineandmore#903",
            "Total Wine & More #903",
            "totalwineandmore",
            "Total Wine & More",
            day,
            5,
        )
        before = self._stored()
        counts = {
            (c["key"], c["label"]): c["visit_count"]
            for c in build_brand_cost_rollups(self.access, group_by="store")
        }
        assert counts[("totalwineandmore#903", "Total Wine & More #903")] == 2
        assert len(counts) == 3
        assert self._stored() == before

    def test_a_finding_is_acted_on_by_any_key_its_store_goes_by(self):
        self._seed()
        made = []
        for scope, subject in (
            ("store:totalwineandmore#903", "Total Wine & More #903"),
            ("chain:totalwineandmore", "Total Wine & More"),
        ):
            finding = BrandInsight.objects.create(
                tenant=self.tenant,
                kind=BrandInsight.KIND_RECOMMENDATION,
                code="top_store",
                scope_key=scope,
                subject=subject,
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 30),
                template="t",
                body="b",
                facts_text="f",
                facts={},
                status=BrandInsight.STATUS_PUBLISHED,
                generated_at=timezone.now(),
            )
            for key in ("totalwine#903", "totalwineandmore#903"):
                action = create_store_recommendation_action(
                    self.access,
                    finding_id=f"BrandInsight:{finding.pk}",
                    action_type=StoreRecommendationAction.ACTION_RESTOCK,
                    selected_store_key=key,
                    due_date=date(2026, 12, 1),
                )
                assert action.store_key == "totalwine#903"
                made.append(action.pk)
            with pytest.raises(ValueError):
                create_store_recommendation_action(
                    self.access,
                    finding_id=f"BrandInsight:{finding.pk}",
                    action_type=StoreRecommendationAction.ACTION_RESTOCK,
                    selected_store_key="totalwinebar#905",
                    due_date=date(2026, 12, 1),
                )
        # Asked twice, saved once.
        assert made[0] == made[1] and made[2] == made[3]
