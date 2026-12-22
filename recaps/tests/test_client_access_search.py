"""Searching by an ambassador's name: only what the login is shown matches."""

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from recaps import models
from tenants.models import User
from utils.tests.client_access_base import ClientAccessCase

LISTS = """query L($recaps: RecapFiltersInput, $custom: CustomRecapFiltersInput,
                    $counts: CustomRecapFiltersInput) {
  recaps(filters: $recaps) { totalCount edges { node { name } } }
  customRecaps(filters: $custom) { totalCount edges { node { name } } }
  recapTypeCounts(filters: $counts) { total }
}"""
USERS = """query U($filters: UserFiltersInput) {
  users(filters: $filters, first: 50) { edges { node {
    uuid firstName lastName email
  } } }
}"""

HIDDEN = ("Zimmerman", "immer", "quinn.private", "312-555-0142")


@pytest.mark.django_db(transaction=True)
class TestNameSearch(ClientAccessCase):
    def _recaps(self):
        template = models.CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        people: list[dict] = [
            {"ambassador": self.ba},
            {"external_ba_name": "Tess Vandermeer"},
            {"external_ba_name": "Rosa Lund"},
        ]
        for person in people:
            shared = {
                "event": self.event_1, "approved": True, "created_by": self.staff,
                "updated_by": self.staff, **person,
            }
            models.Recap.objects.create(name="Recap", **shared)
            models.CustomRecap.objects.create(
                name="Recap", tenant=self.brand_a, custom_recap_template=template,
                **shared,
            )

    async def _found(self, user, name):
        filters = {
            "tenantId": to_base64("TenantType", self.brand_a.id),
            "ambassadorName": name,
        }
        data = await self.ask(
            user, LISTS, recaps=filters, custom=filters, counts=filters
        )
        rows = {
            data["recaps"]["totalCount"], len(data["recaps"]["edges"]),
            data["customRecaps"]["totalCount"], len(data["customRecaps"]["edges"]),
        }
        assert len(rows) == 1, data
        count = rows.pop()
        assert data["recapTypeCounts"]["total"] == 2 * count
        return count

    @pytest.mark.asyncio
    async def test_recaps_by_ambassador_name(self):
        await sync_to_async(self._recaps)()
        for user in (self.client_a, self.distributor_user):
            for typed in ("quinn", "Quinn Z.", " Tess V.", "tess", "Rosa L."):
                assert await self._found(user, typed) == 1, typed
            for typed in ("Zimmerman", "immer", "Vandermeer", "und", "q@test.com",
                          "312-555-0142"):
                assert await self._found(user, typed) == 0, typed
            # A full name is read as "First L.": right and wrong ones look alike.
            for typed in ("Quinn Zimmerman", "Quinn Zane", "Tess Vandermeer", "Tess Vole"):
                assert await self._found(user, typed) == 1, typed
        for typed in ("Zimmerman", "quinn zimm", "Vandermeer", "Lund"):
            assert await self._found(self.staff, typed) == 1, typed
        assert await self._found(self.staff, "Quinn Zane") == 0

    @pytest.mark.asyncio
    async def test_the_name_typed_into_one_box(self):
        await sync_to_async(self._recaps)()
        await sync_to_async(User.objects.filter(pk=self.ba_user.pk).update)(
            first_name="Quinn Zimmerman", last_name=""
        )
        assert await self._found(self.client_a, "Zimmerman") == 0
        assert await self._found(self.client_a, "Quinn Z.") == 1

    @pytest.mark.asyncio
    async def test_users_by_name_and_email(self):
        ba, mate = str(self.ba_user.uuid), str(self.client_a.uuid)
        await sync_to_async(User.objects.filter(pk=self.client_a.pk).update)(
            first_name="Marta", last_name="Quist"
        )

        async def found(user, **filters):
            data = await self.ask(user, USERS, filters=filters)
            return {edge["node"]["uuid"] for edge in data["users"]["edges"]}

        for user in (self.client_a, self.distributor_user):
            for typed in HIDDEN:
                for field in ("name", "email", "search"):
                    seen = await found(user, **{field: typed})
                    assert ba not in seen, (field, typed)
            for typed in ("quinn", "Quinn Z.", "Quinn Zane"):
                assert await found(user, name=typed) == {ba}
                assert await found(user, search=typed) == {ba}
            # Teammates are shown in full, so they are found in full.
            assert await found(user, name="quist") == {mate}
            assert await found(user, search=self.client_a.email) == {mate}
            assert await found(user, email=self.client_a.email) == {mate}
        for field, typed in (
            ("name", "Zimmerman"), ("search", "zimmer"), ("email", "quinn.private"),
            ("search", "quinn.private"),
        ):
            assert ba in await found(self.staff, **{field: typed})
