"""Tests for slim CustomRecapsListQuery SQL count, DISTINCT ON location pings, and bounded events window limit."""

from __future__ import annotations

from datetime import timedelta
import uuid

import pytest
from asgiref.sync import sync_to_async
from django.db import connection
from django.utils import timezone

from ambassadors.models import LocationPing
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from recaps import models as recap_models


CUSTOM_RECAPS_SLIM_LIST_Q = """
query CustomRecapsSlimList($first: Int, $filters: CustomRecapFiltersInput) {
  customRecaps(first: $first, filters: $filters) {
    totalCount
    edges {
      node {
        id
        uuid
        name
        approved
        approvedBy {
          firstName
          lastName
          email
        }
        eventDate
        eventAddress
        eventRetailer
        eventState
        ambassador {
          id
          user {
            firstName
            lastName
          }
        }
        customRecapTemplate {
          id
          name
        }
        recapType
        soldUnits
        consumersSampled
        heroImageUrl
        customRecapFilesCount
        baDisplayName
      }
    }
  }
}
"""

RECENT_PINGS_Q = """
query RecentPings($withinMinutes: Int!, $tenantId: ID) {
  recentLocationPings(withinMinutes: $withinMinutes, tenantId: $tenantId) {
    uuid
    lat
    lng
    ambassadorUuid
    ambassadorName
    eventUuid
  }
}
"""

BOUNDED_EVENTS_Q = """
query BoundedEvents($first: Int, $filters: EventFiltersInput) {
  events(first: $first, filters: $filters) {
    totalCount
    edges {
      node {
        id
      }
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestListModeAndPingsPerf(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        uid = str(uuid.uuid4())[:8]

        self.tenant = self.create_tenant(name="Perf Brand", slug=f"perf-{uid}")
        self.location = self.create_location(
            name="ATX", code="ATX", zip_code="78701", tenant=self.tenant
        )
        self.tx_state, _ = event_models.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.sys}
        )
        self.client_row = self.create_client(
            name="Cli", email=f"c-{uid}@x.co", tenant=self.tenant
        )
        self.dist = self.create_distributor(
            name="Dist",
            email=f"d-{uid}@x.co",
            location=self.location,
            tenant=self.tenant,
        )
        self.status = self.create_request_status(
            name="Scheduled", tenant=self.tenant, create_event=True
        )
        self.rtype = self.create_request_type("Retail Sampling", self.tenant)
        self.etype = event_models.EventType.objects.create(
            name="Retail Sampling",
            slug=f"ret-{uid}",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.tpl = recap_models.CustomRecapTemplate.objects.create(
            name="Retail Template",
            event_type=self.etype,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.sec = recap_models.RecapSection.objects.create(
            name="Summary", tenant=self.tenant, created_by=self.sys
        )
        self.num_ft, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
            name="number", defaults={"created_by": self.sys}
        )
        self.f_sold = recap_models.CustomField.objects.create(
            name="Total cans sold",
            custom_recap_template=self.tpl,
            custom_field_type=self.num_ft,
            recap_section=self.sec,
            created_by=self.sys,
        )
        self.f_sampled = recap_models.CustomField.objects.create(
            name="Consumers sampled",
            custom_recap_template=self.tpl,
            custom_field_type=self.num_ft,
            recap_section=self.sec,
            created_by=self.sys,
        )
        self.ftype, _ = recap_models.FileType.objects.get_or_create(
            name="image/jpeg", defaults={"created_by": self.sys}
        )
        self.fcat = recap_models.FileRecapCategory.objects.create(
            name="Booth Photo", tenant=self.tenant, created_by=self.sys
        )

        self.admin_user = self.create_user(
            username=f"perf-admin-{uid}@igniteproductions.co",
            email=f"perf-admin-{uid}@igniteproductions.co",
            first_name="Ops",
            last_name="Reviewer",
            role=self.roles["spark_admin"],
            password="password123",
        )

    @pytest.mark.asyncio
    async def test_custom_recaps_slim_list_avoids_n_plus_one(self):
        def _seed():
            for idx in range(1, 7):
                ret = self.create_retailer(
                    name=f"HEB #{200 + idx}",
                    address=f"{idx} Main St",
                    store_contact="mgr",
                    location=self.location,
                    tenant=self.tenant,
                )
                when = timezone.now() - timedelta(days=idx)
                req = self.create_request(
                    name=f"Req {idx}",
                    date=when,
                    address=f"{idx} Main St, Austin, TX",
                    client=self.client_row,
                    distributor=self.dist,
                    retailer=ret,
                    request_type=self.rtype,
                    tenant=self.tenant,
                    status=self.status,
                    state=self.tx_state,
                )
                ev = req.event_set.first() or self.create_event(
                    name=f"Ev {idx}", tenant=self.tenant
                )
                # Leave event.retailer=None so eventRetailer walks event.request.retailer!
                event_models.Event.objects.filter(id=ev.id).update(
                    date=when,
                    state=self.tx_state,
                    retailer=None,
                    request=req,
                    event_type=self.etype,
                )
                cr = recap_models.CustomRecap.objects.create(
                    name=f"Recap {idx}",
                    event=ev,
                    tenant=self.tenant,
                    custom_recap_template=self.tpl,
                    approved=True,
                    approved_by=self.admin_user,
                    created_by=self.sys,
                )
                recap_models.CustomFieldValue.objects.create(
                    custom_recap=cr,
                    custom_field=self.f_sold,
                    value=str(10 + idx),
                    created_by=self.sys,
                )
                recap_models.CustomFieldValue.objects.create(
                    custom_recap=cr,
                    custom_field=self.f_sampled,
                    value=str(40 + idx),
                    created_by=self.sys,
                )
                recap_models.CustomRecapFile.objects.create(
                    name=f"photo-{idx}.jpg",
                    url=f"recap_files/photo-{idx}.jpg",
                    approved=True,
                    custom_recap=cr,
                    file_type=self.ftype,
                    file_recap_category=self.fcat,
                    created_by=self.sys,
                )

        await sync_to_async(_seed)()

        executed_sql: list[str] = []

        def _record_sql(execute, sql, params, many, context):
            executed_sql.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(_record_sql):
            res = await self._execute_query_authenticated(
                CUSTOM_RECAPS_SLIM_LIST_Q,
                {"first": 20, "filters": {"tenantId": str(self.tenant.id)}},
                self.admin_user,
                self.endpoint,
            )

        assert res.errors is None, res.errors
        edges = res.data["customRecaps"]["edges"]
        assert len(edges) == 6
        assert edges[0]["node"]["approvedBy"]["email"] == self.admin_user.email
        assert edges[0]["node"]["eventRetailer"].startswith("HEB #")
        assert edges[0]["node"]["customRecapFilesCount"] == 1
        assert edges[0]["node"]["soldUnits"] >= 11
        # Constant query count (auth + tenant + metric_mapping + count + slice + 2 prefetches), never 6*N!
        assert len(executed_sql) <= 12, f"Expected <=12 queries, saw {len(executed_sql)}"

    @pytest.mark.asyncio
    async def test_recent_location_pings_distinct_on_and_bounded_events_limit(self):
        def _seed_pings():
            now = timezone.now()
            ev = self.create_event(name="Saturday Demo", tenant=self.tenant)
            event_models.Event.objects.filter(id=ev.id).update(date=now)
            event_models.Event.objects.bulk_create(
                [
                    event_models.Event(
                        name=f"Batch Event {idx}",
                        tenant=self.tenant,
                        date=now,
                        created_by=self.sys,
                    )
                    for idx in range(105)
                ]
            )
            ba1_u = self.create_user(
                username="ba1-ping@x.co",
                email="ba1-ping@x.co",
                first_name="Ava",
                last_name="Stone",
                role=self.roles["ambassador"],
                password="password123",
            )
            ba1 = self.create_ambassador(ba1_u, phone="512-555-0101")
            ba2_u = self.create_user(
                username="ba2-ping@x.co",
                email="ba2-ping@x.co",
                first_name="Leo",
                last_name="Park",
                role=self.roles["ambassador"],
                password="password123",
            )
            ba2 = self.create_ambassador(ba2_u, phone="512-555-0102")

            # Older ping + newer ping for BA 1, single ping for BA 2
            LocationPing.objects.create(
                ambassador=ba1,
                event=ev,
                lat=30.2500,
                lng=-97.7500,
                recorded_at=now - timedelta(minutes=10),
            )
            LocationPing.objects.create(
                ambassador=ba1,
                event=ev,
                lat=30.2672,
                lng=-97.7431,
                recorded_at=now - timedelta(minutes=2),
            )
            LocationPing.objects.create(
                ambassador=ba2,
                event=ev,
                lat=29.7604,
                lng=-95.3698,
                recorded_at=now - timedelta(minutes=4),
            )

        await sync_to_async(_seed_pings)()

        res = await self._execute_query_authenticated(
            RECENT_PINGS_Q,
            {"withinMinutes": 30, "tenantId": str(self.tenant.id)},
            self.admin_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        by_name = {
            row["ambassadorName"]: row for row in res.data["recentLocationPings"]
        }
        assert set(by_name) == {"Ava Stone", "Leo Park"}
        assert abs(by_name["Ava Stone"]["lat"] - 30.2672) < 1e-4

        today = timezone.localdate()
        bounded = await self._execute_query_authenticated(
            BOUNDED_EVENTS_Q,
            {
                "first": 300,
                "filters": {
                    "tenantId": str(self.tenant.id),
                    "startDate": (today - timedelta(days=7)).isoformat(),
                    "endDate": (today + timedelta(days=7)).isoformat(),
                },
            },
            self.admin_user,
            self.endpoint,
        )
        assert bounded.errors is None, bounded.errors
        assert bounded.data["events"]["totalCount"] == 106
        assert len(bounded.data["events"]["edges"]) == 106

        # Unbounded date window uses the Wave 38 max_limit=250 cap (returns all 106 rows here)
        unbounded = await self._execute_query_authenticated(
            BOUNDED_EVENTS_Q,
            {"first": 300, "filters": {"tenantId": str(self.tenant.id)}},
            self.admin_user,
            self.endpoint,
        )
        assert unbounded.errors is None, unbounded.errors
        assert unbounded.data["events"]["totalCount"] == 106
        assert len(unbounded.data["events"]["edges"]) == 106
