"""Staffing board, shift confirmations and the activity log: who sees what."""

import json
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from events import activity_log
from events.models import EventConfirmation, RequestActivityLog
from tenants.models import TenantedUser
from utils.tests.client_access_base import ClientAccessCase

BOARD = """query B($startDate: String!, $endDate: String!, $tenantId: ID) {
  staffingBoard(startDate: $startDate, endDate: $endDate, tenantId: $tenantId) {
    eventUuid eventId eventName brandName date startTime endTime startLocal
    endLocal address store requestUuid tenantId isStaffed
    assigned {
      ambassadorUuid ambassadorId name isApproved brandCertified certStatus
    }
  }
}"""

CONFIRMATIONS = """query C($tenantId: ID!) {
  upcomingShiftsForConfirmation(tenantId: $tenantId) {
    eventUuid eventName storeName baName baEmail ambassadorEventUuid
  }
  eventConfirmations(tenantId: $tenantId) { uuid baName baEmail storeName }
}"""

SEND = """mutation S($input: SendEventConfirmationInput!) {
  sendEventConfirmation(input: $input) { success message }
}"""

CANCEL = """mutation X($uuid: ID!) {
  cancelEventConfirmationReminders(uuid: $uuid) { success message }
}"""

LOGS = """query L($first: Int = 50, $kind: String) {
  activityLogs(first: $first, kind: $kind) {
    uuid kind summary metadataJson actorEmail actorName createdAt
  }
}"""

REQUEST_LOG = """query Q($uuid: ID) {
  request(uuid: $uuid) {
    id
    activityLog { uuid kind summary actorName actorEmail metadataJson createdAt }
  }
}"""


@pytest.mark.django_db(transaction=True)
class TestStaffingBoardAccess(ClientAccessCase):
    async def _board(self, user):
        day = self.event_1.date.date().isoformat()
        data = await self.ask(user, BOARD, startDate=day, endDate=day)
        return {row["eventUuid"]: row for row in data["staffingBoard"]}

    @pytest.mark.asyncio
    async def test_who_sees_which_names(self):
        first, second, foreign = (
            str(e.uuid) for e in (self.event_1, self.event_2, self.event_b)
        )
        client = await self._board(self.client_a)
        assert set(client) == {first, second}
        assert [b["name"] for b in client[first]["assigned"]] == ["Quinn Z."]
        self.assert_no_private(client)

        assert set(await self._board(self.client_b)) == {foreign}
        distributor = await self._board(self.distributor_user)
        assert set(distributor) == {first}
        self.assert_no_private(distributor)

        staff = await self._board(self.staff)
        assert {first, second, foreign} <= set(staff)
        assert {b["name"] for b in staff[first]["assigned"]} == {
            "Quinn Zimmerman", "Omar Vandermeer",
        }

    @pytest.mark.asyncio
    async def test_a_nameless_ambassador_is_not_shown_by_email(self):
        self.ba_user.first_name = self.ba_user.last_name = ""
        await sync_to_async(self.ba_user.save)()
        board = await self._board(self.client_a)
        assert board[str(self.event_1.uuid)]["assigned"][0]["name"] == "(unnamed)"

    @pytest.mark.asyncio
    async def test_a_switched_off_membership_sees_nothing(self):
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        assert await self._board(self.client_a) == {}


@pytest.mark.django_db(transaction=True)
class TestConfirmationAccess(ClientAccessCase):
    @pytest.mark.asyncio
    async def test_staff_only(self):
        self.event_1.start_time = self.now + (self.now - self.event_1.start_time)
        await sync_to_async(self.event_1.save)()
        row = await EventConfirmation.objects.acreate(
            tenant=self.brand_a, ba_name="Quinn Zimmerman",
            ba_email="quinn.private@test.com", store_name="Store One",
            starts_at=self.event_1.start_time,
        )
        tenant_id = to_base64("TenantType", self.brand_a.id)
        writes: list[tuple[str, dict[str, Any]]] = [
            (SEND, {"input": {
                "tenantId": tenant_id, "baName": "Quinn", "baEmail": "a@b.com",
                "storeName": "Store One", "date": "2030-01-01",
                "startTime": "10:00", "sendNow": False,
            }}),
            (CANCEL, {"uuid": str(row.uuid)}),
        ]
        for user in (self.client_a, self.distributor_user):
            data = await self.ask(user, CONFIRMATIONS, tenantId=tenant_id)
            assert data == {
                "upcomingShiftsForConfirmation": [], "eventConfirmations": [],
            }
            for query, args in writes:
                if user == self.distributor_user:
                    result = await self._execute_mutation(
                        query, args, self.endpoint_path, user=user
                    )
                    assert result.errors[0].message == (
                        "Distributor accounts have read-only access."
                    )
                    continue
                ((_field, answer),) = (await self.ask(user, query, **args)).items()
                assert answer["success"] is False
        assert await EventConfirmation.objects.acount() == 1

        staff = await self.ask(self.staff, CONFIRMATIONS, tenantId=tenant_id)
        assert staff["eventConfirmations"][0]["baEmail"] == "quinn.private@test.com"
        assert {s["baName"] for s in staff["upcomingShiftsForConfirmation"]} == {
            "Quinn Zimmerman"
        }


@pytest.mark.django_db(transaction=True)
class TestActivityLogAccess(ClientAccessCase):
    def _log(self, request, kind, summary, **metadata):
        return RequestActivityLog.objects.create(
            tenant=request.tenant, request=request, kind=kind, summary=summary,
            metadata=metadata, actor_user=self.ba_user,
        )

    def _seed(self):
        who = {"ba_name": "Quinn Zimmerman", "actor_email": "quinn.private@x.com"}
        self._log(self.request_1, "created", "Request created", **who)
        self._log(self.request_1, "ba_invited", "Invited Quinn Zimmerman", **who)
        self._log(self.request_1, "nudge_sent", "Nudged Quinn Zimmerman", **who)
        self._log(self.request_1, "attendance_adjusted", "Quinn Zimmerman in")
        self._log(self.request_1, "recap_filed", "Recap filed by Quinn Zimmerman")
        self._log(self.request_2, "updated", "Updated: address")
        self._log(self.request_b, "created", "Request created for B")

    @pytest.mark.asyncio
    async def test_tenant_feed(self):
        await sync_to_async(self._seed)()

        async def summaries(user, **args):
            rows = (await self.ask(user, LOGS, **args))["activityLogs"]
            if user != self.staff:
                self.assert_no_private(rows)
                assert all(r["actorEmail"] is None for r in rows)
                assert all(json.loads(r["metadataJson"]) == {} for r in rows)
            return {r["summary"] for r in rows}

        assert await summaries(self.client_a) == {
            "Request created", "Recap filed", "Updated: address",
        }
        assert await summaries(self.client_a, kind="ba_invited") == set()
        assert await summaries(self.client_b) == {"Request created for B"}
        assert await summaries(self.distributor_user) == {
            "Request created", "Recap filed",
        }
        assert await summaries(self.ba_user) == set()
        assert "Invited Quinn Zimmerman" in await summaries(self.staff)

    @pytest.mark.asyncio
    async def test_request_timeline(self):
        await sync_to_async(self._seed)()
        uuid = str(self.request_1.uuid)
        for user in (self.client_a, self.distributor_user):
            rows = (await self.ask(user, REQUEST_LOG, uuid=uuid))["request"][
                "activityLog"
            ]
            assert {r["kind"] for r in rows} == {"created", "recap_filed"}
            assert {r["actorName"] for r in rows} == {"Quinn Z."}
            self.assert_no_private(rows)
        staff = await self.ask(self.staff, REQUEST_LOG, uuid=uuid)
        assert len(staff["request"]["activityLog"]) == 5
        assert staff["request"]["activityLog"][0]["actorName"] == "Quinn Zimmerman"

    @pytest.mark.asyncio
    async def test_a_list_of_timelines_checks_the_login_once(self):
        query = """query {
          requests(first: 10) { edges { node { id activityLog { uuid } } } }
        }"""
        with patch.object(
            activity_log, "_load_viewer", wraps=activity_log._load_viewer
        ) as check:
            data = await self.ask(self.client_a, query)
        assert len(data["requests"]["edges"]) == 2
        assert check.call_count == 1
