"""Doors are physical stores, and approved recaps reach the visit reports."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime
from decimal import Decimal

import pytest
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from recaps import models as recap_models
from recaps.consumer_breakdown import store_name, summarize_consumers


def _row(consumers, store, door="", where="", **kw):
    return {
        "consumers": consumers, "day": date(2026, 12, 1), "store": store,
        "state": "", "event": None, "door": door, "where": where, **kw,
    }


def test_branches_rank_apart_and_still_roll_up_to_the_chain():
    out = summarize_consumers([
        _row(40, "Total Wine & More", "place:s1", "Omaha, NE", place_key="s1"),
        _row(10, "Total Wine & More", "place:s1", "Omaha, NE", place_key="s1"),
        _row(30, "Total Wine & More", "place:s2", "Orlando, FL", place_key="s2"),
    ])
    assert [(r["label"], r["consumers"], r["store_key"]) for r in out["by_store"]] == [
        ("Total Wine & More — Omaha, NE", 50, "s1"),
        ("Total Wine & More — Orlando, FL", 30, "s2"),
    ]
    assert out["store_count"] == 2
    assert [(r["label"], r["consumers"]) for r in out["by_retailer"]] == [
        ("Total Wine & More", 80)
    ]
    for split in ("by_store", "by_retailer"):
        assert sum(r["consumers"] for r in out[split]) == out["total"]


def test_one_store_with_two_spellings_is_one_door():
    out = summarize_consumers([
        _row(5, "Total Vine", "place:s1", "Omaha, NE"),
        _row(5, "Total Wine", "place:s1", "Omaha, NE"),
        _row(5, "Total Wine", "place:s1", "Omaha, NE"),
    ])
    assert [r["label"] for r in out["by_store"]] == ["Total Wine — Omaha, NE"]


def test_the_order_of_the_recaps_never_picks_the_spelling():
    names = ("HEB 614", "H-E-B #614", "heb #614")
    for order in (names, names[::-1]):
        assert store_name(Counter(order)) == "H-E-B #614"
    # Another store's name, or a slip, still loses to the one used most.
    assert store_name(Counter({"HEB #614": 1, "Total Vine": 1, "Total Wine": 2})) == (
        "Total Wine"
    )


@pytest.mark.django_db(transaction=True)
class TestDoorsAndVisits(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Doors Brand")
        self.et = event_models.EventType.objects.create(
            name="Retail Sampling", slug="doors-retail", tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Doors Retail", event_type=self.et, tenant=self.tenant,
            created_by=self.sys,
        )
        num = recap_models.CustomRecapFieldType.objects.create(
            name="Number", created_by=self.sys
        )
        section = recap_models.RecapSection.objects.create(
            name="Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.sampled, self.sold = (
            recap_models.CustomField.objects.create(
                name=name, custom_recap_template=self.template,
                custom_field_type=num, recap_section=section, created_by=self.sys,
            )
            for name in ("Total number of consumers sampled", "Total units sold")
        )
        self.chain = event_models.Retailer.objects.create(
            name="Total Wine & More", tenant=self.tenant, created_by=self.sys
        )
        self.omaha = self._demo(3, "3411 Oak View Dr, Omaha, NE 68144", 40, 10)
        self._demo(4, "3411 Oak View Dr, Omaha, NE 68144", 20, 5)
        self._demo(5, "4625 Millenia Plaza Way, Orlando, FL 32839", 30, 6)

    def _demo(self, day, address, sampled, sold, **recap_values):
        when = timezone.make_aware(datetime(2026, 12, day, 18))
        event = event_models.Event.objects.create(
            name=f"Demo {day}", tenant=self.tenant, address=address, date=when,
            start_time=when, event_type=self.et, retailer=self.chain,
            created_by=self.sys, updated_by=self.sys,
        )
        recap = recap_models.CustomRecap.objects.create(
            name="r", approved=True, submitted_at=when, event=event,
            tenant=self.tenant, custom_recap_template=self.template,
            created_by=self.sys, **recap_values,
        )
        for field, value in ((self.sampled, sampled), (self.sold, sold)):
            if value is None:
                continue
            recap_models.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=field, value=str(value),
                created_by=self.sys,
            )
        return event

    def _access(self):
        from pilot.permissions import resolve_workspace_access
        from tenants.models import Role
        from tenants.tests.base import ensure_role

        admin = self.create_user(
            username="ops@ignite.test", email="ops@ignite.test",
            role=ensure_role("Spark Admin", slug=Role.SPARK_ADMIN_SLUG),
            password="password123",
        )
        return resolve_workspace_access(admin, tenant=self.tenant)

    def test_two_branches_are_two_doors(self):
        from recaps.tenant_overview import tenant_channel_split

        split = tenant_channel_split(self.tenant.id, date(2026, 12, 1), date(2026, 12, 31))
        assert split["store_recaps"] if "store_recaps" in split else True
        assert split["store_doors_hit"] == 2
        assert split["retail_doors_hit"] == 2

    def test_both_store_rankings_spell_a_store_one_way(self):
        """Whatever each recap called it, and whichever list it is in."""
        from recaps.consumer_breakdown import tenant_consumer_breakdown
        from recaps.field_efficiency import tenant_field_efficiency

        def named(name):
            return event_models.Retailer.objects.create(
                name=name, tenant=self.tenant, created_by=self.sys
            )

        address = "1000 E 41st St, Austin, TX 78751"
        heb, numbered = named("H-E-B"), named("HEB 614")
        self._demo(6, address, 90, 1, retailer=numbered)
        self._demo(7, address, 80, 1, retailer=numbered)
        # No sampled count was written down: only the units list ranks these.
        for day in (8, 9, 10):
            self._demo(day, address, None, 30, retailer=heb, store_number="614")

        window = (self.tenant.id, date(2026, 12, 1), date(2026, 12, 31))
        sampled = tenant_consumer_breakdown(*window)["by_store"][0]
        sold = tenant_field_efficiency(*window)["top_stores"][0]
        assert (sampled["consumers"], sold["sold"]) == (170, 92)
        assert sampled["label"] == sold["label"] == "H-E-B #614 — Austin, TX"

    def test_buyer_report_counts_every_recapped_demo_once(self):
        from pilot.actions import build_weekly_buyer_store_report
        from pilot.models import CanonicalVisit
        from pilot.workspaces import ensure_canonical_visit_for_event

        # A receipt made this one; it is still "scheduled" with no units.
        ensure_canonical_visit_for_event(self.omaha)
        report = build_weekly_buyer_store_report(
            self._access(), period_start=date(2026, 12, 1), period_end=date(2026, 12, 31)
        )
        rows = report["rows"]
        assert sum(r["visit_count"] for r in rows) == 3
        assert sum(r["rep_observed_units"] for r in rows) == 21
        assert sum(r["samples_distributed"] for r in rows) == 90
        # Reading a report writes nothing.
        assert CanonicalVisit.objects.filter(tenant=self.tenant).count() == 1

    def test_a_cancelled_or_excluded_visit_is_not_added_back(self):
        from pilot.actions import build_weekly_buyer_store_report
        from pilot.models import CanonicalVisit
        from pilot.workspaces import ensure_canonical_visit_for_event

        visit = ensure_canonical_visit_for_event(self.omaha)
        visit.status = CanonicalVisit.STATUS_CANCELLED
        visit.save(update_fields=["status"])
        report = build_weekly_buyer_store_report(
            self._access(), period_start=date(2026, 12, 1), period_end=date(2026, 12, 31)
        )
        assert sum(r["visit_count"] for r in report["rows"]) == 2

    def test_roi_uses_recap_units_and_waits_for_every_demo_fee(self):
        from brand_insights.roi_pacing import compute_roi_leaderboard
        from pilot.models import BrandCostLine, CanonicalVisit
        from pilot.workspaces import ensure_canonical_visit_for_event

        costed = ensure_canonical_visit_for_event(self.omaha)
        CanonicalVisit.objects.filter(pk=costed.pk).update(
            cached_supported_cost=Decimal("50.00"), cached_cost_incomplete=False
        )
        for ev in event_models.Event.objects.filter(tenant=self.tenant).exclude(
            pk=self.omaha.pk
        ):
            ensure_canonical_visit_for_event(ev)
        access = self._access()

        def rows():
            return compute_roi_leaderboard(
                access, month=date(2026, 12, 1), today=date(2026, 12, 21)
            )

        # No demo fees on file yet: units still count, the rate is held back.
        held = rows()
        assert len(held) == 1
        assert held[0].units == 21
        assert held[0].units_per_dollar is None

        for visit in CanonicalVisit.objects.filter(tenant=self.tenant):
            BrandCostLine.objects.create(
                tenant=self.tenant, canonical_visit=visit,
                category=BrandCostLine.CAT_DEMO_FEE, amount=Decimal("50.00"),
                settlement_status=BrandCostLine.SETTLEMENT_INVOICED,
                evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
            )
        shown = rows()
        assert shown[0].units == 21
        # Every demo now has its $50 fee: 21 units over $150.
        assert shown[0].units_per_dollar == Decimal("0.14")
