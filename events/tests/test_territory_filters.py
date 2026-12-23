"""Tests for R10 multi-value states/chains territory filters on tenantRequestsRollup & requests."""

from __future__ import annotations

from datetime import datetime, timezone as _tz

import pytest
from asgiref.sync import sync_to_async

from events import models as em
from events.tests.base import EventsGraphQLTestCase


ROLLUP_Q = """
query Rollup(
  $tenantId: ID
  $startDate: Date
  $endDate: Date
  $states: [String!]
  $chains: [String!]
) {
  tenantRequestsRollup(
    tenantId: $tenantId
    startDate: $startDate
    endDate: $endDate
    states: $states
    chains: $chains
  ) {
    totalCount
    topRetailers { name count }
  }
}
"""

REQUESTS_Q = """
query Requests($filters: RequestFiltersInput) {
  requests(first: 50, filters: $filters) {
    totalCount
    edges { node { name } }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestEventsTerritoryFilters(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Terr Events Brand")
        self.other_tenant = self.create_tenant(name="Foreign Brand")
        self.client_user = self.create_user(
            username="terr-ev-client",
            email="terr-ev@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.tx = em.State.objects.create(name="Texas", code="TX", created_by=self.sys)
        self.ca = em.State.objects.create(name="California", code="CA", created_by=self.sys)
        self.ny = em.State.objects.create(name="New York", code="NY", created_by=self.sys)
        self.loc_tx = em.Location.objects.create(name="Austin", state=self.tx, created_by=self.sys)
        self.loc_ca = em.Location.objects.create(name="LA", state=self.ca, created_by=self.sys)
        self.loc_ny = em.Location.objects.create(name="NYC", state=self.ny, created_by=self.sys)

        self.wf = em.Retailer.objects.create(
            name="Whole Foods", address="Austin", store_contact="1",
            location=self.loc_tx, tenant=self.tenant, created_by=self.sys,
        )
        self.sprouts = em.Retailer.objects.create(
            name="Sprouts", address="LA", store_contact="2",
            location=self.loc_ca, tenant=self.tenant, created_by=self.sys,
        )
        self.target = em.Retailer.objects.create(
            name="Target", address="NYC", store_contact="3",
            location=self.loc_ny, tenant=self.tenant, created_by=self.sys,
        )
        self.rt = em.RequestType.objects.create(
            name="Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.st = em.RequestStatus.objects.create(
            name="Approved", slug="approved", tenant=self.tenant, created_by=self.sys
        )

    @pytest.mark.asyncio
    async def test_requests_and_rollup_filter_by_states_and_chains_with_isolation(self):
        dt = datetime(2026, 11, 20, 12, 0, tzinfo=_tz.utc)

        def _seed():
            em.Request.objects.create(
                name="Req TX WF", date=dt, address="1 Main, Austin, TX",
                coordinates=[0.0, 0.0], request_type=self.rt, status=self.st,
                tenant=self.tenant, retailer=self.wf, state=self.tx,
                location=self.loc_tx, created_by=self.sys,
            )
            em.Request.objects.create(
                name="Req CA Sprouts", date=dt, address="2 Main, LA, CA",
                coordinates=[0.0, 0.0], request_type=self.rt, status=self.st,
                tenant=self.tenant, retailer=self.sprouts, state=self.ca,
                location=self.loc_ca, created_by=self.sys,
            )
            em.Request.objects.create(
                name="Req NY Target", date=dt, address="3 Main, NYC, NY",
                coordinates=[0.0, 0.0], request_type=self.rt, status=self.st,
                tenant=self.tenant, retailer=self.target, state=self.ny,
                location=self.loc_ny, created_by=self.sys,
            )
            # Foreign tenant TX WF request must stay isolated
            rt_other = em.RequestType.objects.create(
                name="Sampling", tenant=self.other_tenant, created_by=self.sys
            )
            st_other = em.RequestStatus.objects.create(
                name="Approved", slug="approved", tenant=self.other_tenant, created_by=self.sys
            )
            em.Request.objects.create(
                name="Foreign TX WF", date=dt, address="4 Main, Austin, TX",
                coordinates=[0.0, 0.0], request_type=rt_other, status=st_other,
                tenant=self.other_tenant, retailer=self.wf, state=self.tx,
                location=self.loc_tx, created_by=self.sys,
            )

        await sync_to_async(_seed)()

        # Rollup: states=["TX", "CA"] -> 2
        r_states = await self._execute_mutation(
            ROLLUP_Q,
            {
                "tenantId": str(self.tenant.id),
                "startDate": "2026-11-01",
                "endDate": "2026-11-30",
                "states": ["TX", "CA"],
            },
            user=self.client_user,
        )
        assert r_states.errors is None, r_states.errors
        assert r_states.data["tenantRequestsRollup"]["totalCount"] == 2

        # Rollup: states=["TX", "CA"], chains=["Whole Foods"] -> 1
        r_both = await self._execute_mutation(
            ROLLUP_Q,
            {
                "tenantId": str(self.tenant.id),
                "startDate": "2026-11-01",
                "endDate": "2026-11-30",
                "states": ["TX", "CA"],
                "chains": ["Whole Foods"],
            },
            user=self.client_user,
        )
        assert r_both.errors is None
        assert r_both.data["tenantRequestsRollup"]["totalCount"] == 1
        assert [x["name"] for x in r_both.data["tenantRequestsRollup"]["topRetailers"]] == ["Whole Foods Market"]

        # requests connection: states=["TX", "NY"], chains=["Target", "Whole Foods"] -> 2
        req_res = await self._execute_mutation(
            REQUESTS_Q,
            {
                "filters": {
                    "tenantId": str(self.tenant.id),
                    "states": ["TX", "NY"],
                    "chains": ["Target", "Whole Foods"],
                }
            },
            user=self.client_user,
        )
        assert req_res.errors is None, req_res.errors
        assert req_res.data["requests"]["totalCount"] == 2
        names = {e["node"]["name"] for e in req_res.data["requests"]["edges"]}
        assert names == {"Req TX WF", "Req NY Target"}
