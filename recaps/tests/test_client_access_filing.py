"""A recap can be filed only on an event of the filer's own.

Filing answers with the event, store and job it was filed on, so filing on
another brand's event was a way to read it.
"""

import base64
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent
from config.schema_mobile import schema_mobile
from recaps.models import (
    CustomRecap,
    CustomRecapTemplate,
    FileType,
    Recap,
    RecapFile,
)
from tenants.models import TenantedUser
from utils.tests.client_access_base import ClientAccessCase
from utils.uploaded_files import upload_name

LEGACY = """mutation C($input: CreateRecapInput!) {
  createRecap(input: $input) {
    success message recap { uuid event { name address } retailer { name } }
  }
}"""
CUSTOM = """mutation C($input: CreateCustomRecapInput!) {
  createCustomRecap(input: $input) {
    success message customRecap { uuid event { name address } }
  }
}"""
MOBILE = """mutation C($input: CreateCustomRecapMobileInput!) {
  createCustomRecapMobile(input: $input) {
    success message customRecap { uuid event { name address } }
  }
}"""
UPDATE = """mutation U($input: UpdateRecapInput!) {
  updateRecap(input: $input) { success message recap { uuid event { name } } }
}"""
UPDATE_CUSTOM = """mutation U($input: UpdateCustomRecapInput!) {
  updateCustomRecap(input: $input) {
    success message customRecap { uuid event { name } }
  }
}"""


@pytest.mark.django_db(transaction=True)
class TestFiling(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _forms(self, _brands):
        FileType.objects.create(name="Image", created_by=self.staff)
        self.forms = {
            brand.id: CustomRecapTemplate.objects.create(
                name="Form", tenant=brand, created_by=self.staff,
                event_type=self.create_event_type("Retail", brand),
            )
            for brand in (self.brand_a, self.brand_b)
        }
        # Works for nobody yet; has only applied for brand B's event.
        self.outsider_user = self._login("una.private", "ambassador")
        self.outsider = self.create_ambassador(self.outsider_user)
        self.asked = AmbassadorEvent.objects.create(
            ambassador=self.outsider, event=self.event_b, tenant=self.brand_b,
            is_approved=False, created_by=self.outsider_user,
        )

    async def _file(self, user, event, query=CUSTOM, **extra):
        """(success, message) of filing on ``event``, as the web and app send it."""
        if query is LEGACY:
            photo = upload_name(user.pk, "recaps/photos", ".jpg")
            extra.setdefault("files", [{"file": photo}])
        else:
            extra["customRecapTemplateId"] = to_base64(
                "CustomRecapTemplate", self.forms[event.tenant_id].id
            )
        if query is not MOBILE:
            extra["eventId"] = str(event.uuid)
        data = await self.ask(user, query, input={"name": "Mine", **extra})
        (answer,) = data.values()
        if not answer["success"]:
            assert event.name not in str(answer) and event.address not in str(answer)
        return answer["success"], answer["message"]

    @pytest.mark.asyncio
    async def test_only_the_events_own_people_can_file(self):
        no = (False, "Event not found.")
        for query in (LEGACY, CUSTOM):
            for user, event in (
                (self.client_b, self.event_1),
                (self.client_a, self.event_b),
                (self.ba_user, self.event_b),
                (self.outsider_user, self.event_b),
            ):
                assert await self._file(user, event, query) == no, user.email
        assert not await Recap.objects.aexists()
        assert not await CustomRecap.objects.aexists()
        for query in (LEGACY, CUSTOM):
            for user, event in (
                (self.client_a, self.event_1),
                (self.ba_user, self.event_1),
                (self.staff, self.event_b),
            ):
                assert (await self._file(user, event, query))[0], user.email

    @pytest.mark.asyncio
    async def test_a_booked_or_walk_up_ambassador_can_file(self):
        booking = AmbassadorEvent.objects.filter(pk=self.asked.pk)
        for change in (
            {"is_approved": True},
            {"is_approved": False, "source": AmbassadorEvent.SOURCE_WALKUP},
        ):
            await booking.aupdate(**change)
            for query in (LEGACY, CUSTOM):
                assert (await self._file(self.outsider_user, self.event_b, query))[0]

    @pytest.mark.asyncio
    async def test_a_removed_member_and_a_distributor_cannot_file(self):
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        assert not (await self._file(self.client_a, self.event_1))[0]
        result = await self._execute_mutation(
            CUSTOM,
            {"input": {
                "name": "Mine", "eventId": str(self.event_1.uuid),
                "customRecapTemplateId": str(self.forms[self.brand_a.id].id),
            }},
            self.endpoint_path, user=self.distributor_user,
        )
        assert result.data is None
        assert not await CustomRecap.objects.aexists()

    async def _job(self, event, brand):
        @sync_to_async
        def make():
            rate = self.create_rate(30, self.create_rate_type("Hourly", brand), brand)
            return self.create_job(
                name="Secret job", code=f"J{event.id}", address="1 St", event=event,
                rate=rate, tenant=brand, job_title=self.create_job_title("BA", brand),
            )

        return await make()

    @pytest.mark.asyncio
    async def test_the_app_cannot_file_through_another_brands_job(self):
        self.schema, self.endpoint_path = schema_mobile, "/api/v1/graphql/mobile"
        job_b = await self._job(self.event_b, self.brand_b)
        job_a = await self._job(self.event_1, self.brand_a)
        assert await self._file(
            self.ba_user, self.event_b, MOBILE, jobId=str(job_b.id)
        ) == (False, "Job not found.")
        assert (
            await self._file(self.ba_user, self.event_1, MOBILE, jobId=str(job_a.id))
        )[0]

    @pytest.mark.asyncio
    async def test_a_recap_names_only_its_own_brands_records(self):
        job_b = await self._job(self.event_b, self.brand_b)
        for query in (LEGACY, CUSTOM):
            for link, message in (
                ({"jobId": str(job_b.id)}, "Job not found."),
                ({"retailerId": str(self.event_b.retailer.id)}, "Retailer not found."),
                ({"ambassadorId": str(self.outsider.id)}, "Ambassador not found."),
            ):
                answer = await self._file(self.client_a, self.event_1, query, **link)
                assert answer == (False, message)
            own = {
                "retailerId": str(self.event_1.retailer.id),
                "ambassadorId": str(self.ba.id),
            }
            assert (await self._file(self.client_a, self.event_1, query, **own))[0]
            assert (await self._file(
                self.staff, self.event_1, query, ambassadorId=str(self.outsider.id)
            ))[0]

    @pytest.mark.asyncio
    async def test_an_edit_cannot_move_a_recap_or_reach_somebody_elses(self):
        assert (await self._file(self.ba_user, self.event_1, LEGACY,
                                 ambassadorId=str(self.ba.id)))[0]
        assert (await self._file(self.ba_user, self.event_1, CUSTOM))[0]
        recap = await Recap.objects.aget()
        custom = await CustomRecap.objects.aget()
        assert getattr(custom, "ambassador_id") == self.ba.id

        async def edit(event):
            return await self._file(
                self.ba_user, event, UPDATE_CUSTOM, id=str(custom.id)
            )

        photo = str((await RecapFile.objects.aget(recap=recap)).file)

        async def legacy(user, event):
            data = await self.ask(user, UPDATE, input={
                "id": str(recap.id), "name": "New", "eventId": str(event.uuid),
                "ambassadorId": str(self.ba.id),
                "files": [{"file": photo}],
            })
            return data["updateRecap"]["success"], data["updateRecap"]["message"]

        assert await legacy(self.ba_user, self.event_b) == (False, "Event not found.")
        assert await legacy(self.other_ba_user, self.event_1) == (
            False, "Recap not found.",
        )
        assert (await legacy(self.ba_user, self.event_1))[0]
        assert await edit(self.event_b) == (
            False, "Event not found.",
        )
        assert (await edit(self.event_1))[0]

    @pytest.mark.asyncio
    async def test_the_receipt_reader_uses_the_same_rule(self):
        query = """mutation R($input: ReadReceiptPhotoInput!) {
          readReceiptPhoto(input: $input) { success available }
        }"""
        photo = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 64).decode()

        async def event_used(user, event):
            with patch(
                "ambassadors.checkin_receipt_ocr.read_checkin_receipt",
                return_value={"available": False},
            ) as read:
                await self.ask(user, query, input={
                    "imageBase64": photo, "eventId": to_base64("Event", event.id),
                })
            return read.call_args.kwargs["event"]

        assert await event_used(self.outsider_user, self.event_b) is None
        assert await event_used(self.client_a, self.event_1) == self.event_1
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        assert await event_used(self.client_a, self.event_1) is None
