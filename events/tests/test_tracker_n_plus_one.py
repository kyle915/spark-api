"""O(1) SQL query-count regression test for TrackerListQuery (activation_plan + co_brands).

Runs synchronously and drives the async clients schema via ``async_to_sync`` so
Django's ``CaptureQueriesContext`` wraps the entire GraphQL execution without
tripping ``SynchronousOnlyOperation``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings

from events import models as event_models
from events.tests import fe_documents as fe
from events.tests.base import EventsGraphQLTestCase


TRACKER_WITH_COBRANDS_Q = """
query TrackerWithCoBrands($first: Int, $filters: RequestFiltersInput) {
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
            productType {
              id
              name
            }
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
        )
        self.status = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved", is_default=True
        )
        self.req_type = self.create_request_type(name="Sampling", tenant=self.tenant)
        self.ptype = event_models.ProductType.objects.create(
            name="Beverage", tenant=self.tenant, created_by=self.system_user
        )
        self.co_ptype = event_models.ProductType.objects.create(
            name="Snack", tenant=self.co_tenant, created_by=self.system_user
        )
        self.main_prod = event_models.Product.objects.create(
            name="Main Lime",
            tenant=self.tenant,
            product_type=self.ptype,
            created_by=self.system_user,
        )
        self.co_prod = event_models.Product.objects.create(
            name="Partner Chips",
            tenant=self.co_tenant,
            product_type=self.co_ptype,
            created_by=self.system_user,
        )
        self.plan = event_models.ActivationPlan.objects.create(
            name="Q4 Push",
            tenant=self.tenant,
            created_by=self.system_user,
        )

    def _seed_request(self, idx: int) -> event_models.Request:
        start = datetime(2026, 11, 1, 12, 0, tzinfo=_tz.utc) + timedelta(days=idx)
        req = event_models.Request.objects.create(
            name=f"Store #{idx}",
            date=start,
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
            tenant=self.tenant,
            created_by=self.system_user,
        )
        cb = event_models.RequestCoBrand.objects.create(
            request=req,
            tenant=self.co_tenant,
        )
        cb.products.add(self.co_prod)
        return req

    def _run_query(self, query: str):
        # Disable abuse guardrails so first-call limiter/cache misses don't skew
        # resolver SQL counts.
        with override_settings(ABUSE_GUARDRAILS_ENABLED=False):
            return async_to_sync(self._execute_query_authenticated)(
                query,
                {"first": 50, "filters": {"tenantId": str(self.tenant.id)}},
                self.admin,
                self.endpoint_path,
            )

    def test_tracker_query_stays_constant_queries_with_plans_and_cobrands(self):
        self._seed_request(1)
        self._seed_request(2)

        # Warm up one-time Django/Strawberry caches before capturing query counts.
        warm = self._run_query(fe.TRACKER_Q)
        assert warm.errors is None, warm.errors

        with CaptureQueriesContext(connection) as ctx_small:
            res_small = self._run_query(fe.TRACKER_Q)
        assert res_small.errors is None, res_small.errors
        assert len(res_small.data["requests"]["edges"]) == 2
        first_tracker_node = res_small.data["requests"]["edges"][0]["node"]
        assert first_tracker_node["activationPlan"]["name"] == "Q4 Push"
        assert "Main Lime" in first_tracker_node["productNames"]
        assert "Tracker Co Brand: Partner Chips" in first_tracker_node["productNames"]
        assert len(ctx_small) > 0

        with CaptureQueriesContext(connection) as ctx_cb_small:
            res_cb_small = self._run_query(TRACKER_WITH_COBRANDS_Q)
        assert res_cb_small.errors is None, res_cb_small.errors
        first_cb_node = res_cb_small.data["requests"]["edges"][0]["node"]
        assert first_cb_node["activationPlan"]["name"] == "Q4 Push"
        assert first_cb_node["coBrands"][0]["tenantName"] == "Tracker Co Brand"
        assert first_cb_node["coBrands"][0]["products"][0]["name"] == "Partner Chips"
        assert first_cb_node["coBrands"][0]["products"][0]["productType"]["name"] == "Snack"
        assert len(ctx_cb_small) > 0

        for idx in range(3, 7):
            self._seed_request(idx)

        with CaptureQueriesContext(connection) as ctx_large:
            res_large = self._run_query(fe.TRACKER_Q)
        assert res_large.errors is None, res_large.errors
        assert len(res_large.data["requests"]["edges"]) == 6

        with CaptureQueriesContext(connection) as ctx_cb_large:
            res_cb_large = self._run_query(TRACKER_WITH_COBRANDS_Q)
        assert res_cb_large.errors is None, res_cb_large.errors
        assert len(res_cb_large.data["requests"]["edges"]) == 6

        # Query counts must remain O(1) as row count triples from 2 -> 6.
        assert len(ctx_large) == len(ctx_small), (
            f"TrackerListQuery grew from {len(ctx_small)} to {len(ctx_large)} queries:\n"
            + "\n".join(q["sql"][:160] for q in ctx_large.captured_queries)
        )
        assert len(ctx_cb_large) == len(ctx_cb_small), (
            f"TrackerWithCoBrands grew from {len(ctx_cb_small)} to {len(ctx_cb_large)} queries:\n"
            + "\n".join(q["sql"][:160] for q in ctx_cb_large.captured_queries)
        )
