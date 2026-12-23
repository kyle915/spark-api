"""Bulk approve + mark-shared — same tenant gate as single-row approve."""

from datetime import datetime, timedelta, timezone as _tz
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from ambassadors.models import FileType
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps import models as recap_models

BULK_APPROVE = """
mutation BulkApprove(
  $recapIds: [ID!], $customIds: [ID!], $approved: Boolean!, $onlyClean: Boolean! = false
) {
  bulkApproveRecaps(input: {
    recapIds: $recapIds
    customRecapIds: $customIds
    approved: $approved
    onlyClean: $onlyClean
  }) {
    success
    message
    updatedCount
    skippedCount
  }
}
"""

MARK_SHARED = """
mutation MarkShared($recapIds: [ID!], $customIds: [ID!]) {
  markRecapsShared(input: {
    recapIds: $recapIds
    customRecapIds: $customIds
  }) {
    success
    message
    updatedCount
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestBulkApproveRecaps(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Girl Beer Bulk")
        self.other_tenant = self.create_tenant(name="Other Bulk")
        self.spark_admin = self.create_user(
            username="admin-bulk-recap",
            email="admin-bulk-recap@test.com",
            role=self.roles["spark_admin"],
        )
        self.client_user = self.create_user(
            username="client-bulk-recap",
            email="client-bulk-recap@test.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        now = datetime.now(_tz.utc)
        self.event = self.create_event(
            name="Bulk event",
            tenant=self.tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        self.other_event = self.create_event(
            name="Foreign bulk event",
            tenant=self.other_tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        self.file_type = FileType.objects.create(
            name="image", created_by=self.system_user
        )

    def _make_recap(self, event, approved=False):
        return recap_models.Recap.objects.create(
            name="Legacy recap",
            approved=approved,
            event=event,
            created_by=self.system_user,
            updated_by=self.system_user,
        )

    @pytest.mark.asyncio
    async def test_admin_can_bulk_approve_same_tenant(self):
        recap = await sync_to_async(self._make_recap)(self.event)
        result = await self._execute_mutation_authenticated(
            BULK_APPROVE,
            {
                "recapIds": [str(recap.id)],
                "customIds": [],
                "approved": True,
            },
            self.spark_admin,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        payload = result.data["bulkApproveRecaps"]
        assert payload["success"] is True, payload
        assert payload["updatedCount"] == 1
        refreshed = await sync_to_async(recap_models.Recap.objects.get)(id=recap.id)
        assert refreshed.approved is True

    @pytest.mark.asyncio
    async def test_client_cannot_bulk_approve_other_tenant(self):
        recap = await sync_to_async(self._make_recap)(self.other_event)
        result = await self._execute_mutation_authenticated(
            BULK_APPROVE,
            {
                "recapIds": [str(recap.id)],
                "customIds": [],
                "approved": True,
            },
            self.client_user,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        payload = result.data["bulkApproveRecaps"]
        assert payload["success"] is False, payload
        refreshed = await sync_to_async(recap_models.Recap.objects.get)(id=recap.id)
        assert refreshed.approved is False

    @pytest.mark.asyncio
    async def test_one_bad_id_does_not_hide_the_rest(self):
        """The count is what actually moved, and the failure is reported."""
        ok_one = await sync_to_async(self._make_recap)(self.event)
        ok_two = await sync_to_async(self._make_recap)(self.event)
        result = await self._execute_mutation_authenticated(
            BULK_APPROVE,
            {
                "recapIds": [str(ok_one.id), "999999", str(ok_two.id)],
                "customIds": [],
                "approved": True,
            },
            self.spark_admin,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        payload = result.data["bulkApproveRecaps"]
        assert payload["success"] is False, payload
        assert payload["updatedCount"] == 2
        assert payload["message"]
        for recap in (ok_one, ok_two):
            refreshed = await sync_to_async(recap_models.Recap.objects.get)(id=recap.id)
            assert refreshed.approved is True

    @pytest.mark.asyncio
    async def test_client_mixed_selection_counts_only_their_own(self):
        """Brand clients cannot flip Recap.approved via bulkApproveRecaps;
        they use submitRecapClientSignoff instead."""
        mine = await sync_to_async(self._make_recap)(self.event)
        foreign = await sync_to_async(self._make_recap)(self.other_event)
        result = await self._execute_mutation_authenticated(
            BULK_APPROVE,
            {
                "recapIds": [str(foreign.id), str(mine.id)],
                "customIds": [],
                "approved": True,
            },
            self.client_user,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        payload = result.data["bulkApproveRecaps"]
        assert payload["success"] is False
        assert payload["updatedCount"] == 0
        assert not (
            await sync_to_async(recap_models.Recap.objects.get)(id=mine.id)
        ).approved
        assert not (
            await sync_to_async(recap_models.Recap.objects.get)(id=foreign.id)
        ).approved

    @pytest.mark.asyncio
    async def test_admin_can_mark_shared(self):
        recap = await sync_to_async(self._make_recap)(self.event)
        result = await self._execute_mutation_authenticated(
            MARK_SHARED,
            {"recapIds": [str(recap.id)], "customIds": []},
            self.spark_admin,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        payload = result.data["markRecapsShared"]
        assert payload["success"] is True, payload
        refreshed = await sync_to_async(recap_models.Recap.objects.get)(id=recap.id)
        assert refreshed.shared_at is not None

    def _three_of_each(self):
        """Waiting, approved and archived, for both recap kinds."""
        now = datetime.now(_tz.utc)
        template = recap_models.CustomRecapTemplate.objects.create(
            name="Bulk template",
            event_type=self.create_event_type(name="Sampling", tenant=self.tenant),
            tenant=self.tenant,
            created_by=self.system_user,
        )
        found = {}
        states: dict[str, dict[str, Any]] = {
            "waiting": {},
            "approved": {"approved": True},
            "archived": {"archived_at": now, "archive_reason": "parked"},
        }
        for state, fields in states.items():
            legacy = self._make_recap(self.event)
            custom = recap_models.CustomRecap.objects.create(
                name="Custom recap",
                event=self.event,
                tenant=self.tenant,
                custom_recap_template=template,
                created_by=self.system_user,
                updated_by=self.system_user,
            )
            for recap in (legacy, custom):
                type(recap).objects.filter(pk=recap.pk).update(**fields)
            found[state] = (legacy, custom)
        return found

    async def _approve(self, found, *, only_clean):
        with (
            patch(
                "recaps.review_triage.recap_review_triage",
                return_value={"label": "clean"},
            ),
            patch("recaps.mutations._kick_recap_approved_notify") as told,
        ):
            result = await self._execute_mutation_authenticated(
                BULK_APPROVE,
                {
                    "recapIds": [str(legacy.id) for legacy, _ in found.values()],
                    "customIds": [str(custom.id) for _, custom in found.values()],
                    "approved": True,
                    "onlyClean": only_clean,
                },
                self.spark_admin,
                self.endpoint_path,
            )
        assert result.errors is None, result.errors
        payload = result.data["bulkApproveRecaps"]
        assert payload["success"] is True, payload
        return payload, told

    async def _now(self, recap):
        return await type(recap).objects.aget(pk=recap.pk)

    @pytest.mark.asyncio
    async def test_approve_clean_leaves_approved_and_archived_recaps(self):
        found = await sync_to_async(self._three_of_each)()
        payload, told = await self._approve(found, only_clean=True)
        assert (payload["updatedCount"], payload["skippedCount"]) == (2, 4)
        assert told.call_count == 2
        for kind in (0, 1):
            assert (await self._now(found["waiting"][kind])).approved is True
            approved = found["approved"][kind]
            assert (await self._now(approved)).updated_at == approved.updated_at
            archived = await self._now(found["archived"][kind])
            assert archived.approved is False
            assert archived.archived_at is not None and archived.archive_reason == "parked"

    @pytest.mark.asyncio
    async def test_approve_selected_still_takes_every_recap_picked(self):
        found = await sync_to_async(self._three_of_each)()
        payload, _told = await self._approve(found, only_clean=False)
        assert (payload["updatedCount"], payload["skippedCount"]) == (6, 0)
        for pair in found.values():
            for recap in pair:
                recap = await self._now(recap)
                assert recap.approved is True and recap.archived_at is None
