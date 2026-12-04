"""First-class SKU archive toggle: Products GraphQL, BA Check-In pickers, and historical recap attribution."""

from __future__ import annotations

from datetime import date, datetime
from django.utils import timezone
import pytest
from strawberry.relay import to_base64

from ambassadors import checkin_web
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from events.event_confirmations import catalog_product_options
from recaps import models as recap_models
from recaps.products_sampled import resolve_products_sampled_options
from recaps.sku_scorecard import _compute_scorecard_sync


SET_ARCHIVED_M = """
mutation SetArchived($input: SetProductArchivedInput!) {
  setProductArchived(input: $input) {
    success
    message
    product {
      id
      name
      isArchived
      archivedAt
    }
  }
}
"""

PRODUCTS_Q = """
query ListProducts($filters: ProductFiltersInput) {
  products(first: 50, filters: $filters) {
    totalCount
    edges {
      node {
        id
        name
        isArchived
        archivedAt
      }
    }
  }
}
"""

PUBLIC_PRODUCTS_Q = """
query PublicListProducts($slug: String!, $filters: ProductFiltersInput) {
  publicProducts(requestUrlName: $slug, first: 50, filters: $filters) {
    totalCount
    edges {
      node {
        name
        isArchived
      }
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestProductArchiveFlow(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Archive Beverage Co")
        self.tenant.request_url_name = "archive-beverage-co"
        self.tenant.save(update_fields=["request_url_name"])

        self.other_tenant = self.create_tenant(name="Other Brand Co")

        self.client_user = self.create_user(
            username="ops@archivebev.com",
            email="ops@archivebev.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.client_user, tenant=self.tenant)

        self.other_client = self.create_user(
            username="ops@otherbrand.com",
            email="ops@otherbrand.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.other_client, tenant=self.other_tenant)

        self.ptype = event_models.ProductType.objects.create(
            tenant=self.tenant,
            name="Sparkling",
            created_by=self.system_user,
        )
        self.active_sku = event_models.Product.objects.create(
            tenant=self.tenant,
            product_type=self.ptype,
            name="Crisp Grapefruit",
            created_by=self.system_user,
        )
        self.seasonal_sku = event_models.Product.objects.create(
            tenant=self.tenant,
            product_type=self.ptype,
            name="Summer Peach",
            created_by=self.system_user,
        )

    @pytest.mark.asyncio
    async def test_archive_toggle_filters_products_and_public_pickers_and_blocks_idor(
        self,
    ):
        tenant_gid = to_base64("Tenant", self.tenant.id)
        seasonal_gid = to_base64("Product", self.seasonal_sku.id)

        # Cross-tenant client cannot archive our SKU.
        idor_res = await self._execute_mutation(
            SET_ARCHIVED_M,
            {"input": {"id": seasonal_gid, "archived": True}},
            user=self.other_client,
        )
        assert idor_res.errors is None
        assert idor_res.data["setProductArchived"]["success"] is False

        # Brand member archives Summer Peach.
        res = await self._execute_mutation(
            SET_ARCHIVED_M,
            {"input": {"id": seasonal_gid, "archived": True}},
            user=self.client_user,
        )
        assert res.errors is None, res.errors
        payload = res.data["setProductArchived"]
        assert payload["success"] is True
        assert payload["product"]["isArchived"] is True
        assert payload["product"]["archivedAt"] is not None

        # Default products() picker returns ONLY active SKUs.
        default_res = await self._execute_mutation(
            PRODUCTS_Q,
            {"filters": {"tenantId": tenant_gid}},
            user=self.client_user,
        )
        assert default_res.errors is None, default_res.errors
        default_names = [
            e["node"]["name"] for e in default_res.data["products"]["edges"]
        ]
        assert default_names == ["Crisp Grapefruit"]

        # Archived filter returns ONLY archived SKUs.
        archived_res = await self._execute_mutation(
            PRODUCTS_Q,
            {"filters": {"tenantId": tenant_gid, "isArchived": True}},
            user=self.client_user,
        )
        assert archived_res.errors is None, archived_res.errors
        archived_names = [
            e["node"]["name"] for e in archived_res.data["products"]["edges"]
        ]
        assert archived_names == ["Summer Peach"]

        # includeArchived returns both Active and Archived SKUs.
        all_res = await self._execute_mutation(
            PRODUCTS_Q,
            {"filters": {"tenantId": tenant_gid, "includeArchived": True}},
            user=self.client_user,
        )
        assert all_res.errors is None, all_res.errors
        all_names = sorted(
            e["node"]["name"] for e in all_res.data["products"]["edges"]
        )
        assert all_names == ["Crisp Grapefruit", "Summer Peach"]

        # Public express form query NEVER exposes archived SKUs even if includeArchived is passed.
        pub_res = await self._execute_mutation(
            PUBLIC_PRODUCTS_Q,
            {
                "slug": "archive-beverage-co",
                "filters": {"includeArchived": True},
            },
            user=self.client_user,
        )
        assert pub_res.errors is None, pub_res.errors
        pub_names = [
            e["node"]["name"] for e in pub_res.data["publicProducts"]["edges"]
        ]
        assert pub_names == ["Crisp Grapefruit"]

        # Restore brings Summer Peach back into active pickers and clears archivedAt.
        restore_res = await self._execute_mutation(
            SET_ARCHIVED_M,
            {"input": {"id": seasonal_gid, "archived": False}},
            user=self.client_user,
        )
        assert restore_res.errors is None, restore_res.errors
        restored = restore_res.data["setProductArchived"]
        assert restored["success"] is True
        assert restored["product"]["isArchived"] is False
        assert restored["product"]["archivedAt"] is None

    def test_ba_checkin_hides_archived_skus_while_historical_recap_attribution_stays_intact(
        self,
    ):
        etype = self.create_event_type(name="Retail Demo", tenant=self.tenant)
        tpl = recap_models.CustomRecapTemplate.objects.create(
            tenant=self.tenant,
            name="Retail Demo Template",
            event_type=etype,
            product_samples=True,
            created_by=self.system_user,
        )
        multi = recap_models.CustomRecapFieldType.objects.create(
            name="multiselect", created_by=self.system_user
        )
        num = recap_models.CustomRecapFieldType.objects.create(
            name="number", created_by=self.system_user
        )
        sec = recap_models.RecapSection.objects.create(
            tenant=self.tenant,
            name="Products & Sales",
            order=1,
            created_by=self.system_user,
        )
        recap_models.CustomField.objects.create(
            custom_recap_template=tpl,
            recap_section=sec,
            name="Products Sampled",
            custom_field_type=multi,
            options=[
                "Sparkling — Crisp Grapefruit",
                "Sparkling — Summer Peach",
            ],
            order=1,
            created_by=self.system_user,
        )
        f_sold_peach = recap_models.CustomField.objects.create(
            custom_recap_template=tpl,
            recap_section=sec,
            name="Units sold: Summer Peach",
            custom_field_type=num,
            order=2,
            created_by=self.system_user,
        )

        # Historical approved recap recorded Summer Peach before it was archived.
        july_dt = timezone.make_aware(datetime(2026, 7, 18, 14, 0))
        past_event = event_models.Event.objects.create(
            name="July Store Demo",
            tenant=self.tenant,
            event_type=etype,
            date=july_dt,
            address="100 Lamar Blvd, Austin, TX 78701",
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        past_recap = recap_models.CustomRecap.objects.create(
            name="July Store Recap",
            tenant=self.tenant,
            event=past_event,
            custom_recap_template=tpl,
            approved=True,
            submitted_at=july_dt,
            created_by=self.system_user,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=past_recap,
            product=self.seasonal_sku,
            quantity=64,
            created_by=self.system_user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=past_recap,
            custom_field=f_sold_peach,
            value="22",
            created_by=self.system_user,
        )

        # Now archive Summer Peach in October.
        self.seasonal_sku.is_archived = True
        self.seasonal_sku.archived_at = timezone.now()
        self.seasonal_sku.save(update_fields=["is_archived", "archived_at"])

        # 1) BA Check-In template & Products Sampled pills hide Summer Peach.
        new_event = event_models.Event.objects.create(
            name="October Walk-up Demo",
            tenant=self.tenant,
            event_type=etype,
            date=timezone.make_aware(datetime(2026, 10, 10, 14, 0)),
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        serialized = checkin_web.serialize_template(new_event)
        assert serialized is not None
        assert [p["name"] for p in serialized["products"]] == ["Crisp Grapefruit"]
        pills_field = next(
            f
            for s in serialized["sections"]
            for f in s["fields"]
            if f["name"] == "Products Sampled"
        )
        assert pills_field["options"] == ["Sparkling — Crisp Grapefruit"]
        assert catalog_product_options(self.tenant) == [
            "Sparkling — Crisp Grapefruit"
        ]

        # 2) Historical recap attribution in SKU Scorecard STILL credits Summer Peach!
        scorecard = _compute_scorecard_sync(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            start_d=date(2026, 7, 1),
            end_d=date(2026, 7, 31),
            states=None,
            chains=None,
            product_ids=None,
            limit=20,
        )
        by_name = {item.product_name: item for item in scorecard.items}
        assert "Summer Peach" in by_name
        assert by_name["Summer Peach"].samples_count == 64
        assert by_name["Summer Peach"].units_sold == 22

        # 3) If ALL catalog SKUs are archived, Products Sampled returns [] rather than resurrecting stale stored labels.
        self.active_sku.is_archived = True
        self.active_sku.save(update_fields=["is_archived"])
        assert (
            resolve_products_sampled_options(
                field_name="Products Sampled",
                tenant=self.tenant,
                stored=["Sparkling — Stale Frozen Label"],
            )
            == []
        )
