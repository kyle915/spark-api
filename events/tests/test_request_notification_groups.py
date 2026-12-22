"""A notification group that covers a request's location hears about the
request, and never stands in the way of approving it."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from events import models as em
from events.envelopes import (
    RequestCreatedNotificationMailer,
    RequestorRequestApprovedMailer,
)
from events.mutations import (
    _notify_notification_group_users_for_request,
    _notify_notification_group_users_for_request_created,
)
from events.tests.base import EventsGraphQLTestCase
from utils.mailer import Mailer
from utils.sheets_mirror import suppress_sheet_mirror

APPROVE = """
mutation Approve($id: ID!) {
  approveRequest(input: { id: $id }) { success message event { uuid } }
}
"""
MEMBER = "group.member@brand.test"


@pytest.fixture
def sent():
    envelopes = []

    def _capture(self, *args, **kwargs):
        envelopes.append((type(self), self.envelope()))

    with patch.object(Mailer, "send", autospec=True, side_effect=_capture):
        yield envelopes


def _to_group(sent, mailer):
    return [e for kind, e in sent if kind is mailer and MEMBER in e.to_emails]


@pytest.mark.django_db(transaction=True)
class TestRequestNotificationGroups(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self):
        from config.schema_spark import schema_spark

        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql"
        roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Group Brand", slug="group-brand")
        self.users = {}
        for role, email in (
            ("spark_admin", "ops@test.com"), ("client", "client@brand.test"),
        ):
            self.users[role] = self.create_user(
                username=email, email=email, role=roles[role]
            )
            self.create_tenanted_user(user=self.users[role], tenant=self.tenant)
        self.member = self.create_user(
            username=MEMBER, email=MEMBER, role=roles["client"]
        )
        self.create_tenanted_user(user=self.member, tenant=self.tenant)

        self.pending = self.create_request_status(
            name="Pending", tenant=self.tenant, slug="pending", is_default=True
        )
        self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved", create_event=True
        )
        self.create_event_status(
            name="Approved", tenant=self.tenant, slug="approved", is_default=True
        )
        self.create_event_type(name="In Store", tenant=self.tenant)
        self.request_type = self.create_request_type(
            name="Sampling", tenant=self.tenant
        )
        self.state = em.State.objects.create(
            name="Texas", code="TX", created_by=self.sys
        )
        self.location = em.Location.objects.create(
            name="Austin", state=self.state, created_by=self.sys
        )
        self.retailer = self.create_retailer(
            "Store 1", "1 Main St", "", self.location, self.tenant
        )

    def _group(self, *, by_state):
        group = em.NotificationGroup.objects.create(
            name="Texas team", state=by_state, created_by=self.sys
        )
        em.NotificationGroupLocation.objects.create(
            notification_group=group, location=self.location, state=self.state,
            created_by=self.sys,
        )
        em.NotificationGroupUser.objects.create(
            notification_group=group, user=self.member, created_by=self.sys
        )

    def _request(self):
        return em.Request.objects.create(
            name="Demo", address="1 Main St", tenant=self.tenant,
            status=self.pending, request_type=self.request_type,
            retailer=self.retailer, created_by=self.sys,
            start_time=datetime(2027, 1, 5, 10, tzinfo=timezone.utc),
            end_time=datetime(2027, 1, 5, 14, tzinfo=timezone.utc),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("by_state", [False, True])
    @pytest.mark.parametrize("role", ["spark_admin", "client"])
    async def test_approval_goes_through_and_the_group_hears(
        self, sent, role, by_state
    ):
        await sync_to_async(self._group)(by_state=by_state)
        request = await sync_to_async(self._request)()
        result = await self._execute_mutation_authenticated(
            APPROVE, {"id": str(request.id)}, user=self.users[role]
        )
        assert result.errors is None, result.errors
        payload = result.data["approveRequest"]
        assert payload["success"] is True, payload["message"]
        assert payload["event"]
        await sync_to_async(request.refresh_from_db)()
        assert await sync_to_async(lambda: request.status.slug)() == "approved"
        assert await em.Event.objects.filter(request_id=request.id).acount() == 1
        assert len(_to_group(sent, RequestorRequestApprovedMailer)) == 1

    @pytest.mark.asyncio
    async def test_approval_goes_through_without_the_sheet_copy(self, sent):
        # Saving a request normally copies it to the tracker, which loads its
        # brand. The group email must not depend on that.
        await sync_to_async(self._group)(by_state=False)
        request = await sync_to_async(self._request)()
        with suppress_sheet_mirror():
            result = await self._execute_mutation_authenticated(
                APPROVE, {"id": str(request.id)}, user=self.users["client"]
            )
        payload = result.data["approveRequest"]
        assert payload["success"] is True, payload["message"]
        assert len(_to_group(sent, RequestorRequestApprovedMailer)) == 1

    @pytest.mark.asyncio
    async def test_no_group_sends_no_group_email(self, sent):
        request = await sync_to_async(self._request)()
        result = await self._execute_mutation_authenticated(
            APPROVE, {"id": str(request.id)}, user=self.users["client"]
        )
        assert result.data["approveRequest"]["success"] is True
        assert not _to_group(sent, RequestorRequestApprovedMailer)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "notify, mailer",
        [
            (
                _notify_notification_group_users_for_request,
                RequestorRequestApprovedMailer,
            ),
            (
                _notify_notification_group_users_for_request_created,
                RequestCreatedNotificationMailer,
            ),
        ],
    )
    async def test_a_request_loaded_without_its_brand(self, sent, notify, mailer):
        await sync_to_async(self._group)(by_state=False)
        pk = (await sync_to_async(self._request)()).pk
        request = await em.Request.objects.aget(pk=pk)
        location = await em.Location.objects.select_related("state").aget(
            pk=self.location.pk
        )
        await notify(request, location)
        assert len(_to_group(sent, mailer)) == 1
