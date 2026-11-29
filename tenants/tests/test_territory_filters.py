"""Tests for R10 multi-value states/chains territory filters on eventDashboard."""

from __future__ import annotations

from datetime import datetime, timezone as _tz

import pytest
from asgiref.sync import sync_to_async

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as em
from recaps import models as rm


EVENT_DASHBOARD_Q = """
query EventDashboard($filters: EventDashboardFiltersInput) {
  eventDashboard(filters: $filters) {
    metrics {
      totalEvents
      consumersSampled
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestDashboardTerritoryFilters(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from django.core.cache import cache
        from config.schema_client import schema_clients

        cache.clear()
        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Terr Dash Brand")
        self.client_user = self.create_user(
            username="terr-dash-client",
            email="terr-dash@brand.test",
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

    @pytest.mark.asyncio
    async def test_event_dashboard_filters_by_states_and_chains_and_separates_cache(self):
        dt = datetime(2026, 11, 15, 18, 0, tzinfo=_tz.utc)

        def _seed():
            for name, ret, st, loc, cons in (
                ("E1 TX WF", self.wf, self.tx, self.loc_tx, 100),
                ("E2 CA Sprouts", self.sprouts, self.ca, self.loc_ca, 200),
                ("E3 NY Target", self.target, self.ny, self.loc_ny, 300),
            ):
                ev = em.Event.objects.create(
                    name=name,
                    tenant=self.tenant,
                    retailer=ret,
                    state=st,
                    location=loc,
                    date=dt,
                    address=f"{loc.name}, {st.code}",
                    created_by=self.sys,
                )
                recap = rm.Recap.objects.create(
                    name=f"R {name}",
                    event=ev,
                    approved=True,
                    total_engagements=cons,
                    created_by=self.sys,
                )
                rm.ConsumerEngagements.objects.create(
                    recap=recap, total_consumer=cons, created_by=self.sys
                )

        await sync_to_async(_seed)()

        # Unfiltered: all 3 events (600 consumers)
        res_all = await self._execute_mutation(
            EVENT_DASHBOARD_Q,
            {
                "filters": {
                    "tenantId": str(self.tenant.id),
                    "startDate": "2026-11-01",
                    "endDate": "2026-11-30",
                    "sections": ["metrics"],
                }
            },
            user=self.client_user,
        )
        assert res_all.errors is None, res_all.errors
        assert res_all.data["eventDashboard"]["metrics"]["totalEvents"] == 3
        assert res_all.data["eventDashboard"]["metrics"]["consumersSampled"] == 600

        # States ["TX", "CA"]: 2 events (300 consumers) — must not hit unfiltered cache!
        res_states = await self._execute_mutation(
            EVENT_DASHBOARD_Q,
            {
                "filters": {
                    "tenantId": str(self.tenant.id),
                    "startDate": "2026-11-01",
                    "endDate": "2026-11-30",
                    "sections": ["metrics"],
                    "states": ["TX", "CA"],
                }
            },
            user=self.client_user,
        )
        assert res_states.errors is None
        assert res_states.data["eventDashboard"]["metrics"]["totalEvents"] == 2
        assert res_states.data["eventDashboard"]["metrics"]["consumersSampled"] == 300

        # States ["TX", "CA"] + Chains ["Whole Foods"]: 1 event (100 consumers)
        res_both = await self._execute_mutation(
            EVENT_DASHBOARD_Q,
            {
                "filters": {
                    "tenantId": str(self.tenant.id),
                    "startDate": "2026-11-01",
                    "endDate": "2026-11-30",
                    "sections": ["metrics"],
                    "states": ["TX", "CA"],
                    "chains": ["Whole Foods"],
                }
            },
            user=self.client_user,
        )
        assert res_both.errors is None
        assert res_both.data["eventDashboard"]["metrics"]["totalEvents"] == 1
        assert res_both.data["eventDashboard"]["metrics"]["consumersSampled"] == 100
