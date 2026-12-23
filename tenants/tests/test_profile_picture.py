"""The profile picture on request cards and other records."""

from __future__ import annotations

import pytest
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from utils.tests.media_links import STORE, opens_now, turn_on

REQUESTS = """
query Requests($tenantId: ID) {
  requests(first: 5, filters: { tenantId: $tenantId }) {
    edges { node { uuid createdBy { firstName image { url name } } } }
  }
}
"""

ONE_REQUEST = """
query Request($uuid: ID!) {
  request(uuid: $uuid) { createdBy { firstName image { url name } } }
}
"""


@pytest.mark.django_db(transaction=True)
class TestProfilePicture(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        turn_on(settings)
        self.schema = schema_clients
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Card Brand", slug="card-brand")
        self.member = self.create_user(
            username="member@card.test", email="member@card.test",
            role=roles["client"], first_name="Mia", last_name="Member",
        )
        self.create_tenanted_user(self.member, self.tenant)
        self.location = event_models.Location.objects.create(
            name="Austin", code="AUS", zip="78701", created_by=self.get_system_user()
        )
        self.request = self.create_request(
            name="Fall push", date=timezone.now(), address="1 Main St",
            client=self.create_client("Client", "c@card.test", self.tenant),
            distributor=self.create_distributor(
                name="Dist", email="d@card.test", location=self.location,
                tenant=self.tenant,
            ),
            retailer=self.create_retailer(
                name="Store", address="1 Main St", store_contact="",
                location=self.location, tenant=self.tenant,
            ),
            request_type=self.create_request_type("Sampling", self.tenant),
            tenant=self.tenant,
        )
        event_models.Request.objects.filter(pk=self.request.pk).update(
            created_by=self.member
        )

    async def _pictures(self, stored):
        from asgiref.sync import sync_to_async

        await sync_to_async(
            type(self.member).objects.filter(pk=self.member.pk).update
        )(image=stored)
        shown = []
        for query, variables in (
            (REQUESTS, {"tenantId": str(self.tenant.id)}),
            (ONE_REQUEST, {"uuid": str(self.request.uuid)}),
        ):
            result = await self._execute_mutation(
                query, variables, "/api/v1/graphql/clients", user=self.member
            )
            assert not result.errors, result.errors
            rows = (
                [e["node"] for e in result.data["requests"]["edges"]]
                if "requests" in result.data
                else [result.data["request"]]
            )
            assert [r["createdBy"]["firstName"] for r in rows] == ["Mia"]
            shown.append(rows[0]["createdBy"]["image"])
        return shown

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key",
        ["users/1712_me.jpg", "users/images/me.jpg", "uploads/me.jpg",
         "ba/headshot/me.jpg"],
    )
    async def test_picture_opens_through_a_protected_link(self, key):
        for stored in (key, STORE + key):
            for picture in await self._pictures(stored):
                assert opens_now(picture["url"]) == key
                assert picture["name"] == stored

    @pytest.mark.asyncio
    async def test_other_values_get_no_link(self):
        for stored in (
            "documents/w9.pdf",
            "ba/resume/cv.pdf",
            STORE + "recap_files/slip.jpg",
            "https://elsewhere.example/me.jpg",
        ):
            for picture in await self._pictures(stored):
                assert "/media/o/" not in picture["url"]

    @pytest.mark.asyncio
    async def test_no_picture(self):
        for stored in (None, ""):
            assert await self._pictures(stored) == [None, None]
