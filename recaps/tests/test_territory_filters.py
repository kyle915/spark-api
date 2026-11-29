"""Tests for R10 multi-value states/chains territory filters on recaps, customRecaps, tenantConversionKpis, and photoLibrary."""

from __future__ import annotations

from datetime import datetime, timezone as _tz

import pytest
from asgiref.sync import sync_to_async

from ambassadors.models import FileType
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as em
from recaps import models as rm


CONV_KPIS_Q = """
query ConvKpis(
  $tenantId: ID!
  $startDate: String!
  $endDate: String!
  $states: [String!]
  $chains: [String!]
) {
  tenantConversionKpis(
    tenantId: $tenantId
    startDate: $startDate
    endDate: $endDate
    states: $states
    chains: $chains
  ) {
    sold
    engagements
    recaps
  }
}
"""

RECAPS_Q = """
query Recaps($filters: RecapFiltersInput) {
  recaps(first: 50, filters: $filters) {
    totalCount
    edges { node { name } }
  }
}
"""

CUSTOM_RECAPS_Q = """
query CustomRecaps($filters: CustomRecapFiltersInput) {
  customRecaps(first: 50, filters: $filters) {
    totalCount
    edges { node { name } }
  }
}
"""

PHOTO_LIBRARY_Q = """
query PhotoLib($tenantId: ID!, $filters: PhotoLibraryFilterInput) {
  photoLibrary(tenantId: $tenantId, filters: $filters) {
    total
    photos { store state url }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestRecapsAndPhotosTerritoryFilters(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Terr Recaps Brand")
        self.client_user = self.create_user(
            username="terr-rec-client",
            email="terr-rec@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.tx = em.State.objects.create(name="Texas", code="TX", created_by=self.sys)
        self.ca = em.State.objects.create(name="California", code="CA", created_by=self.sys)
        self.loc_tx = em.Location.objects.create(name="Austin", state=self.tx, created_by=self.sys)
        self.loc_ca = em.Location.objects.create(name="LA", state=self.ca, created_by=self.sys)
        self.wf = em.Retailer.objects.create(
            name="Whole Foods", address="Austin", store_contact="1",
            location=self.loc_tx, tenant=self.tenant, created_by=self.sys,
        )
        self.sprouts = em.Retailer.objects.create(
            name="Sprouts", address="LA", store_contact="2",
            location=self.loc_ca, tenant=self.tenant, created_by=self.sys,
        )
        self.et = em.EventType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="Retail Sampling", event_type=self.et, tenant=self.tenant, created_by=self.sys
        )
        self.ft = FileType.objects.create(name="image", created_by=self.sys)
        self.cat_photo = rm.FileRecapCategory.objects.create(
            name="Display Photos", tenant=self.tenant, created_by=self.sys
        )

    @pytest.mark.asyncio
    async def test_conversion_kpis_recaps_custom_recaps_and_photo_library_filters(self):
        dt = datetime(2026, 11, 12, 18, 0, tzinfo=_tz.utc)

        def _seed():
            ev_tx = em.Event.objects.create(
                name="TX WF Event", tenant=self.tenant, event_type=self.et,
                retailer=self.wf, state=self.tx, location=self.loc_tx,
                date=dt, address="Austin, TX", created_by=self.sys,
            )
            ev_ca = em.Event.objects.create(
                name="CA Sprouts Event", tenant=self.tenant, event_type=self.et,
                retailer=self.sprouts, state=self.ca, location=self.loc_ca,
                date=dt, address="LA, CA", created_by=self.sys,
            )

            # Legacy recaps (TX WF: 10 sold / 100 sampled; CA Sprouts: 20 sold / 200 sampled)
            r_tx = rm.Recap.objects.create(
                name="Legacy TX WF", event=ev_tx, approved=True,
                products_sold=10, total_engagements=100, created_by=self.sys,
            )
            rm.ConsumerEngagements.objects.create(
                recap=r_tx, total_consumer=100, created_by=self.sys
            )
            r_ca = rm.Recap.objects.create(
                name="Legacy CA Sprouts", event=ev_ca, approved=True,
                products_sold=20, total_engagements=200, created_by=self.sys,
            )
            rm.ConsumerEngagements.objects.create(
                recap=r_ca, total_consumer=200, created_by=self.sys
            )

            # Custom recaps + photos
            cr_tx = rm.CustomRecap.objects.create(
                name="Custom TX WF", event=ev_tx, tenant=self.tenant,
                custom_recap_template=self.tpl, retailer=self.wf, state=self.tx,
                approved=True, total_engagements=50, submitted_at=dt, created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="tx_photo", url="recaps/tx-wf.jpg", file_type=self.ft,
                file_recap_category=self.cat_photo, custom_recap=cr_tx, created_by=self.sys,
            )
            cr_ca = rm.CustomRecap.objects.create(
                name="Custom CA Sprouts", event=ev_ca, tenant=self.tenant,
                custom_recap_template=self.tpl, retailer=self.sprouts, state=self.ca,
                approved=True, total_engagements=50, submitted_at=dt, created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="ca_photo", url="recaps/ca-sprouts.jpg", file_type=self.ft,
                file_recap_category=self.cat_photo, custom_recap=cr_ca, created_by=self.sys,
            )

        await sync_to_async(_seed)()

        # 1. tenantConversionKpis: TX + Whole Foods only
        conv_tx = await self._execute_mutation(
            CONV_KPIS_Q,
            {
                "tenantId": str(self.tenant.id),
                "startDate": "2026-11-01",
                "endDate": "2026-11-30",
                "states": ["TX"],
                "chains": ["Whole Foods"],
            },
            user=self.client_user,
        )
        assert conv_tx.errors is None, conv_tx.errors
        assert conv_tx.data["tenantConversionKpis"]["sold"] == 10
        assert conv_tx.data["tenantConversionKpis"]["engagements"] == 150
        assert conv_tx.data["tenantConversionKpis"]["recaps"] == 2

        # 2. recaps: CA only
        rec_ca = await self._execute_mutation(
            RECAPS_Q,
            {"filters": {"tenantId": str(self.tenant.id), "states": ["CA"]}},
            user=self.client_user,
        )
        assert rec_ca.errors is None
        assert rec_ca.data["recaps"]["totalCount"] == 1
        assert rec_ca.data["recaps"]["edges"][0]["node"]["name"] == "Legacy CA Sprouts"

        # 3. customRecaps: chains=["Sprouts"]
        crec_sp = await self._execute_mutation(
            CUSTOM_RECAPS_Q,
            {"filters": {"tenantId": str(self.tenant.id), "chains": ["Sprouts"]}},
            user=self.client_user,
        )
        assert crec_sp.errors is None
        assert crec_sp.data["customRecaps"]["totalCount"] == 1
        assert crec_sp.data["customRecaps"]["edges"][0]["node"]["name"] == "Custom CA Sprouts"

        # 4. photoLibrary: chains=["Whole Foods"]
        pl_wf = await self._execute_mutation(
            PHOTO_LIBRARY_Q,
            {
                "tenantId": str(self.tenant.id),
                "filters": {"states": ["TX", "CA"], "chains": ["Whole Foods"]},
            },
            user=self.client_user,
        )
        assert pl_wf.errors is None, pl_wf.errors
        assert pl_wf.data["photoLibrary"]["total"] == 1
        assert pl_wf.data["photoLibrary"]["photos"][0]["state"] == "TX"
