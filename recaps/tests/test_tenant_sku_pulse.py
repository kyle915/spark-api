"""Program pulse SKU rollup: approved structured samples only."""

from datetime import datetime, timedelta

import pytest
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.tenant_overview import tenant_sku_pulse


@pytest.mark.django_db(transaction=True)
class TestTenantSkuPulse(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Torch SKU Co")
        self.location = self.create_location(
            name="HQ", code="HQ", zip_code="94105", tenant=self.tenant
        )
        self.client_row = self.create_client(
            name="Brand", email="brand@example.com", tenant=self.tenant
        )
        self.distributor = self.create_distributor(
            name="Distro",
            email="distro@example.com",
            location=self.location,
            tenant=self.tenant,
        )
        self.retailer = self.create_retailer(
            name="Total Wine",
            address="1 Main",
            store_contact="mgr",
            location=self.location,
            tenant=self.tenant,
        )
        self.status = self.create_request_status(
            name="Scheduled", tenant=self.tenant, create_event=True
        )
        self.retail_type = self.create_request_type(
            "Retail Sampling", self.tenant
        )
        event_type = event_models.EventType.objects.create(
            name="et torch sku",
            slug="et-torch-sku",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Torch Retail",
            event_type=event_type,
            tenant=self.tenant,
            product_samples=True,
            created_by=self.sys,
        )
        self.product_type = event_models.ProductType.objects.create(
            name="5MG",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.cola = event_models.Product.objects.create(
            name="Berry Blast",
            product_type=self.product_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.lemon = event_models.Product.objects.create(
            name="Lemon Lime",
            product_type=self.product_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.today = timezone.localdate()
        self.start = self.today - timedelta(days=29)
        self.end = self.today

    def _custom_recap(self, *, approved: bool = True):
        when = timezone.make_aware(
            datetime(self.today.year, self.today.month, self.today.day, 12, 0)
        )
        req = self.create_request(
            name="req retail",
            date=when,
            address="1 Main",
            client=self.client_row,
            distributor=self.distributor,
            retailer=self.retailer,
            request_type=self.retail_type,
            tenant=self.tenant,
            status=self.status,
        )
        event = req.event_set.first() or self.create_event(
            name="ev retail", tenant=self.tenant
        )
        if event.request_id != req.id:
            event.request = req
            event.save(update_fields=["request"])
        event_models.Event.objects.filter(id=event.id).update(date=when)
        return recap_models.CustomRecap.objects.create(
            name="recap retail",
            approved=approved,
            event=event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            total_engagements=0,
            created_by=self.sys,
        )

    def test_sums_approved_structured_samples_by_catalog_sku(self):
        r1 = self._custom_recap(approved=True)
        r2 = self._custom_recap(approved=True)
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=r1,
            product=self.cola,
            quantity=40,
            created_by=self.sys,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=r1,
            product=self.lemon,
            quantity=10,
            created_by=self.sys,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=r2,
            product=self.cola,
            quantity=20,
            created_by=self.sys,
        )

        data = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert data["mode"] == "quantity"
        assert data["total_samples"] == 70
        assert data["items"][0] == {
            "product": "5MG — Berry Blast",
            "samples": 60,
        }
        assert data["items"][1] == {
            "product": "5MG — Lemon Lime",
            "samples": 10,
        }

    def test_excludes_unapproved_recaps(self):
        draft = self._custom_recap(approved=False)
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=draft,
            product=self.cola,
            quantity=99,
            created_by=self.sys,
        )
        data = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert data["mode"] == "none"
        assert data["items"] == []
        assert data["total_samples"] == 0

    def test_none_when_no_structured_samples(self):
        self._custom_recap(approved=True)
        data = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert data == {
            "mode": "none",
            "items": [],
            "total_samples": 0,
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
        }

    def test_excludes_nonactive_placeholders_and_smart_cases_legacy_skus_across_reports(self):
        from recaps.comment_insights import product_lines
        from recaps.explain_facts import product_facts

        retired_type = event_models.ProductType.objects.create(
            name="Nonactive",
            tenant=self.tenant,
            created_by=self.sys,
        )
        nonactive = event_models.Product.objects.create(
            name="Nonactive",
            product_type=self.product_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        shouting = event_models.Product.objects.create(
            name="TORCH STRAWBERRY LEMONADE 10G",
            product_type=retired_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        shouting_typed = event_models.Product.objects.create(
            name="TORCH WATERMELON 10MG",
            product_type=self.product_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        r1 = self._custom_recap(approved=True)
        for prod, qty in (
            (nonactive, 300),
            (shouting, 85),
            (shouting_typed, 45),
            (self.cola, 20),
        ):
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r1,
                product=prod,
                quantity=qty,
                created_by=self.sys,
            )

        data = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert data["mode"] == "quantity"
        # "Nonactive" (300) is excluded from both items and total_samples.
        assert data["total_samples"] == 85 + 45 + 20
        assert data["items"] == [
            {"product": "Strawberry Lemonade 10g", "samples": 85},
            {"product": "5MG — Watermelon 10mg", "samples": 45},
            {"product": "5MG — Berry Blast", "samples": 20},
        ]

        facts = product_facts(self.tenant.id, self.start, self.end)
        assert [f["label"] for f in facts] == [
            "Strawberry Lemonade 10g",
            "5MG — Watermelon 10mg",
            "5MG — Berry Blast",
        ]

        lines = product_lines(self.tenant.id, self.start, self.end)
        line_products = {row["product"] for row in lines}
        assert "Nonactive" not in line_products
        assert line_products == {
            "Strawberry Lemonade 10g",
            "Watermelon 10mg",
            "Berry Blast",
        }

    def test_versioned_report_cache_hits_and_invalidates_on_recap_or_sample_change(self):
        from django.core.cache import cache
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from recaps.sku_scorecard import _compute_scorecard_sync

        cache.clear()
        r1 = self._custom_recap(approved=True)
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=r1,
            product=self.cola,
            quantity=30,
            created_by=self.sys,
        )
        num_ft = recap_models.CustomRecapFieldType.objects.create(
            name="Number", created_by=self.sys
        )
        sec = recap_models.RecapSection.objects.create(
            name="KPIs", tenant=self.tenant, created_by=self.sys
        )
        cf_sampled = recap_models.CustomField.objects.create(
            name="Total consumers sampled",
            custom_recap_template=self.template,
            custom_field_type=num_ft,
            recap_section=sec,
            created_by=self.sys,
        )
        cf_sold = recap_models.CustomField.objects.create(
            name="Units sold: Berry Blast",
            custom_recap_template=self.template,
            custom_field_type=num_ft,
            recap_section=sec,
            created_by=self.sys,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=r1, custom_field=cf_sampled, value="30", created_by=self.sys
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=r1, custom_field=cf_sold, value="9", created_by=self.sys
        )

        with CaptureQueriesContext(connection) as q_first:
            first_sc = _compute_scorecard_sync(
                tenant_id=self.tenant.id,
                tenant_name=self.tenant.name,
                start_d=self.start,
                end_d=self.end,
                states=None,
                chains=None,
                product_ids=None,
                limit=24,
            )
        assert first_sc.total_samples == 30
        assert first_sc.total_units_sold == 9

        # Exactly 1 CustomFieldValue SELECT, and zero Postgres regex (~*) JOIN scans.
        cfv_queries = [
            q["sql"]
            for q in q_first.captured_queries
            if "recaps_customfieldvalue" in q["sql"].lower()
        ]
        assert len(cfv_queries) == 1
        assert "~*" not in cfv_queries[0]

        # Second identical call hits the versioned cache (1 stamp query, 0 CustomFieldValue queries).
        with CaptureQueriesContext(connection) as q_cached:
            cached_sc = _compute_scorecard_sync(
                tenant_id=self.tenant.id,
                tenant_name=self.tenant.name,
                start_d=self.start,
                end_d=self.end,
                states=None,
                chains=None,
                product_ids=None,
                limit=24,
            )
        assert cached_sc.total_samples == 30
        assert not any(
            "recaps_customfieldvalue" in q["sql"].lower()
            for q in q_cached.captured_queries
        )

        # Adding a new sample row fires post_save invalidation so both SKU Pulse
        # and SKU Scorecard reflect the updated 55 samples immediately.
        pulse_before = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert pulse_before["total_samples"] == 30

        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=r1,
            product=self.lemon,
            quantity=25,
            created_by=self.sys,
        )
        pulse_after = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert pulse_after["total_samples"] == 55

        # Bulk .update(approved=False) (bypassing post_save) also invalidates via DB stamp.
        recap_models.CustomRecap.objects.filter(id=r1.id).update(approved=False)
        pulse_unapproved = tenant_sku_pulse(self.tenant.id, start=self.start, end=self.end)
        assert pulse_unapproved["total_samples"] == 0


