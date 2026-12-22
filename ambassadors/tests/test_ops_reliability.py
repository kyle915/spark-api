"""On-time check-ins and recaps filed within a day, for the admin home."""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from ambassadors.models import AmbassadorEvent, Attendance, Source
from ambassadors.ops_reliability import demo_completion, field_reliability
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from recaps.models import Recap

QUERY = """query($t: ID, $d: Int!) { fieldReliability(tenantId: $t, days: $d) {
  scheduledShifts checkedInShifts onTimeCheckIns demosDueRecap recapsWithinDay
  recapsMissing } }"""


@pytest.mark.django_db(transaction=True)
class TestFieldReliability(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Reliable Brand")
        self.now = timezone.now()
        self.clock_in, _ = Source.objects.get_or_create(name="clock_in")
        user = self.create_user(
            username="rel_ba@t.com", email="rel_ba@t.com", role=self.roles["ambassador"]
        )
        self.ba = self.create_ambassador(user, is_active=True)

    def _shift(self, *, hours_ago, late=None, recap_after=None, source="assign", approved=True):
        start = self.now - timedelta(hours=hours_ago)
        end = start + timedelta(hours=3)
        event = self.create_event(
            name="Demo", tenant=self.tenant, address="1 St", date=start,
            start_time=start, end_time=end,
        )
        AmbassadorEvent.objects.create(
            ambassador=self.ba, event=event, tenant=self.tenant, is_approved=approved,
            source=source, created_by=self.sys,
        )
        if late is not None:
            Attendance.objects.create(
                ambassador=self.ba, event=event, source=self.clock_in,
                clock_time=start + timedelta(minutes=late), created_by=self.sys,
            )
        if recap_after is not None:
            recap = Recap.objects.create(name="R", event=event, created_by=self.sys)
            Recap.objects.filter(pk=recap.pk).update(
                created_at=end + timedelta(hours=recap_after)
            )

    def test_counts(self):
        self._shift(hours_ago=72, late=5, recap_after=2)
        self._shift(hours_ago=96, late=25, recap_after=40)
        self._shift(hours_ago=120, late=0)            # recap never came
        self._shift(hours_ago=140)                    # never checked in
        self._shift(hours_ago=10, late=0)             # recap not due yet
        self._shift(hours_ago=80, late=0, recap_after=1, source="walkup")
        self._shift(hours_ago=80, late=0, approved=False)
        self._shift(hours_ago=24 * 60, late=0)        # outside the window

        out = field_reliability(self.tenant.id, 30, now=self.now)
        assert out == {
            "days": 30, "scheduled_shifts": 5, "checked_in_shifts": 4,
            "on_time_check_ins": 3, "demos_due_recap": 4, "recaps_within_day": 2,
            "recaps_missing": 1,
        }

    def test_nothing_measured(self):
        assert field_reliability(self.tenant.id, 30)["scheduled_shifts"] == 0

    @pytest.mark.asyncio
    async def test_staff_only(self):
        from asgiref.sync import sync_to_async

        await sync_to_async(self._shift)(hours_ago=72, late=5, recap_after=2)
        for role, email, seen in (
            ("spark_admin", "rel_admin@t.com", True),
            ("client", "rel_client@t.com", False),
        ):
            user = await sync_to_async(self.create_user)(
                username=email, email=email, role=self.roles[role]
            )
            await sync_to_async(self.create_tenanted_user)(user=user, tenant=self.tenant)
            res = await self._execute_query_authenticated(
                query=QUERY, user=user, endpoint_path=self.endpoint_path,
                variables={"t": str(self.tenant.id), "d": 30},
            )
            data = (res.data or {}).get("fieldReliability")
            assert (data is not None) is seen, res.errors
            if data is not None:
                assert data["onTimeCheckIns"] == data["recapsWithinDay"] == 1

    def test_demo_completion_steps_and_client_wait(self):
        self._shift(hours_ago=72, late=5, recap_after=2)      # filed, approved
        self._shift(hours_ago=96, late=5, recap_after=2)      # filed, approved
        self._shift(hours_ago=120, late=5, recap_after=2)     # filed, waiting
        self._shift(hours_ago=130, late=5)                    # worked, no recap
        self._shift(hours_ago=140)                            # nobody came
        self._shift(hours_ago=1, late=0)                      # still running
        self._shift(hours_ago=24 * 60, late=0, recap_after=1)  # outside the window
        recaps = list(Recap.objects.order_by("-event__start_time"))[:3]
        Recap.objects.update(products_sold=1)
        for recap, wait in zip(recaps[:2], (10, 30)):
            Recap.objects.filter(pk=recap.pk).update(
                approved=True, approved_at=recap.event.end_time + timedelta(hours=wait)
            )

        assert demo_completion(self.tenant.id, 30, now=self.now) == {
            "days": 30, "booked": 5, "worked": 4, "filed": 3, "approved": 2,
            "client_wait_hours": 20.0, "client_wait_demos": 2,
        }

    def test_completion_counts_a_recap_without_a_check_in_as_worked(self):
        self._shift(hours_ago=72, recap_after=2)
        Recap.objects.update(products_sold=1)
        out = demo_completion(self.tenant.id, 30, now=self.now)
        assert (out["worked"], out["filed"], out["client_wait_hours"]) == (1, 1, None)

    @pytest.mark.asyncio
    async def test_completion_is_staff_only(self):
        from asgiref.sync import sync_to_async

        await sync_to_async(self._shift)(hours_ago=72, late=5)
        for role, email, seen in (
            ("spark_admin", "dc_admin@t.com", True),
            ("client", "dc_client@t.com", False),
        ):
            user = await sync_to_async(self.create_user)(
                username=email, email=email, role=self.roles[role]
            )
            await sync_to_async(self.create_tenanted_user)(user=user, tenant=self.tenant)
            res = await self._execute_query_authenticated(
                query="query($t: ID) { demoCompletion(tenantId: $t) { booked worked } }",
                user=user, endpoint_path=self.endpoint_path,
                variables={"t": str(self.tenant.id)},
            )
            data = (res.data or {}).get("demoCompletion")
            assert (data is not None) is seen, res.errors
