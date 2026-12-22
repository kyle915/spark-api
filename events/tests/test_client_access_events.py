"""One event, request, job or recap form at a time: only for people it is for.

The lists were already narrowed per login; these are the single records and the
pickers that took any id or any tenant from an ambassador or a distributor.
"""

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent, LocationPing
from config.schema_ambassador import schema_ambassador
from config.schema_mobile import schema_mobile
from events.models import Event
from jobs.models import AmbassadorJob
from recaps.models import CustomRecapTemplate
from tenants.models import TenantedUser
from utils.tests.client_access_base import ClientAccessCase

ONE = "query O($uuid: ID) { %s(uuid: $uuid) { uuid } }"
CONTEXT = "query S($uuid: ID!) { shiftContext(eventUuid: $uuid) { brandName } }"
BRIEFING = "query J($uuid: ID!) { jobBriefingForEvent(eventUuid: $uuid) { __typename } }"


class _Case(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _outsider(self, _brands):
        """An ambassador nobody hired: no brand, no booking."""
        self.outsider_user = self._login("outsider", "ambassador")
        self.outsider = self.create_ambassador(self.outsider_user)

    def _apply(self):
        """The outsider applies to brand B's event; nobody has approved it."""
        return AmbassadorEvent.objects.create(
            ambassador=self.outsider, event=self.event_b, tenant=self.brand_b,
            is_approved=False, created_by=self.outsider_user,
        )

    async def _sees(self, query, record, readers, others, field):
        for user in readers:
            data = await self.ask(user, query, uuid=str(record.uuid))
            assert data[field], (field, user.email, "lost it")
        for user in others:
            data = await self.ask(user, query, uuid=str(record.uuid))
            assert data[field] is None, (field, user.email)


@pytest.mark.django_db(transaction=True)
class TestSingleRecords(_Case):
    @pytest.mark.asyncio
    async def test_event(self):
        await sync_to_async(self._apply)()
        for schema in (self.schema, schema_ambassador, schema_mobile):
            self.schema = schema
            await self._sees(
                ONE % "event", self.event_b,
                [self.staff, self.client_b],
                [self.client_a, self.distributor_user, self.ba_user, self.outsider_user],
                "event",
            )
            await self._sees(
                ONE % "event", self.event_1,
                [self.staff, self.client_a, self.distributor_user, self.ba_user],
                [self.client_b, self.outsider_user], "event",
            )
            # The brand's other distributor's demo.
            await self._sees(
                ONE % "event", self.event_2, [self.client_a],
                [self.distributor_user], "event",
            )

    @pytest.mark.asyncio
    async def test_a_booking_opens_the_event_without_a_membership(self):
        booking = await sync_to_async(self._apply)()
        for changes in (
            {"is_approved": True},
            {"is_approved": False, "created_by": self.staff},
            {"is_approved": False, "created_by": self.outsider_user,
             "source": AmbassadorEvent.SOURCE_WALKUP},
        ):
            await AmbassadorEvent.objects.filter(pk=booking.pk).aupdate(**changes)
            await self._sees(
                ONE % "event", self.event_b, [self.outsider_user], [], "event"
            )
            await self._sees(CONTEXT, self.event_b, [self.outsider_user], [], "shiftContext")

    @pytest.mark.asyncio
    async def test_request(self):
        await self._sees(
            ONE % "request", self.request_1,
            [self.staff, self.client_a, self.distributor_user],
            [self.client_b, self.outsider_user], "request",
        )
        await self._sees(
            ONE % "request", self.request_2, [self.staff, self.client_a],
            [self.distributor_user], "request",
        )

    @pytest.mark.asyncio
    async def test_job(self):
        await sync_to_async(self._apply)()
        jobs = []
        for tenant, event in ((self.brand_a, self.event_1), (self.brand_b, self.event_b)):
            title = await sync_to_async(self.create_job_title)("BA", tenant)
            jobs.append(await sync_to_async(self.create_job)(
                name="Demo", code=f"J{tenant.id}", address="1 St", event=event,
                job_title=title, tenant=tenant,
            ))
        await self._sees(
            ONE % "job", jobs[0], [self.staff, self.client_a, self.ba_user],
            [self.client_b, self.outsider_user], "job",
        )
        await self._sees(
            ONE % "job", jobs[1], [self.staff, self.client_b],
            [self.client_a, self.ba_user, self.outsider_user], "job",
        )

    @pytest.mark.asyncio
    async def test_shift_context_and_briefing(self):
        await sync_to_async(self._apply)()
        await self._sees(
            CONTEXT, self.event_1,
            [self.staff, self.client_a, self.distributor_user, self.ba_user],
            [self.client_b, self.outsider_user], "shiftContext",
        )
        await self._sees(
            CONTEXT, self.event_b, [self.staff, self.client_b],
            [self.client_a, self.distributor_user, self.ba_user, self.outsider_user],
            "shiftContext",
        )
        await self._sees(
            CONTEXT, self.event_2, [self.client_a], [self.distributor_user],
            "shiftContext",
        )
        await self._sees(
            BRIEFING, self.event_b, [], [self.outsider_user], "jobBriefingForEvent"
        )


@pytest.mark.django_db(transaction=True)
class TestNamedTenant(_Case):
    """`tenantId` in the request is a wish, not a permission."""

    async def _uuids(self, user, query, field, tenant):
        result = await self._execute_mutation(
            query, {"tenantId": to_base64("TenantType", tenant.id)},
            self.endpoint_path, user=user,
        )
        if result.errors:
            return set()
        return {edge["node"]["uuid"] for edge in result.data[field]["edges"]}

    @pytest.mark.asyncio
    async def test_event_lists(self):
        await sync_to_async(self._apply)()
        await Event.objects.all().aupdate(
            date=self.now, start_time=self.now, end_time=self.now
        )
        first, second, foreign = (
            str(e.uuid) for e in (self.event_1, self.event_2, self.event_b)
        )
        nodes = "{ edges { node { uuid } } }"
        for field, query in (
            ("events", "query E($tenantId: ID) { events(first: 9, "
                       "filters: {tenantId: $tenantId}) %s }" % nodes),
            ("todayEvents", "query E($tenantId: ID) { todayEvents(first: 9, "
                            "filters: {tenantId: $tenantId}) %s }" % nodes),
            ("recapEventOptions", "query E($tenantId: ID) { recapEventOptions("
                                  "first: 9, tenantId: $tenantId) %s }" % nodes),
        ):
            for user, seen in (
                (self.staff, {foreign}), (self.client_b, {foreign}),
                (self.client_a, set()), (self.distributor_user, set()),
                (self.ba_user, set()), (self.outsider_user, set()),
            ):
                got = await self._uuids(user, query, field, self.brand_b)
                assert got == seen, (field, user.email)
            for user, seen in (
                (self.client_a, {first, second}), (self.distributor_user, {first}),
                (self.ba_user, {first, second}), (self.outsider_user, set()),
            ):
                got = await self._uuids(user, query, field, self.brand_a)
                assert got == seen, (field, user.email)

    @pytest.mark.asyncio
    async def test_recap_forms(self):
        await sync_to_async(self._apply)()
        form = await CustomRecapTemplate.objects.acreate(
            name="Brand B form", tenant=self.brand_b, created_by=self.staff,
            event_type=await sync_to_async(self.create_event_type)("Retail", self.brand_b),
        )
        listed = """query T($tenantId: ID) { customRecapTemplates(
            first: 9, filters: {tenantId: $tenantId}) { edges { node { uuid } } } }"""
        single = """query T($uuid: ID, $tenantId: ID) {
            customRecapTemplate(uuid: $uuid, tenantId: $tenantId) { uuid } }"""
        named = to_base64("TenantType", self.brand_b.id)
        outsiders = (
            self.client_a, self.distributor_user, self.ba_user, self.outsider_user
        )
        for user in (self.staff, self.client_b, *outsiders):
            allowed = user not in outsiders
            got = await self._uuids(user, listed, "customRecapTemplates", self.brand_b)
            assert got == ({str(form.uuid)} if allowed else set()), user.email
            for tenant_id in (named, None):
                data = await self.ask(user, single, uuid=str(form.uuid), tenantId=tenant_id)
                assert bool(data["customRecapTemplate"]) is allowed, (user.email, tenant_id)
        # Booked there without being a member: the recap form must still load.
        await AmbassadorEvent.objects.filter(ambassador=self.outsider).aupdate(
            is_approved=True
        )
        assert await self._uuids(
            self.outsider_user, listed, "customRecapTemplates", self.brand_b
        ) == {str(form.uuid)}

    @pytest.mark.asyncio
    async def test_a_removed_member_loses_the_recap_form(self):
        form = await CustomRecapTemplate.objects.acreate(
            name="Brand A form", tenant=self.brand_a, created_by=self.staff,
            event_type=await sync_to_async(self.create_event_type)("Retail", self.brand_a),
        )
        query = "query T($uuid: ID) { customRecapTemplate(uuid: $uuid) { uuid } }"
        assert (await self.ask(self.client_a, query, uuid=str(form.uuid)))["customRecapTemplate"]
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        data = await self.ask(self.client_a, query, uuid=str(form.uuid))
        assert data["customRecapTemplate"] is None


@pytest.mark.django_db(transaction=True)
class TestSelfApplied(_Case):
    """Applying is asking. It does not put anybody on a brand's roster."""

    @pytest.fixture(autouse=True)
    def _job(self, _outsider):
        rate = self.create_rate(
            30, self.create_rate_type("Hourly", self.brand_b), self.brand_b
        )
        self.create_status("Pending", self.brand_b, slug="pending")
        self.approved = self.create_status("Approved", self.brand_b, slug="approved")
        self.job = self.create_job(
            name="Demo", code="JB", address="1 St", event=self.event_b, rate=rate,
            job_title=self.create_job_title("BA", self.brand_b), tenant=self.brand_b,
        )

    async def _member(self):
        return await TenantedUser.objects.filter(
            user=self.outsider_user, tenant=self.brand_b, is_active=True
        ).aexists()

    async def _apply_to_job(self):
        data = await self.ask(
            self.outsider_user,
            "mutation A($id: ID!) { applyAmbassadorJob(jobId: $id) { success message } }",
            id=str(self.job.id),
        )
        assert data["applyAmbassadorJob"]["success"], data
        return await AmbassadorJob.objects.aget(ambassador=self.outsider)

    @pytest.mark.asyncio
    async def test_membership_comes_with_the_approval(self):
        application = await self._apply_to_job()
        assert not await self._member()
        data = await self.ask(
            self.client_b,
            """mutation A($input: ApproveAmbassadorJobInput!) {
                 approveAmbassadorJob(input: $input) { success message } }""",
            input={
                "ambassadorJobId": str(application.id),
                "tenantId": to_base64("TenantType", self.brand_b.id),
            },
        )
        assert data["approveAmbassadorJob"]["success"], data
        assert await self._member()

    @pytest.mark.asyncio
    async def test_an_assignment_still_adds_them_to_the_roster(self):
        await AmbassadorJob.objects.acreate(
            ambassador=self.outsider, job=self.job, tenant=self.brand_b,
            status=self.approved, rate=self.job.rate, created_by=self.staff,
        )
        assert await self._member()

    @pytest.mark.asyncio
    async def test_nobody_approves_their_own_application(self):
        self.schema = schema_mobile
        booking = await sync_to_async(self._apply)()
        respond = """mutation R($input: RespondToShiftOfferInput!) {
          respondToShiftOffer(input: $input) { success message } }"""
        answer = {"ambassadorEventUuid": str(booking.uuid), "accepted": True}
        data = await self.ask(self.outsider_user, respond, input=answer)
        assert data["respondToShiftOffer"]["success"] is False
        await booking.arefresh_from_db()
        assert booking.is_approved is False
        # An offer from the brand is theirs to accept.
        await AmbassadorEvent.objects.filter(pk=booking.pk).aupdate(created_by=self.staff)
        data = await self.ask(self.outsider_user, respond, input=answer)
        assert data["respondToShiftOffer"]["success"] is True

    @pytest.mark.asyncio
    async def test_location_pings_need_a_booking(self):
        self.schema = schema_mobile
        await sync_to_async(self._apply)()
        ping = """mutation P($input: LocationPingInput!) {
          locationPing(input: $input) { success message } }"""
        where = {"lat": 41.0, "lng": -87.0}
        data = await self.ask(
            self.outsider_user, ping, input={"eventUuid": str(self.event_b.uuid), **where}
        )
        assert data["locationPing"]["success"] is False
        data = await self.ask(
            self.ba_user, ping, input={"eventUuid": str(self.event_1.uuid), **where}
        )
        assert data["locationPing"]["success"] is True
        assert await LocationPing.objects.acount() == 1
