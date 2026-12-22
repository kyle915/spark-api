"""Shifts, mileage and staffing stay inside one brand."""

from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async
from django.db.models import F

from ambassadors.envelopes import NotifyApplicationToClientMailer
from ambassadors.models import AmbassadorEvent, AmbassadorRating, MileageSession
from config.schema_mobile import schema_mobile
from events.models import Event
from utils.tests.client_access_base import ClientAccessCase

MILES = """query M($id: ID!) { eventMileageSummary(eventId: $id) {
  eventUuid trackMileage mileageRate sessionCount sessions { ambassadorName } } }"""
CONTEXT = """query C($id: ID!) { shiftContext(eventUuid: $id) {
  eventUuid trackMileage mileageRate } }"""
START = """mutation S($input: StartMileageSessionInput!) {
  startMileageSession(input: $input) { success message } }"""
INVITE = """mutation I($input: InviteAmbassadorToShiftInput!) {
  inviteAmbassadorToShift(input: $input) { success message } }"""
BULK = """mutation B($input: BulkAssignAmbassadorInput!) {
  bulkAssignAmbassadorToEvents(input: $input) { success message } }"""
RATE = """mutation R($input: RateAmbassadorInput!) {
  rateAmbassador(input: $input) { success message } }"""


class _Case(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _brand_b_ambassador(self, _brands):
        """Bree works for brand B only. The demos pay mileage, on two days."""
        self.bree_user = self._login(
            "bree", "ambassador", self.brand_b, first_name="Bree", last_name="Halloran"
        )
        self.bree = self.create_ambassador(self.bree_user)
        Event.objects.update(track_mileage=True, mileage_rate="0.70")
        day = timedelta(days=1)
        Event.objects.filter(pk=self.event_2.pk).update(
            date=F("date") + day, start_time=F("start_time") + day,
            end_time=F("end_time") + day,
        )
        # Omar put himself forward; nobody offered him the shift.
        AmbassadorEvent.objects.filter(pk=self.application.pk).update(
            created_by=self.other_ba_user
        )


@pytest.mark.django_db(transaction=True)
class TestMileage(_Case):
    @pytest.mark.asyncio
    async def test_summary_is_for_staff_and_the_booked_ambassador(self):
        await MileageSession.objects.acreate(
            tenant=self.brand_a, ambassador=self.ba, event=self.event_1
        )
        for schema in (self.schema, schema_mobile):
            self.schema = schema
            for user, count in ((self.staff, 1), (self.ba_user, 1)):
                data = await self.ask(user, MILES, id=str(self.event_1.uuid))
                assert data["eventMileageSummary"]["mileageRate"] == pytest.approx(0.7)
                assert data["eventMileageSummary"]["sessionCount"] == count
            for user in (*self.clients(), self.other_ba_user, self.bree_user):
                data = await self.ask(user, MILES, id=str(self.event_1.uuid))
                assert data["eventMileageSummary"] is None, user.email

    @pytest.mark.asyncio
    async def test_shift_context_shows_the_rate_to_those_it_pays(self):
        for schema in (self.schema, schema_mobile):
            self.schema = schema
            for user in (self.staff, self.ba_user):
                data = await self.ask(user, CONTEXT, id=str(self.event_1.uuid))
                assert data["shiftContext"]["trackMileage"] is True
                assert data["shiftContext"]["mileageRate"] == pytest.approx(0.7)
            for user in (self.client_a, self.distributor_user, self.other_ba_user):
                data = await self.ask(user, CONTEXT, id=str(self.event_1.uuid))
                assert data["shiftContext"] == {
                    "eventUuid": str(self.event_1.uuid),
                    "trackMileage": False,
                    "mileageRate": None,
                }, user.email

    @pytest.mark.asyncio
    async def test_an_event_without_a_request_follows_the_same_rule(self):
        await Event.objects.filter(pk=self.event_1.pk).aupdate(request=None)
        data = await self.ask(self.client_a, CONTEXT, id=str(self.event_1.uuid))
        assert data["shiftContext"]["mileageRate"] is None
        data = await self.ask(self.ba_user, CONTEXT, id=str(self.event_1.uuid))
        assert data["shiftContext"]["mileageRate"] == pytest.approx(0.7)

    @pytest.mark.asyncio
    async def test_a_trip_needs_a_booking(self):
        self.schema = schema_mobile
        for user in (self.other_ba_user, self.bree_user):
            data = await self.ask(
                user, START, input={"eventUuid": str(self.event_1.uuid)}
            )
            assert data["startMileageSession"] == {
                "success": False, "message": "Gig not found.",
            }, user.email
        # Offered the shift, but not booked yet.
        await AmbassadorEvent.objects.filter(pk=self.application.pk).aupdate(
            created_by=self.staff
        )
        data = await self.ask(
            self.other_ba_user, START, input={"eventUuid": str(self.event_1.uuid)}
        )
        assert data["startMileageSession"]["success"] is False
        assert not await MileageSession.objects.aexists()
        data = await self.ask(
            self.ba_user, START, input={"eventUuid": str(self.event_1.uuid)}
        )
        assert data["startMileageSession"]["success"] is True


@pytest.mark.django_db(transaction=True)
class TestStaffing(_Case):
    def _calls(self, ambassador):
        one = {"ambassadorId": str(ambassador.pk), "eventId": str(self.event_2.pk)}
        many = {
            "ambassadorId": str(ambassador.pk), "eventIds": [str(self.event_2.pk)]
        }
        return (
            (INVITE, "inviteAmbassadorToShift", {**one, "approved": True}),
            (BULK, "bulkAssignAmbassadorToEvents", many),
            (RATE, "rateAmbassador", {**one, "score": 1}),
        )

    @pytest.mark.asyncio
    async def test_a_brand_staffs_people_it_works_with(self):
        for query, field, values in self._calls(self.bree):
            data = await self.ask(self.client_a, query, input=values)
            assert data[field] == {
                "success": False, "message": "Ambassador not found.",
            }, field
        assert not await AmbassadorEvent.objects.filter(ambassador=self.bree).aexists()
        assert not await AmbassadorRating.objects.aexists()

        for query, field, values in self._calls(self.ba):
            data = await self.ask(self.client_a, query, input=values)
            assert data[field]["success"] is True, (field, data[field])

    @pytest.mark.asyncio
    async def test_somebody_who_applied_can_be_booked(self):
        await AmbassadorEvent.objects.acreate(
            ambassador=self.bree, event=self.event_1, tenant=self.brand_a,
            is_approved=False, created_by=self.bree_user,
        )
        for query, field, values in self._calls(self.bree)[:2]:
            data = await self.ask(self.client_a, query, input=values)
            assert data[field]["success"] is True, (field, data[field])

    @pytest.mark.asyncio
    async def test_staff_book_anyone(self):
        for query, field, values in self._calls(self.bree):
            data = await self.ask(self.staff, query, input=values)
            assert data[field]["success"] is True, (field, data[field])


@pytest.mark.django_db(transaction=True)
class TestApplicationEmail(_Case):
    @pytest.mark.asyncio
    async def test_the_brand_is_not_told_who_applied(self):
        """Applicants are not shown to a brand until they are approved."""

        def _html():
            mailer = NotifyApplicationToClientMailer(self.application)
            return mailer.envelope().render_template()

        for first, last in (("Omar", "Vandermeer"), ("", "")):
            self.other_ba_user.first_name = first
            self.other_ba_user.last_name = last
            await self.other_ba_user.asave()
            self.application = await AmbassadorEvent.objects.select_related(
                "ambassador__user", "event", "tenant"
            ).aget(pk=self.application.pk)
            sent = await sync_to_async(_html)()
            assert self.event_1.name in sent
            self.assert_no_private(sent)
            assert "Omar" not in sent
