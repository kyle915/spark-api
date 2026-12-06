"""End-to-end DB regression tests for Store Playbook & Store Prep Kit."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as _tz

import pytest

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.store_prep_kit import build_store_prep_kit


@pytest.mark.django_db(transaction=True)
class TestStorePlaybookAndPrepKitDB(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Playbook Test Brand")

        now = datetime.now(_tz.utc)
        self.req_type = self.create_request_type(
            name="Retail Sampling", tenant=self.tenant
        )
        self.req_status = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved"
        )
        self.event_type = self.create_event_type(
            name="Retail Sampling", tenant=self.tenant
        )
        self.product_type = event_models.ProductType.objects.create(
            name="12oz Can",
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.product = event_models.Product.objects.create(
            name="Mango 12oz",
            product_type=self.product_type,
            tenant=self.tenant,
            created_by=self.system_user,
        )

        # Prior approved demo at the exact same physical address
        self.prior_request = event_models.Request.objects.create(
            tenant=self.tenant,
            request_type=self.req_type,
            status=self.req_status,
            name="Whole Foods Lamar",
            retailer_name="Whole Foods Lamar",
            address="525 N Lamar Blvd, Austin, TX 78703",
            coordinates=[30.2705, -97.7532],
            date=now - timedelta(days=14),
            created_by=self.system_user,
        )
        self.prior_event = self.create_event(
            name="Whole Foods Lamar",
            tenant=self.tenant,
            address="525 N Lamar Blvd, Austin, TX 78703",
            coordinates=[30.2705, -97.7532],
            request=self.prior_request,
            date=now - timedelta(days=14),
            start_time=now - timedelta(days=14),
            end_time=now - timedelta(days=14) + timedelta(hours=4),
        )

        # Different store in the same tenant — must NOT bleed into this store's playbook
        self.other_event = self.create_event(
            name="Whole Foods Domain",
            tenant=self.tenant,
            address="11920 Domain Dr, Austin, TX 78758",
            coordinates=[30.4021, -97.7253],
            date=now - timedelta(days=10),
            start_time=now - timedelta(days=10),
            end_time=now - timedelta(days=10) + timedelta(hours=4),
        )

        # Upcoming event at the same physical door (with zip/country punctuation variant)
        self.upcoming_event = self.create_event(
            name="Whole Foods Lamar Upcoming",
            tenant=self.tenant,
            address="525 N. Lamar Blvd, Austin, TX 78703, USA",
            coordinates=[30.2705, -97.7532],
            date=now + timedelta(days=2),
            start_time=now + timedelta(days=2),
            end_time=now + timedelta(days=2) + timedelta(hours=4),
        )

        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Retail Template",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.text_field_type = recap_models.CustomRecapFieldType.objects.create(
            name="text",
            created_by=self.system_user,
        )
        self.number_field_type = recap_models.CustomRecapFieldType.objects.create(
            name="number",
            created_by=self.system_user,
        )
        self.section = recap_models.RecapSection.objects.create(
            name="Execution",
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.consumers_field = recap_models.CustomField.objects.create(
            name="Consumers Sampled",
            custom_recap_template=self.template,
            custom_field_type=self.number_field_type,
            recap_section=self.section,
            created_by=self.system_user,
        )
        self.sold_field = recap_models.CustomField.objects.create(
            name="Total Units Sold",
            custom_recap_template=self.template,
            custom_field_type=self.number_field_type,
            recap_section=self.section,
            created_by=self.system_user,
        )
        self.placement_field = recap_models.CustomField.objects.create(
            name="Table Placement",
            custom_recap_template=self.template,
            custom_field_type=self.text_field_type,
            recap_section=self.section,
            created_by=self.system_user,
        )

        self.prior_recap = recap_models.CustomRecap.objects.create(
            name="Prior Lamar Recap",
            tenant=self.tenant,
            event=self.prior_event,
            custom_recap_template=self.template,
            approved=True,
            created_by=self.system_user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=self.prior_recap,
            custom_field=self.consumers_field,
            value="120",
            created_by=self.system_user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=self.prior_recap,
            custom_field=self.sold_field,
            value="28",
            created_by=self.system_user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=self.prior_recap,
            custom_field=self.placement_field,
            value="Near cold box #2 by produce",
            created_by=self.system_user,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=self.prior_recap,
            product=self.product,
            quantity=140,
            created_by=self.system_user,
        )

        # Approved recap at the OTHER store (should be excluded by address matching)
        self.other_recap = recap_models.CustomRecap.objects.create(
            name="Other Store Recap",
            tenant=self.tenant,
            event=self.other_event,
            custom_recap_template=self.template,
            approved=True,
            created_by=self.system_user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=self.other_recap,
            custom_field=self.placement_field,
            value="Near bakery entrance at Domain store",
            created_by=self.system_user,
        )

    def test_build_store_prep_kit_builds_playbook_without_field_error(self, caplog):
        with caplog.at_level(logging.ERROR, logger="recaps.store_prep_kit"):
            kit = build_store_prep_kit(self.upcoming_event)

        assert caplog.records == []
        playbook = kit["storePlaybook"]
        assert playbook is not None
        assert playbook["priorVisits"] == 1
        assert playbook["avgConsumers"] == 120
        assert playbook["avgUnitsSold"] == 28
        assert "Mango 12oz" in playbook["topSkuSummary"]
        assert any("cold box #2" in tip.lower() for tip in playbook["tips"])
        assert all("domain" not in tip.lower() for tip in playbook["tips"])
