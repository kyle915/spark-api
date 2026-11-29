"""Tests for R8 (programPacing + ActivationPlan.targetCount) & R9 (clientLiveActivations + liveShiftBoard hardening)."""

from __future__ import annotations

from datetime import datetime, time as _time, timedelta, timezone as _tz
import json
from zoneinfo import ZoneInfo

import pytest
from asgiref.sync import sync_to_async

from ambassadors.models import AmbassadorEvent, Attendance, FileType, LocationPing, Source
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as em
from events.live_board import _ops_today
from recaps import models as rm


def _ops_noon() -> datetime:
    return datetime.combine(_ops_today(), _time(12, 0), tzinfo=_tz.utc)


CREATE_PLAN_TARGET = """
mutation CreatePlan($input: CreateActivationPlanInput!) {
  createActivationPlan(input: $input) {
    success
    message
    activationPlan { id name targetCount }
  }
}
"""

UPDATE_PLAN_TARGET = """
mutation UpdatePlan($input: UpdateActivationPlanInput!) {
  updateActivationPlan(input: $input) {
    success
    message
    activationPlan { id name targetCount }
  }
}
"""

PROGRAM_PACING_Q = """
query ProgramPacing(
  $tenantId: ID!
  $startDate: String
  $endDate: String
  $activationPlanId: ID
  $states: [String!]
  $chains: [String!]
) {
  programPacing(
    tenantId: $tenantId
    startDate: $startDate
    endDate: $endDate
    activationPlanId: $activationPlanId
    states: $states
    chains: $chains
  ) {
    completed
    scheduled
    target
    remaining
    pacePct
    planName
    startDate
    endDate
  }
}
"""

CLIENT_LIVE_Q = """
query ClientLive(
  $tenantId: ID
  $date: String
  $states: [String!]
  $chains: [String!]
) {
  clientLiveActivations(
    tenantId: $tenantId
    date: $date
    states: $states
    chains: $chains
  ) {
    date
    totalToday
    onFloorCount
    startingSoonCount
    wrappedCount
    states
    activations {
      eventUuid
      store
      retailerName
      city
      state
      startLocal
      endLocal
      clockInLocal
      status
    }
    photos {
      id
      url
      store
      state
      category
      eventDate
    }
  }
}
"""

LIVE_BOARD_Q = """
query LiveBoard($date: String, $tenantId: ID) {
  liveShiftBoard(date: $date, tenantId: $tenantId) {
    eventUuid
    assigned {
      ambassadorUuid
      name
      lat
      lng
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestProgramPacingAndClientLive(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="Pacing Brand")
        self.other_tenant = self.create_tenant(name="Other Brand")

        self.admin = self.create_user(
            username="pacing-admin",
            email="pacing-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="pacing-client",
            email="pacing-client@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.tz_chi = em.TimeZone.objects.create(
            name="America/Chicago", code="CST", offset=-360
        )
        self.tx = em.State.objects.create(
            name="Texas", code="TX", created_by=self.sys
        )
        self.ca = em.State.objects.create(
            name="California", code="CA", created_by=self.sys
        )
        self.loc_austin = em.Location.objects.create(
            name="Austin", state=self.tx, created_by=self.sys
        )
        self.loc_la = em.Location.objects.create(
            name="Los Angeles", state=self.ca, created_by=self.sys
        )
        self.wf = em.Retailer.objects.create(
            name="Whole Foods",
            address="525 N Lamar Blvd, Austin, TX",
            store_contact="512-555-0100",
            location=self.loc_austin,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.sprouts = em.Retailer.objects.create(
            name="Sprouts",
            address="100 Sunset Blvd, Los Angeles, CA",
            store_contact="310-555-0100",
            location=self.loc_la,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.rt = em.RequestType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.st_scheduled = em.RequestStatus.objects.create(
            name="Scheduled", slug="scheduled", tenant=self.tenant, created_by=self.sys
        )
        self.st_done = em.RequestStatus.objects.create(
            name="Done", slug="done", tenant=self.tenant, created_by=self.sys
        )
        self.et = em.EventType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="Retail Template",
            event_type=self.et,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.ft = FileType.objects.create(name="image", created_by=self.sys)
        self.cat_photo = rm.FileRecapCategory.objects.create(
            name="Event Photos", tenant=self.tenant, created_by=self.sys
        )
        self.cat_receipt = rm.FileRecapCategory.objects.create(
            name="Receipt / Paperwork", tenant=self.tenant, created_by=self.sys
        )

    @pytest.mark.asyncio
    async def test_activation_plan_target_count_and_program_pacing(self):
        # 1. Create plan with targetCount=10
        created = await self._execute_mutation(
            CREATE_PLAN_TARGET,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "name": "Q4 Wave",
                    "targetCount": 10,
                    "startDate": "2026-10-01",
                    "endDate": "2026-12-31",
                }
            },
            user=self.admin,
        )
        assert created.errors is None, created.errors
        plan_data = created.data["createActivationPlan"]["activationPlan"]
        assert plan_data["targetCount"] == 10
        plan_id = plan_data["id"]

        def _seed_pacing():
            plan = em.ActivationPlan.objects.get(id=int(plan_id))
            dt_ok = datetime(2026, 11, 10, 18, 0, tzinfo=_tz.utc)

            # Req 1: Completed (approved CustomRecap) in TX / Whole Foods
            r1 = em.Request.objects.create(
                name="WF Austin #1",
                date=dt_ok,
                address="525 N Lamar Blvd, Austin, TX",
                coordinates=[30.27, -97.75],
                request_type=self.rt,
                status=self.st_done,
                tenant=self.tenant,
                retailer=self.wf,
                state=self.tx,
                location=self.loc_austin,
                activation_plan=plan,
                created_by=self.sys,
            )
            e1 = em.Event.objects.create(
                name="WF Austin #1",
                date=dt_ok,
                tenant=self.tenant,
                request=r1,
                retailer=self.wf,
                state=self.tx,
                location=self.loc_austin,
                address="525 N Lamar Blvd, Austin, TX",
                created_by=self.sys,
            )
            cr1 = rm.CustomRecap.objects.create(
                name="CR1",
                event=e1,
                tenant=self.tenant,
                custom_recap_template=self.tpl,
                approved=True,
                submitted_at=dt_ok,
                created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="photo",
                url="recaps/wf1.jpg",
                file_type=self.ft,
                file_recap_category=self.cat_photo,
                custom_recap=cr1,
                created_by=self.sys,
            )

            # Req 2: Scheduled with UNAPPROVED recap (must count as scheduled, not completed)
            r2 = em.Request.objects.create(
                name="Sprouts LA #2",
                date=dt_ok,
                address="100 Sunset Blvd, Los Angeles, CA",
                coordinates=[34.09, -118.32],
                request_type=self.rt,
                status=self.st_scheduled,
                tenant=self.tenant,
                retailer=self.sprouts,
                state=self.ca,
                location=self.loc_la,
                activation_plan=plan,
                created_by=self.sys,
            )
            e2 = em.Event.objects.create(
                name="Sprouts LA #2",
                date=dt_ok,
                tenant=self.tenant,
                request=r2,
                retailer=self.sprouts,
                state=self.ca,
                location=self.loc_la,
                address="100 Sunset Blvd, Los Angeles, CA",
                created_by=self.sys,
            )
            rm.CustomRecap.objects.create(
                name="CR2 unapproved",
                event=e2,
                tenant=self.tenant,
                custom_recap_template=self.tpl,
                approved=False,
                submitted_at=dt_ok,
                created_by=self.sys,
            )

            # Req 3: Scheduled with ARCHIVED approved recap (must NOT count as completed)
            r3 = em.Request.objects.create(
                name="WF Austin #3",
                date=dt_ok,
                address="525 N Lamar Blvd, Austin, TX",
                coordinates=[30.27, -97.75],
                request_type=self.rt,
                status=self.st_scheduled,
                tenant=self.tenant,
                retailer=self.wf,
                state=self.tx,
                location=self.loc_austin,
                activation_plan=plan,
                created_by=self.sys,
            )
            e3 = em.Event.objects.create(
                name="WF Austin #3",
                date=dt_ok,
                tenant=self.tenant,
                request=r3,
                retailer=self.wf,
                state=self.tx,
                location=self.loc_austin,
                address="525 N Lamar Blvd, Austin, TX",
                created_by=self.sys,
            )
            rm.CustomRecap.objects.create(
                name="CR3 archived",
                event=e3,
                tenant=self.tenant,
                custom_recap_template=self.tpl,
                approved=True,
                archived_at=dt_ok,
                submitted_at=dt_ok,
                created_by=self.sys,
            )

            # Req 4: Soft-deleted request with approved recap (must NOT count in either)
            r4 = em.Request.objects.create(
                name="Deleted Req",
                date=dt_ok,
                deleted_at=dt_ok,
                address="525 N Lamar Blvd, Austin, TX",
                coordinates=[30.27, -97.75],
                request_type=self.rt,
                status=self.st_done,
                tenant=self.tenant,
                retailer=self.wf,
                state=self.tx,
                location=self.loc_austin,
                activation_plan=plan,
                created_by=self.sys,
            )
            e4 = em.Event.objects.create(
                name="Deleted Event",
                date=dt_ok,
                tenant=self.tenant,
                request=r4,
                retailer=self.wf,
                state=self.tx,
                location=self.loc_austin,
                address="525 N Lamar Blvd, Austin, TX",
                created_by=self.sys,
            )
            rm.CustomRecap.objects.create(
                name="CR4 deleted",
                event=e4,
                tenant=self.tenant,
                custom_recap_template=self.tpl,
                approved=True,
                submitted_at=dt_ok,
                created_by=self.sys,
            )

        await sync_to_async(_seed_pacing)()

        # Full plan pacing as client user
        res = await self._execute_mutation(
            PROGRAM_PACING_Q,
            {"tenantId": str(self.tenant.id), "activationPlanId": plan_id},
            user=self.client_user,
        )
        assert res.errors is None, res.errors
        p = res.data["programPacing"]
        assert p["completed"] == 1
        assert p["scheduled"] == 2
        assert p["target"] == 10
        assert p["remaining"] == 7
        assert p["pacePct"] == 10.0
        assert p["planName"] == "Q4 Wave"

        # Territory filter: TX + Whole Foods -> completed=1, scheduled=1
        res_tx = await self._execute_mutation(
            PROGRAM_PACING_Q,
            {
                "tenantId": str(self.tenant.id),
                "activationPlanId": plan_id,
                "states": ["TX"],
                "chains": ["Whole Foods"],
            },
            user=self.client_user,
        )
        assert res_tx.errors is None
        ptx = res_tx.data["programPacing"]
        assert ptx["completed"] == 1
        assert ptx["scheduled"] == 1

        # Cross-tenant isolation: client cannot read other_tenant
        res_cross = await self._execute_mutation(
            PROGRAM_PACING_Q,
            {"tenantId": str(self.other_tenant.id)},
            user=self.client_user,
        )
        assert res_cross.errors is not None

        # Clear targetCount -> degrades gracefully (target=None, remaining=None, pacePct=None)
        cleared = await self._execute_mutation(
            UPDATE_PLAN_TARGET,
            {"input": {"id": plan_id, "clearTargetCount": True}},
            user=self.admin,
        )
        assert cleared.data["updateActivationPlan"]["activationPlan"]["targetCount"] is None
        res_null = await self._execute_mutation(
            PROGRAM_PACING_Q,
            {"tenantId": str(self.tenant.id), "activationPlanId": plan_id},
            user=self.client_user,
        )
        assert res_null.data["programPacing"]["target"] is None
        assert res_null.data["programPacing"]["remaining"] is None
        assert res_null.data["programPacing"]["pacePct"] is None

    @pytest.mark.asyncio
    async def test_client_live_activations_zero_ba_pii_and_live_board_hardened(self):
        noon = _ops_noon()
        day_iso = _ops_today().isoformat()

        def _seed_live():
            ba_user = self.create_user(
                username="secret-ba@ba.test",
                email="secret.ba.email@example.com",
                role=self.roles["ambassador"],
            )
            ba_user.first_name = "SecretFirst"
            ba_user.last_name = "SecretLast"
            ba_user.phone = "512-555-9999"
            ba_user.save()
            ba = self.create_ambassador(ba_user)

            start = datetime.combine(
                _ops_today(), _time(14, 0), tzinfo=ZoneInfo("America/Chicago")
            )
            ev1 = em.Event.objects.create(
                name="WF Today",
                tenant=self.tenant,
                retailer=self.wf,
                location=self.loc_austin,
                state=self.tx,
                timezone=self.tz_chi,
                address="999 Private Secret St, Austin, TX 78701",
                date=noon,
                start_time=start,
                end_time=start + timedelta(hours=3),
                created_by=self.sys,
            )
            AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev1,
                tenant=self.tenant,
                is_approved=True,
                created_by=self.sys,
            )
            src_in, _ = Source.objects.get_or_create(name="clock_in")
            Attendance.objects.create(
                clock_time=noon,
                coordinates=[30.2672, -97.7431],
                ambassador=ba,
                event=ev1,
                source=src_in,
            )
            LocationPing.objects.create(
                ambassador=ba,
                event=ev1,
                lat=30.2688,
                lng=-97.7444,
                accuracy_meters=5.0,
                recorded_at=noon + timedelta(minutes=15),
                source="foreground",
            )

            # Event 2: Starting soon (approved BA, no punch yet), CA / Sprouts
            ev2 = em.Event.objects.create(
                name="Sprouts Upcoming",
                tenant=self.tenant,
                retailer=self.sprouts,
                location=self.loc_la,
                state=self.ca,
                timezone=self.tz_chi,
                address="100 Sunset Blvd, Los Angeles, CA",
                date=noon,
                start_time=start + timedelta(hours=4),
                end_time=start + timedelta(hours=7),
                created_by=self.sys,
            )
            AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev2,
                tenant=self.tenant,
                is_approved=True,
                created_by=self.sys,
            )

            # Other tenant event today (must stay isolated)
            ev_other = em.Event.objects.create(
                name="Foreign Live",
                tenant=self.other_tenant,
                date=noon,
                address="1 Foreign Way, NY",
                created_by=self.sys,
            )
            AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev_other,
                tenant=self.other_tenant,
                is_approved=True,
                created_by=self.sys,
            )

            # Photos: 1 approved event photo (included), 1 receipt (excluded), 1 unapproved (excluded)
            cr_ok = rm.CustomRecap.objects.create(
                name="Approved Live Recap",
                event=ev1,
                tenant=self.tenant,
                custom_recap_template=self.tpl,
                approved=True,
                submitted_at=noon,
                created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="display",
                url="recaps/live-display.jpg",
                file_type=self.ft,
                file_recap_category=self.cat_photo,
                custom_recap=cr_ok,
                created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="receipt",
                url="recaps/live-receipt.jpg",
                file_type=self.ft,
                file_recap_category=self.cat_receipt,
                custom_recap=cr_ok,
                created_by=self.sys,
            )
            cr_unapproved = rm.CustomRecap.objects.create(
                name="Unapproved Live Recap",
                event=ev2,
                tenant=self.tenant,
                custom_recap_template=self.tpl,
                approved=False,
                submitted_at=noon,
                created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="draft",
                url="recaps/live-draft.jpg",
                file_type=self.ft,
                file_recap_category=self.cat_photo,
                custom_recap=cr_unapproved,
                created_by=self.sys,
            )
            return str(ba.uuid)

        ba_uuid = await sync_to_async(_seed_live)()

        # 1. Client user queries clientLiveActivations
        res = await self._execute_mutation(
            CLIENT_LIVE_Q,
            {"tenantId": str(self.tenant.id), "date": day_iso},
            user=self.client_user,
        )
        assert res.errors is None, res.errors
        summary = res.data["clientLiveActivations"]
        assert summary["totalToday"] == 2
        assert summary["onFloorCount"] == 1
        assert summary["startingSoonCount"] == 1
        assert summary["wrappedCount"] == 0
        assert summary["states"] == ["CA", "TX"]
        assert len(summary["photos"]) == 1
        assert "live-display.jpg" in summary["photos"][0]["url"]

        # Assert ZERO BA PII anywhere in serialized payload
        serialized = json.dumps(summary)
        for secret in (
            "SecretFirst",
            "SecretLast",
            "secret.ba.email@example.com",
            "512-555-9999",
            "999 Private Secret St",
            "30.2688",
            "-97.7444",
            ba_uuid,
        ):
            assert secret not in serialized

        # 2. Territory filter on clientLiveActivations
        res_tx = await self._execute_mutation(
            CLIENT_LIVE_Q,
            {
                "tenantId": str(self.tenant.id),
                "date": day_iso,
                "states": ["TX"],
                "chains": ["Whole Foods"],
            },
            user=self.client_user,
        )
        assert res_tx.data["clientLiveActivations"]["totalToday"] == 1
        assert res_tx.data["clientLiveActivations"]["activations"][0]["state"] == "TX"

        # 3. Cross-tenant isolation returns empty summary
        res_other = await self._execute_mutation(
            CLIENT_LIVE_Q,
            {"tenantId": str(self.other_tenant.id), "date": day_iso},
            user=self.client_user,
        )
        assert res_other.errors is None
        assert res_other.data["clientLiveActivations"]["totalToday"] == 0
        assert res_other.data["clientLiveActivations"]["activations"] == []

        # 4. liveShiftBoard hardened: client user gets [] (no BA PII / phone GPS)
        res_board_client = await self._execute_mutation(
            LIVE_BOARD_Q,
            {"tenantId": str(self.tenant.id), "date": day_iso},
            user=self.client_user,
        )
        assert res_board_client.errors is None
        assert res_board_client.data["liveShiftBoard"] == []

        # Admin still receives liveShiftBoard
        res_board_admin = await self._execute_mutation(
            LIVE_BOARD_Q,
            {"tenantId": str(self.tenant.id), "date": day_iso},
            user=self.admin,
        )
        assert res_board_admin.errors is None
        assert len(res_board_admin.data["liveShiftBoard"]) == 2
