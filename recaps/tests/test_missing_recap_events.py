"""
Tests for the missing-recap surface — query + nudge + reassign.

Covers:
- `missingRecapEvents` query returns events whose end_time is in the
  past and have no recap; excludes events that have a recap; respects
  the lookbackDays window; populates assigned ambassadors per row.
- `nudgeAmbassadorForRecap` mutation fires the push (mocked) on a
  valid AmbassadorEvent; refuses to push when the event already has
  a recap (idempotency guard).
- `reassignRecapEvent` mutation moves a recap to a new event in the
  same tenant; rejects cross-tenant moves.

The tests stub `send_push_to_user` so they don't try to hit the live
Expo relay during a test run.
"""

import pytest
from datetime import datetime, timedelta, timezone as _tz
from unittest.mock import AsyncMock, patch
from asgiref.sync import sync_to_async

from ambassadors.models import AmbassadorEvent
from recaps.models import Recap
from ambassadors.tests.base import AmbassadorsGraphQLTestCase


MISSING_QUERY = """
query Missing($lookbackDays: Int!) {
  missingRecapEvents(lookbackDays: $lookbackDays) {
    eventUuid
    eventName
    hoursOverdue
    assignedAmbassadors {
      ambassadorEventUuid
      name
      isApproved
      lastNudgedAt
      lastNudgeChannel
    }
  }
}
"""

NUDGE_MUTATION = """
mutation Nudge($input: NudgeAmbassadorForRecapInput!) {
  nudgeAmbassadorForRecap(input: $input) {
    success
    message
    devicesNotified
    lastNudgedAt
    lastNudgeChannel
  }
}
"""

REASSIGN_MUTATION = """
mutation Reassign($input: ReassignRecapEventInput!) {
  reassignRecapEvent(input: $input) {
    success
    message
    recap {
      id
      event {
        id
      }
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestMissingRecapEvents(AmbassadorsGraphQLTestCase):
    """Coverage for the admin-facing `missingRecapEvents` query."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"
        self.tenant = self.create_tenant(name="Missing Recap Tenant")
        self.admin = self.create_user(
            username="admin-missing",
            email="admin-missing@test.com",
            role=self.roles["spark_admin"],
        )
        self.ba_user = self.create_user(
            username="ba-missing",
            email="ba-missing@test.com",
            role=self.roles["ambassador"],
        )
        self.ambassador = self.create_ambassador(self.ba_user)

    def _past_event(self, *, hours_ago: int = 4, name: str = "Past shift"):
        end = datetime.now(_tz.utc) - timedelta(hours=hours_ago)
        # Event spans [end-4h, end] — typical 4-hour sampling slot.
        return self.create_event(
            name=name,
            tenant=self.tenant,
            date=end,
            start_time=end - timedelta(hours=4),
            end_time=end,
        )

    def _ba_event(self, event, *, is_approved: bool = True):
        return AmbassadorEvent.objects.create(
            ambassador=self.ambassador,
            event=event,
            tenant=self.tenant,
            is_approved=is_approved,
            created_by=self.admin,
        )

    @pytest.mark.asyncio
    async def test_returns_past_events_without_a_recap(self):
        ev = await sync_to_async(self._past_event)(hours_ago=2, name="Solo")
        await sync_to_async(self._ba_event)(ev)

        result = await self._execute_mutation(
            MISSING_QUERY,
            {"lookbackDays": 30},
            self.endpoint_path,
            user=self.admin,
        )
        assert result.errors is None, f"errored: {result.errors}"
        rows = result.data["missingRecapEvents"]
        assert len(rows) == 1
        assert rows[0]["eventName"] == "Solo"
        assert rows[0]["hoursOverdue"] is not None
        assert rows[0]["hoursOverdue"] >= 2
        ba_rows = rows[0]["assignedAmbassadors"]
        assert len(ba_rows) == 1
        assert ba_rows[0]["isApproved"] is True

    @pytest.mark.asyncio
    async def test_a_brand_user_only_ever_sees_their_own_brands_events(self):
        """Being logged in is not enough. With no tenant id a brand user gets
        their own brands, never every brand; another brand's id is refused."""
        scoped_query = """
        query Missing($tenantId: ID) {
          missingRecapEvents(lookbackDays: 30, tenantId: $tenantId) {
            eventName
            assignedAmbassadors { name }
          }
        }
        """

        def seed():
            other = self.create_tenant(name="Somebody Else's Brand")
            mine = self._past_event(hours_ago=2, name="Mine")
            self._ba_event(mine)
            end = datetime.now(_tz.utc) - timedelta(hours=3)
            theirs = self.create_event(
                name="Theirs", tenant=other, date=end,
                start_time=end - timedelta(hours=4), end_time=end,
            )
            AmbassadorEvent.objects.create(
                ambassador=self.ambassador, event=theirs, tenant=other,
                is_approved=True, created_by=self.admin,
            )
            client = self.create_user(
                username="client-missing", email="client-missing@test.com",
                role=self.roles["client"],
            )
            self.create_tenanted_user(client, self.tenant)
            return client, other

        client, other = await sync_to_async(seed)()

        # Staff still see every brand.
        staff = await self._execute_mutation(
            scoped_query, {"tenantId": None}, self.endpoint_path, user=self.admin
        )
        assert {r["eventName"] for r in staff.data["missingRecapEvents"]} == {"Mine", "Theirs"}

        # The brand user sees only their own, with or without an id.
        own = await self._execute_mutation(
            scoped_query, {"tenantId": None}, self.endpoint_path, user=client
        )
        assert own.errors is None, own.errors
        assert [r["eventName"] for r in own.data["missingRecapEvents"]] == ["Mine"]

        refused = await self._execute_mutation(
            scoped_query, {"tenantId": str(other.id)}, self.endpoint_path, user=client
        )
        assert refused.errors is not None
        assert "Not allowed" in str(refused.errors[0])

        # And another brand's summary numbers are refused the same way.
        summary = await self._execute_mutation(
            "query($t: ID){ executiveSummary(tenantId: $t){ tenantName recapCount } }",
            {"t": str(other.id)}, self.endpoint_path, user=client,
        )
        assert summary.errors is not None
        assert "Not allowed" in str(summary.errors[0])

    @pytest.mark.asyncio
    async def test_excludes_events_with_a_recap(self):
        ev = await sync_to_async(self._past_event)(name="Already filed")
        await sync_to_async(self._ba_event)(ev)
        # Filed = submitted content, not a blank clock-out stub.
        await sync_to_async(Recap.objects.create)(
            name="filed",
            event=ev,
            ambassador=self.ambassador,
            created_by=self.admin,
            products_sold=6,
        )

        result = await self._execute_mutation(
            MISSING_QUERY,
            {"lookbackDays": 30},
            self.endpoint_path,
            user=self.admin,
        )
        assert result.errors is None
        assert result.data["missingRecapEvents"] == []

    @pytest.mark.asyncio
    async def test_sidebar_recaps_due_badge_agrees_with_this_list(self):
        """The sidebar "Recaps due" badge links to this list, so it must be
        the number of rows on it. One fixture, every case the two used to
        disagree on."""
        from ambassadors.models import Attendance, Source
        from events import models as em
        from events.admin_payloads import (
            compute_sidebar_request_counts,
            scoped_requests,
        )
        from recaps.models import CustomRecap, CustomRecapTemplate

        def _build():
            now = datetime.now(_tz.utc)
            rt = em.RequestType.objects.create(
                name="Retail Sampling", tenant=self.tenant, created_by=self.admin
            )

            def _request(name, **kwargs):
                return em.Request.objects.create(
                    name=name,
                    address="1 Main St",
                    request_type=rt,
                    tenant=self.tenant,
                    created_by=self.admin,
                    date=now - timedelta(days=1),
                    **kwargs,
                )

            # DUE: wrapped, and all it has is an empty clock-out stub.
            stub_ev = self._past_event(hours_ago=20, name="Stub only")
            em.Event.objects.filter(id=stub_ev.id).update(
                request=_request("Stub only")
            )
            Recap.objects.create(
                name="stub",
                event=stub_ev,
                ambassador=self.ambassador,
                created_by=self.admin,
            )
            # DUE: ended two hours ago, today. The old count only looked at
            # request dates before today.
            self._past_event(hours_ago=2, name="Ended today")
            # DUE: a walk-in. No request, no end_time; last punch long ago.
            walkin = self.create_event(
                name="Walk-in", tenant=self.tenant, date=now - timedelta(hours=9)
            )
            source, _ = Source.objects.get_or_create(name="clock_out")
            Attendance.objects.create(
                ambassador=self.ambassador,
                event=walkin,
                source=source,
                clock_time=now - timedelta(hours=8),
            )
            # NOT due: a filed custom recap.
            filed_ev = self._past_event(hours_ago=30, name="Filed")
            em.Event.objects.filter(id=filed_ev.id).update(request=_request("Filed"))
            etype = self.create_event_type("Retail Sampling", self.tenant)
            template = CustomRecapTemplate.objects.create(
                tenant=self.tenant, name="T", event_type=etype, created_by=self.admin
            )
            CustomRecap.objects.create(
                name="Filed",
                event=filed_ev,
                ambassador=self.ambassador,
                tenant=self.tenant,
                custom_recap_template=template,
                created_by=self.admin,
                updated_by=self.admin,
                submitted_at=now,
            )
            # NOT due: the gig was deleted.
            deleted_ev = self._past_event(hours_ago=26, name="Deleted gig")
            em.Event.objects.filter(id=deleted_ev.id).update(
                request=_request("Deleted gig", deleted_at=now)
            )
            # NOT due: wrapped 40 days ago, outside the 30-day window.
            old_end = now - timedelta(days=40)
            self.create_event(
                name="Way old",
                tenant=self.tenant,
                date=old_end,
                start_time=old_end - timedelta(hours=4),
                end_time=old_end,
            )
            # NOT due: scheduled for yesterday but never wrapped (no end
            # time, nobody clocked in). The old count included it.
            never_ev = self.create_event(
                name="Never wrapped",
                tenant=self.tenant,
                date=now - timedelta(days=1),
            )
            em.Event.objects.filter(id=never_ev.id).update(
                request=_request("Never wrapped")
            )
            # Another brand's due shift is not this brand's.
            other = self.create_tenant(name="Other Brand")
            end = now - timedelta(hours=5)
            self.create_event(
                name="Other brand shift",
                tenant=other,
                date=end,
                start_time=end - timedelta(hours=4),
                end_time=end,
            )

        await sync_to_async(_build)()

        result = await self._execute_mutation(
            """
            query Missing($tenantId: ID) {
              missingRecapEvents(lookbackDays: 30, tenantId: $tenantId) {
                eventName
              }
            }
            """,
            {"tenantId": str(self.tenant.id)},
            self.endpoint_path,
            user=self.admin,
        )
        assert result.errors is None, result.errors
        names = sorted(r["eventName"] for r in result.data["missingRecapEvents"])
        assert names == ["Ended today", "Stub only", "Walk-in"]

        badge = await sync_to_async(
            lambda: compute_sidebar_request_counts(
                scoped_requests(self.tenant.id), tenant_id=self.tenant.id
            ).recaps_due
        )()
        assert badge == len(names) == 3

    @pytest.mark.asyncio
    async def test_respects_lookback_days_window(self):
        # 40 days in the past — outside the 30-day window.
        long_ago_end = datetime.now(_tz.utc) - timedelta(days=40)
        old_ev = await sync_to_async(self.create_event)(
            name="Way old",
            tenant=self.tenant,
            date=long_ago_end,
            start_time=long_ago_end - timedelta(hours=4),
            end_time=long_ago_end,
        )
        await sync_to_async(self._ba_event)(old_ev)
        # And a recent one — should be the only row.
        recent = await sync_to_async(self._past_event)(name="Recent")
        await sync_to_async(self._ba_event)(recent)

        result = await self._execute_mutation(
            MISSING_QUERY,
            {"lookbackDays": 30},
            self.endpoint_path,
            user=self.admin,
        )
        assert result.errors is None
        names = [r["eventName"] for r in result.data["missingRecapEvents"]]
        assert "Recent" in names
        assert "Way old" not in names

    @pytest.mark.asyncio
    async def test_excludes_future_events(self):
        # Sanity check: a future event is "not yet ended" so it
        # doesn't belong in the missing list at all.
        future_start = datetime.now(_tz.utc) + timedelta(days=3)
        future_ev = await sync_to_async(self.create_event)(
            name="Future",
            tenant=self.tenant,
            date=future_start,
            start_time=future_start,
            end_time=future_start + timedelta(hours=4),
        )
        await sync_to_async(self._ba_event)(future_ev)

        result = await self._execute_mutation(
            MISSING_QUERY,
            {"lookbackDays": 30},
            self.endpoint_path,
            user=self.admin,
        )
        assert result.errors is None
        assert result.data["missingRecapEvents"] == []

    @pytest.mark.asyncio
    async def test_excludes_upcoming_even_with_stale_past_end_time(self):
        """Reschedule / import can leave end_time in the past while the
        activation date/start is still upcoming. Those must not inflate
        missingRecapEvents or the sidebar recapsDue badge (Famus)."""
        from events.admin_payloads import (
            compute_sidebar_request_counts,
            scoped_requests,
        )
        from recaps.filed import missing_recap_events_queryset

        def seed():
            now = datetime.now(_tz.utc)
            future_start = now + timedelta(days=5)
            # Stale wrap timestamp from before the row was moved forward.
            stale_end = now - timedelta(days=2)
            upcoming = self.create_event(
                name="Upcoming stale end",
                tenant=self.tenant,
                date=future_start,
                start_time=future_start,
                end_time=stale_end,
            )
            self._ba_event(upcoming)
            # Control: a real past wrap still counts.
            past = self._past_event(hours_ago=6, name="Really past")
            self._ba_event(past)
            return upcoming, past

        upcoming, past = await sync_to_async(seed)()

        result = await self._execute_mutation(
            MISSING_QUERY,
            {"lookbackDays": 30},
            self.endpoint_path,
            user=self.admin,
        )
        assert result.errors is None, result.errors
        names = [r["eventName"] for r in result.data["missingRecapEvents"]]
        assert "Really past" in names
        assert "Upcoming stale end" not in names

        def check_qs_and_badge():
            ids = set(
                missing_recap_events_queryset(tenant_id=self.tenant.id).values_list(
                    "id", flat=True
                )
            )
            assert past.id in ids
            assert upcoming.id not in ids
            badge = compute_sidebar_request_counts(
                scoped_requests(self.tenant.id), tenant_id=self.tenant.id
            ).recaps_due
            assert badge == len(ids)
            assert badge >= 1

        await sync_to_async(check_qs_and_badge)()


@pytest.mark.django_db(transaction=True)
class TestNudgeAmbassadorForRecap(AmbassadorsGraphQLTestCase):
    """Coverage for the per-row `nudgeAmbassadorForRecap` mutation."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"
        self.tenant = self.create_tenant(name="Nudge Tenant")
        self.admin = self.create_user(
            username="admin-nudge",
            email="admin-nudge@test.com",
            role=self.roles["spark_admin"],
        )
        self.ba_user = self.create_user(
            username="ba-nudge",
            email="ba-nudge@test.com",
            role=self.roles["ambassador"],
        )
        self.ambassador = self.create_ambassador(self.ba_user)
        end = datetime.now(_tz.utc) - timedelta(hours=4)
        self.event = self.create_event(
            name="Nudge target",
            tenant=self.tenant,
            date=end,
            start_time=end - timedelta(hours=4),
            end_time=end,
        )
        self.ambassador_event = AmbassadorEvent.objects.create(
            ambassador=self.ambassador,
            event=self.event,
            tenant=self.tenant,
            is_approved=True,
            created_by=self.admin,
        )

    @pytest.mark.asyncio
    async def test_fires_push_on_valid_assignment(self):
        # send_push_to_user is awaitable — patch with an AsyncMock
        # that returns 2 (devices-notified) so the success path
        # reports a real number. The mutation imports it function-locally
        # (`from ambassadors.push import send_push_to_user`), so the patch
        # must target ambassadors.push — the module the name is read from
        # at call time.
        with patch(
            "ambassadors.push.send_push_to_user",
            new=AsyncMock(return_value=2),
        ) as mock_push:
            result = await self._execute_mutation(
                NUDGE_MUTATION,
                {
                    "input": {
                        "ambassadorEventUuid": str(self.ambassador_event.uuid),
                    }
                },
                self.endpoint_path,
                user=self.admin,
            )

        assert result.errors is None, f"errored: {result.errors}"
        payload = result.data["nudgeAmbassadorForRecap"]
        assert payload["success"] is True
        assert payload["devicesNotified"] == 2
        assert payload["lastNudgedAt"] is not None
        assert payload["lastNudgeChannel"] == "push"
        mock_push.assert_awaited_once()

        # Stamp lands on AmbassadorEvent so /recaps/missing can show
        # lastNudgedAt and bulk-overdue can skip recent nudges.
        await sync_to_async(self.ambassador_event.refresh_from_db)()
        assert self.ambassador_event.recap_nudge_sent_at is not None

        listed = await self._execute_mutation(
            MISSING_QUERY,
            {"lookbackDays": 30},
            self.endpoint_path,
            user=self.admin,
        )
        assert listed.errors is None
        ba_rows = listed.data["missingRecapEvents"][0]["assignedAmbassadors"]
        assert ba_rows[0]["lastNudgedAt"] is not None
        assert ba_rows[0]["lastNudgeChannel"] == "push"

    @pytest.mark.asyncio
    async def test_refuses_push_when_recap_already_filed(self):
        # Idempotency guard: if a recap already exists for the event
        # we shouldn't fire the "you owe a recap" push.
        await sync_to_async(Recap.objects.create)(
            name="prior",
            event=self.event,
            ambassador=self.ambassador,
            created_by=self.admin,
        )

        with patch(
            "ambassadors.push.send_push_to_user",
            new=AsyncMock(return_value=99),
        ) as mock_push:
            result = await self._execute_mutation(
                NUDGE_MUTATION,
                {
                    "input": {
                        "ambassadorEventUuid": str(self.ambassador_event.uuid),
                    }
                },
                self.endpoint_path,
                user=self.admin,
            )

        assert result.errors is None
        payload = result.data["nudgeAmbassadorForRecap"]
        assert payload["success"] is False
        assert "already filed" in payload["message"].lower()
        mock_push.assert_not_awaited()
        await sync_to_async(self.ambassador_event.refresh_from_db)()
        assert self.ambassador_event.recap_nudge_sent_at is None

    @pytest.mark.asyncio
    async def test_does_not_stamp_when_expo_relay_returns_zero(self):
        # BA has a registered device but Expo swallows the error and
        # returns 0 — must NOT stamp, so cron/admin can retry.
        from ambassadors.models import PushDevice

        await sync_to_async(PushDevice.objects.create)(
            user=self.ba_user,
            token="ExponentPushToken[nudge-relay-fail]",
            platform="ios",
        )
        with patch(
            "ambassadors.push.send_push_to_user",
            new=AsyncMock(return_value=0),
        ) as mock_push:
            result = await self._execute_mutation(
                NUDGE_MUTATION,
                {
                    "input": {
                        "ambassadorEventUuid": str(self.ambassador_event.uuid),
                    }
                },
                self.endpoint_path,
                user=self.admin,
            )

        assert result.errors is None, f"errored: {result.errors}"
        payload = result.data["nudgeAmbassadorForRecap"]
        assert payload["success"] is False
        assert payload["lastNudgedAt"] is None
        assert "push failed" in payload["message"].lower()
        mock_push.assert_awaited_once()
        await sync_to_async(self.ambassador_event.refresh_from_db)()
        assert self.ambassador_event.recap_nudge_sent_at is None

    @pytest.mark.asyncio
    async def test_says_nothing_was_sent_once_the_app_is_retired(self):
        from ambassadors.models import PushDevice
        from django.test import override_settings
        from utils.mobile_app import NO_APP_NUDGE_MESSAGE

        await sync_to_async(PushDevice.objects.create)(
            user=self.ba_user, token="ExponentPushToken[old-phone]", platform="ios"
        )
        with override_settings(MOBILE_APP_ENABLED=False):
            result = await self._execute_mutation(
                NUDGE_MUTATION,
                {"input": {"ambassadorEventUuid": str(self.ambassador_event.uuid)}},
                self.endpoint_path,
                user=self.admin,
            )
        payload = result.data["nudgeAmbassadorForRecap"]
        assert payload["success"] is False
        assert payload["message"] == NO_APP_NUDGE_MESSAGE
        await sync_to_async(self.ambassador_event.refresh_from_db)()
        assert self.ambassador_event.recap_nudge_sent_at is None

    @pytest.mark.asyncio
    async def test_stamps_intentional_no_device_zero(self):
        # No PushDevice row — Expo returns 0 legitimately. Stamp so
        # ops see lastNudgedAt and bulk overdue skips the 12h window;
        # per-row Nudge still re-fires.
        with patch(
            "ambassadors.push.send_push_to_user",
            new=AsyncMock(return_value=0),
        ) as mock_push:
            result = await self._execute_mutation(
                NUDGE_MUTATION,
                {
                    "input": {
                        "ambassadorEventUuid": str(self.ambassador_event.uuid),
                    }
                },
                self.endpoint_path,
                user=self.admin,
            )

        assert result.errors is None, f"errored: {result.errors}"
        payload = result.data["nudgeAmbassadorForRecap"]
        assert payload["success"] is True
        assert payload["devicesNotified"] == 0
        assert payload["lastNudgedAt"] is not None
        assert payload["lastNudgeChannel"] == "push"
        mock_push.assert_awaited_once()
        await sync_to_async(self.ambassador_event.refresh_from_db)()
        assert self.ambassador_event.recap_nudge_sent_at is not None


@pytest.mark.django_db(transaction=True)
class TestReassignRecapEvent(AmbassadorsGraphQLTestCase):
    """Coverage for `reassignRecapEvent` — moving a recap between events."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"
        self.tenant = self.create_tenant(name="Reassign Tenant")
        self.other_tenant = self.create_tenant(name="Other Tenant")
        self.admin = self.create_user(
            username="admin-reassign",
            email="admin-reassign@test.com",
            role=self.roles["spark_admin"],
        )
        self.ba_user = self.create_user(
            username="ba-reassign",
            email="ba-reassign@test.com",
            role=self.roles["ambassador"],
        )
        self.ambassador = self.create_ambassador(self.ba_user)
        now = datetime.now(_tz.utc)
        self.event_a = self.create_event(
            name="Event A",
            tenant=self.tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        self.event_b = self.create_event(
            name="Event B",
            tenant=self.tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        self.recap = Recap.objects.create(
            name="Mis-linked recap",
            event=self.event_a,
            ambassador=self.ambassador,
            created_by=self.admin,
        )

    @pytest.mark.asyncio
    async def test_moves_recap_to_same_tenant_event(self):
        # `resolve_id_to_int` (the helper the mutation uses internally)
        # accepts either a relay-encoded globalId OR a digit string,
        # so passing the raw PK as a string works here.
        result = await self._execute_mutation(
            REASSIGN_MUTATION,
            {
                "input": {
                    "recapId": str(self.recap.id),
                    "eventId": str(self.event_b.id),
                }
            },
            self.endpoint_path,
            user=self.admin,
        )

        assert result.errors is None, f"errored: {result.errors}"
        payload = result.data["reassignRecapEvent"]
        assert payload["success"] is True
        # Reload from DB to verify the change persisted.
        refreshed = await sync_to_async(
            Recap.objects.select_related("event").get
        )(pk=self.recap.id)
        assert refreshed.event_id == self.event_b.id

    @pytest.mark.asyncio
    async def test_rejects_cross_tenant_move(self):
        now = datetime.now(_tz.utc)
        cross_event = await sync_to_async(self.create_event)(
            name="Cross-tenant",
            tenant=self.other_tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )

        result = await self._execute_mutation(
            REASSIGN_MUTATION,
            {
                "input": {
                    "recapId": str(self.recap.id),
                    "eventId": str(cross_event.id),
                }
            },
            self.endpoint_path,
            user=self.admin,
        )

        assert result.errors is None
        payload = result.data["reassignRecapEvent"]
        assert payload["success"] is False
        assert "tenant" in payload["message"].lower()
        # And the original recap should still point at event_a.
        refreshed = await sync_to_async(Recap.objects.get)(pk=self.recap.id)
        assert refreshed.event_id == self.event_a.id
