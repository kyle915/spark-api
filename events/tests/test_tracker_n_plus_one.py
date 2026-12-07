"""O(1) SQL query-count regression test for TrackerListQuery (activation_plan + co_brands)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from events import models as event_models
from events.tests import fe_documents as fe
from events.tests.base import EventsGraphQLTestCase
from plans.models import ActivationPlan
from products.models import Product, ProductType


TRACKER_WITH_COBRANDS_Q = """
query TrackerWithCoBrands($first: Int, $filters: RequestFilters) {
  requests(first: $first, filters: $filters) {
    totalCount
    edges {
      node {
        id
        uuid
        name
        productNames
        activationPlan {
          uuid
          name
        }
        coBrands {
          tenantPk
          tenantName
          products {
            id
            name
          }
        }
        recapsFiledCount
        eventsCount
      }
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestTrackerListQueryConstantQueries(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Tracker Main Brand")
        self.co_tenant = self.create_tenant(name="Tracker Co Brand")
        self.admin = self.create_user(
            username="tracker-n1-admin",
            email="tracker-n1-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.status = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved", is_default=True
        )
        self.req_type = self.create_request_type(name="Sampling", tenant=self.tenant)
        self.ptype = ProductType.objects.create(
            name="Beverage", tenant=self.tenant, created_by=self.system_user
        )
        self.co_ptype = ProductType.objects.create(
            name="Snack", tenant=self.co_tenant, created_by=self.system_user
        )
        self.main_prod = Product.objects.create(
            name="Main Lime",
            tenant=self.tenant,
            product_type=self.ptype,
            created_by=self.system_user,
        )
        self.co_prod = Product.objects.create(
            name="Partner Chips",
            tenant=self.co_tenant,
            product_type=self.co_ptype,
            created_by=self.system_user,
        )
        self.plan = ActivationPlan.objects.create(
            name="Q4 Push",
            tenant=self.tenant,
            created_by=self.system_user,
        )

    def _seed_request(self, idx: int) -> event_models.Request:
        start = datetime(2026, 11, 1, 12, 0, tzinfo=_tz.utc) + timedelta(days=idx)
        req = event_models.Request.objects.create(
            name=f"Store #{idx}",
            address=f"{100 + idx} Main St, Austin, TX 78701",
            tenant=self.tenant,
            status=self.status,
            request_type=self.req_type,
            activation_plan=self.plan,
            start_time=start,
            end_time=start + timedelta(hours=3),
            created_by=self.system_user,
        )
        event_models.RequestProduct.objects.create(
            request=req,
            product=self.main_prod,
            created_by=self.system_user,
        )
        cb = event_models.RequestCoBrand.objects.create(
            request=req,
            tenant=self.co_tenant,
        )
        cb.products.add(self.co_prod)
        return req

    @pytest.mark.asyncio
    async def test_tracker_query_stays_constant_queries_with_plans_and_cobrands(self):
        from asgiref.sync import sync_to_async

        await sync_to_async(self._seed_request)(1)
        await sync_to_async(self._seed_request)(2)

        with CaptureQueriesContext(connection) as ctx_small:
            res_small = await self._execute_query(
                fe.TRACKER_Q,
                {"first": 50},
                user=self.admin,
                tenant=self.tenant,
            )
        assert res_small.errors is None
        assert len(res_small.data["requests"]["edges"]) == 2

        with CaptureQueriesContext(connection) as ctx_cb_small:
            res_cb_small = await self._execute_query(
                TRACKER_WITH_COBRANDS_Q,
                {"first": 50},
                user=self.admin,
                tenant=self.tenant,
            )
        assert res_cb_small.errors is None
        assert res_cb_small.data["requests"]["edges"][0]["node"]["activationPlan"]["name"] == "Q4 Push"
        assert res_cb_small.data["requests"]["edges"][0]["node"]["coBrands"][0]["tenantName"] == "Tracker Co Brand"

        for idx in range(3, 7):
            await sync_to_async(self._seed_request)(idx)

        with CaptureQueriesContext(connection) as ctx_large:
            res_large = await self._execute_query(
                fe.TRACKER_Q,
                {"first": 50},
                user=self.admin,
                tenant=self.tenant,
            )
        assert res_large.errors is None
        assert len(res_large.data["requests"]["edges"]) == 6

        with CaptureQueriesContext(connection) as ctx_cb_large:
            res_cb_large = await self._execute_query(
                TRACKER_WITH_COBRANDS_Q,
                {"first": 50},
                user=self.admin,
                tenant=self.tenant,
            )
        assert res_cb_large.errors is None
        assert len(res_cb_large.data["requests"]["edges"]) == 6

        # Query counts must remain O(1) as row count triples from 2 → 6.
        assert len(ctx_large) == len(ctx_small), (
            f"TrackerListQuery grew from {len(ctx_small)} to {len(ctx_large)} queries"
        )
        assert len(ctx_cb_large) == len(ctx_cb_small), (
            f"TrackerWithCoBrands grew from {len(ctx_cb_small)} to {len(ctx_cb_large)} queries"
        )
