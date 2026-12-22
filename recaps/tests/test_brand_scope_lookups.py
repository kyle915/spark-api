"""Recap lists each brand keeps for itself: photo categories, sections, goods."""

from unittest.mock import patch

import pytest
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent
from config.schema_mobile import schema_mobile
from events.models import EventType
from recaps import models
from tenants.models import TenantedUser
from utils.tests.client_access_base import ClientAccessCase

# list field, its arguments, single field
LISTS = (
    ("recapSections", "tenantId: $tenant", "recapSection"),
    ("fileRecapCategories", "filters: {tenantId: $tenant}", "fileRecapCategory"),
    ("typeOfGoods", "filters: {tenantId: $tenant}", "typeOfGood"),
)
IMPORT_JOB = """query J { connecteamImportJob(jobId: "job-1") {
  status customRecap { uuid } } }"""


@pytest.mark.django_db(transaction=True)
class TestBrandLists(ClientAccessCase):
    async def _rows(self):
        by = {"created_by": self.staff}
        return {
            single: [
                await model.objects.acreate(name=f"{brand.name} row", tenant=brand, **by)
                for brand in (self.brand_a, self.brand_b)
            ]
            for single, model in (
                ("recapSection", models.RecapSection),
                ("fileRecapCategory", models.FileRecapCategory),
                ("typeOfGood", models.TypeOfGood),
            )
        }

    async def _list(self, user, field, argument, brand=None):
        query = "query L%s { %s%s { totalCount edges { node { name } } } }" % (
            ("($tenant: ID)", field, f"({argument})") if brand else ("", field, "")
        )
        values = {"tenant": str(brand.pk)} if brand else {}
        page = (await self.ask(user, query, **values))[field]
        names = [edge["node"]["name"] for edge in page["edges"]]
        assert page["totalCount"] == len(names)
        return set(names)

    @pytest.mark.asyncio
    async def test_everyone_reads_their_own_brands_rows(self):
        rows = await self._rows()
        # A brand this login used to belong to is no longer theirs.
        await TenantedUser.objects.acreate(
            user=self.client_a, tenant=self.brand_b, is_active=False,
            created_by=self.staff,
        )
        for schema in (self.schema, schema_mobile):
            self.schema = schema
            for field, argument, single in LISTS:
                own, foreign = (row.name for row in rows[single])
                everyone = (
                    self.client_a, self.distributor_user, self.ba_user,
                    self.other_ba_user,
                )
                seen = await self._list(self.client_b, field, argument)
                assert seen == {foreign}, (field, schema is schema_mobile)
                for user in everyone:
                    label = (field, user.email)
                    assert await self._list(user, field, argument) == {own}, label
                    assert await self._list(
                        user, field, argument, self.brand_a) == {own}, label
                    assert await self._list(
                        user, field, argument, self.brand_b) == set(), label
                assert {own, foreign} <= await self._list(self.staff, field, argument)
                assert foreign in await self._list(
                    self.staff, field, argument, self.brand_b)

                one = "query O($uuid: ID) { %s(uuid: $uuid) { name } }" % single
                for user in everyone:
                    for row, seen in zip(rows[single], (True, False)):
                        data = await self.ask(user, one, uuid=str(row.uuid))
                        assert bool(data[single]) is seen, (single, user.email)
                for row in rows[single]:
                    data = await self.ask(self.staff, one, uuid=str(row.uuid))
                    assert data[single] == {"name": row.name}

    @pytest.mark.asyncio
    async def test_a_booking_opens_that_brands_rows_to_the_ambassador(self):
        rows = await self._rows()
        self.schema = schema_mobile
        field, argument, single = LISTS[1]
        await AmbassadorEvent.objects.acreate(
            ambassador=self.ba, event=self.event_b, tenant=self.brand_b,
            is_approved=True, created_by=self.staff,
        )
        foreign = rows[single][1].name
        assert foreign in await self._list(self.ba_user, field, argument, self.brand_b)

    @pytest.mark.asyncio
    async def test_global_ids_and_odd_values_still_answer(self):
        await self._rows()
        query = """query L($tenant: ID!) {
          fileRecapCategories(filters: {tenantId: $tenant}) { edges { node { name } } } }"""
        for value, count in (
            (to_base64("TenantType", self.brand_a.pk), 1),
            ("0", 1),  # the recap form sends this before a brand is picked
        ):
            data = await self.ask(self.client_a, query, tenant=value)
            assert len(data["fileRecapCategories"]["edges"]) == count, value

    @pytest.mark.asyncio
    async def test_an_import_belongs_to_the_recaps_brand(self):
        by = {"created_by": self.staff}
        template = await models.CustomRecapTemplate.objects.acreate(
            name="Form", tenant=self.brand_b, **by,
            event_type=await EventType.objects.acreate(
                name="Demo", tenant=self.brand_b, **by
            ),
        )
        recap = await models.CustomRecap.objects.acreate(
            name="B", tenant=self.brand_b, event=self.event_b,
            custom_recap_template=template, **by,
        )
        payload = {"status": "done", "custom_recap_id": recap.pk}
        with patch(
            "recaps.mutation_parts.connecteam.read_connecteam_job", return_value=payload
        ):
            for user in (self.client_b, self.staff):
                data = await self.ask(user, IMPORT_JOB)
                assert data["connecteamImportJob"] == {
                    "status": "done", "customRecap": {"uuid": str(recap.uuid)},
                }
            for user in (self.client_a, self.distributor_user, self.ba_user):
                data = await self.ask(user, IMPORT_JOB)
                assert data["connecteamImportJob"] is None, user.email
            payload.clear()
            payload["status"] = "running"
            data = await self.ask(self.client_a, IMPORT_JOB)
            assert data["connecteamImportJob"] == {
                "status": "running", "customRecap": None,
            }
