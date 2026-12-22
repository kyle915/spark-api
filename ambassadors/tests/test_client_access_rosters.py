"""Rosters, profiles, notes, reviews and clock-ins: who may read them.

The queries ask for the fields the live web app asks for.
"""

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors import models
from utils.tests.client_access_base import ClientAccessCase

PERSON = "id uuid user { id uuid email firstName lastName }"

PENDING = """query P($first: Int, $after: String) {
  pendingAmbassadors(first: $first, after: $after) {
    totalCount pageInfo { hasNextPage endCursor }
    edges { cursor node { phone createdAt %s } }
  }
}""" % PERSON

ACTIVE = """query A($q: String!, $first: Int!) {
  activeAmbassadors(q: $q, first: $first) {
    edges { node { id uuid user { id firstName lastName email } } }
  }
}"""

AVAILABLE = "query { availableAmbassadors(first: 5) { totalCount edges { node { %s } } } }" % PERSON

ALL = "query { ambassadors(first: 5) { totalCount edges { node { %s } } } }" % PERSON

ONE = "query O($id: ID!) { ambassador(id: $id) { %s } }" % PERSON

PROFILE = """query D($ambassadorUuid: ID!, $tenantId: ID) {
  ambassadorProfileDetail(ambassadorUuid: $ambassadorUuid, tenantId: $tenantId) {
    ambassador { id } fullName email phone bio college inCollege headshotUrl
    resumeUrl ratingAverage ratingCount jobsCount onTimeRate reliabilityScore
    reliabilityLabel completedShifts droppedShifts claimedShifts
    brandCertifications { id tenantId tenantName status }
    photos { uuid imageUrl caption }
    gigHistory { eventUuid brandName venue city stateCode date status }
  }
}"""

HISTORY = """query H($ambassadorUuid: ID!, $tenantId: ID) {
  ambassadorGigHistory(ambassadorUuid: $ambassadorUuid, tenantId: $tenantId) {
    eventUuid brandName venue
  }
}"""

ATTENDANCES = """query T($eventId: ID!) {
  attendances(first: 25, filters: { eventId: $eventId }) {
    edges { node { id clockTime coordinates geofenceMismatchMiles } }
  }
}"""

ATTENDANCE = "query T1($id: ID!) { attendance(id: $id) { id coordinates } }"

NOTES = """query N($filters: AmbassadorNoteFiltersInput) {
  ambassadorNotes(first: 20, filters: $filters) {
    edges { node { id uuid note createdAt } }
  }
}"""

NOTE = "query N1($id: ID!) { ambassadorNote(noteId: $id) { id note } }"

REVIEWS = """query R($filters: AmbassadorReviewFiltersInput) {
  ambassadorReviews(first: 20, filters: $filters) {
    edges { node { id uuid review score createdAt } }
  }
}"""

EDIT_REVIEW = """mutation E($input: UpdateAmbassadorReviewInput!) {
  updateAmbassadorReview(input: $input) { success ambassadorReview { review } }
}"""
DROP_REVIEW = """mutation D($input: DeleteAmbassadorReviewInput!) {
  deleteAmbassadorReview(input: $input) { success }
}"""
REVIEW = "query R1($id: ID!) { ambassadorReview(reviewId: $id) { id review } }"

GROUPS = """query G {
  ambassadorGroups(first: 20) { totalCount edges { node { id uuid name } } }
}"""

STAFFING = """query S($eventId: ID!, $limit: Int) {
  eventStaffing(eventId: $eventId, limit: $limit) {
    eventId assigned confirmed needed fillRate
    suggestions {
      id uuid name rating distanceMiles isAvailable alreadyInvited
      alreadyAssigned email phone
    }
  }
}"""

SUGGESTIONS = """query S2($eventId: ID!, $limit: Int) {
  staffingSuggestions(eventId: $eventId, limit: $limit) {
    baId name score avgRating gigsForBrand isFavorited isAvailable distanceMi
    reliabilityScore reliabilityLabel reasons
  }
}"""

WALKUPS = """query W($status: String, $tenantId: ID) {
  walkupShifts(status: $status, tenantId: $tenantId) {
    ambassadorEventUuid ambassadorUuid eventUuid eventName brandName
    ambassadorName ambassadorEmail ambassadorPhone isNewAccount isApproved
    clockInAt clockOutAt distanceFromVenueMi hasClockInGps hasVenuePin hasRecap
  }
}"""

ADD_NOTE = """mutation M($input: CreateAmbassadorNoteInput!) {
  createAmbassadorNote(input: $input) { success message }
}"""

WALKUP_CODE = """mutation M($input: GenerateWalkupCodeInput!) {
  generateWalkupCode(input: $input) { success message code }
}"""


@pytest.mark.django_db(transaction=True)
class TestRosterAccess(ClientAccessCase):
    @pytest.mark.asyncio
    async def test_active_roster_is_staff_only(self):
        staff = await self.assert_private(
            ACTIVE, "activeAmbassadors", [], users=self.clients(),
            q="Quinn", first=8,
        )
        assert staff["edges"][0]["node"]["user"]["lastName"] == "Zimmerman"

    @pytest.mark.asyncio
    async def test_pending_roster_is_staff_only(self):
        self.other_ba.is_active = False
        await sync_to_async(self.other_ba.save)()
        await self.assert_private(
            PENDING, "pendingAmbassadors", [], users=[self.client_a, self.client_b],
            first=20,
        )

    @pytest.mark.asyncio
    async def test_other_rosters_are_staff_only(self):
        clients = self.clients()
        await self.assert_private(ALL, "ambassadors", [], users=clients)
        await self.assert_private(
            ONE, "ambassador", None, users=clients,
            id=str(self.ba.id),
        )
        for user in clients:
            data = await self.ask(user, AVAILABLE)
            assert data["availableAmbassadors"]["edges"] == []

    @pytest.mark.asyncio
    async def test_profile_and_history_are_staff_only(self):
        args = {
            "ambassadorUuid": str(self.ba.uuid),
            "tenantId": to_base64("TenantType", self.brand_a.id),
        }
        clients = self.clients()
        staff = await self.assert_private(
            PROFILE, "ambassadorProfileDetail", None, users=clients, **args
        )
        assert staff["fullName"] == "Quinn Zimmerman"
        await self.assert_private(
            HISTORY, "ambassadorGigHistory", [], users=clients, **args
        )

    @pytest.mark.asyncio
    async def test_staffing_shortlists_are_staff_only(self):
        event_id = str(self.event_2.uuid)  # nobody booked yet
        clients = self.clients()
        await self.assert_private(
            STAFFING, "eventStaffing", None, users=clients, eventId=event_id
        )
        await self.assert_private(
            SUGGESTIONS, "staffingSuggestions", [], users=clients, eventId=event_id
        )

    @pytest.mark.asyncio
    async def test_groups_are_staff_only(self):
        kind = await sync_to_async(models.GroupType.objects.create)(
            name="Internal", created_by=self.staff
        )
        await sync_to_async(models.AmbassadorGroup.objects.create)(
            name="Do not rebook", tenant=self.brand_a, group_type=kind,
            created_by=self.staff,
        )
        await self.assert_private(
            GROUPS, "ambassadorGroups", [], users=[self.client_a, self.client_b]
        )

    @pytest.mark.asyncio
    async def test_walkups_are_staff_only(self):
        self.application.source = models.AmbassadorEvent.SOURCE_WALKUP
        await sync_to_async(self.application.save)()
        tenant_id = to_base64("TenantType", self.brand_a.id)
        await self.assert_private(
            WALKUPS, "walkupShifts", [],
            users=self.clients(),
            tenantId=tenant_id,
        )
        count = "query { pendingWalkupCount }"
        assert (await self.ask(self.client_a, count))["pendingWalkupCount"] == 0
        assert (await self.ask(self.staff, count))["pendingWalkupCount"] == 1

        code = {"input": {"eventUuid": str(self.event_1.uuid)}}
        denied = await self.ask(self.client_a, WALKUP_CODE, **code)
        assert denied["generateWalkupCode"]["success"] is False
        allowed = await self.ask(self.staff, WALKUP_CODE, **code)
        assert allowed["generateWalkupCode"]["success"] is True


@pytest.mark.django_db(transaction=True)
class TestOwnRecordAccess(ClientAccessCase):
    """An ambassador reads their own rows, a brand user none, staff all."""

    async def _own_rows(self, query, field, own_text=None, **variables):
        for user in (
            self.client_b, self.client_a, self.distributor_user, self.other_ba_user
        ):
            data = await self.ask(user, query, **variables)
            assert not (data[field] or {}).get("edges"), user.email
            assert not (data[field] or {}).get("id"), user.email
        for user in (self.ba_user, self.staff):
            data = await self.ask(user, query, **variables)
            assert data[field] and (data[field].get("edges") or data[field].get("id"))

    @pytest.mark.asyncio
    async def test_clock_ins(self):
        row = await sync_to_async(models.Attendance.objects.create)(
            clock_time=self.now, coordinates=[41.88, -87.63], ambassador=self.ba,
            event=self.event_1, created_by=self.staff,
        )
        await self._own_rows(
            ATTENDANCES, "attendances", eventId=to_base64("Event", self.event_1.id)
        )
        await self._own_rows(
            ATTENDANCE, "attendance", id=str(row.id)
        )

    @pytest.mark.asyncio
    async def test_notes(self):
        note = await sync_to_async(models.AmbassadorNote.objects.create)(
            ambassador=self.ba, tenant=self.brand_a, note="Late twice",
            created_by=self.staff,
        )
        await self._own_rows(NOTES, "ambassadorNotes")
        await self._own_rows(NOTE, "ambassadorNote", id=str(note.id))

    @pytest.mark.asyncio
    async def test_only_staff_write_notes(self):
        args = {"input": {
            "ambassadorId": to_base64("Ambassador", self.ba.id),
            "tenantId": to_base64("TenantType", self.brand_a.id),
            "note": "Late",
        }}
        for user in (self.client_a, self.client_b, self.ba_user):
            result = await self._execute_mutation(
                ADD_NOTE, args, self.endpoint_path, user=user
            )
            assert result.errors
        assert not await models.AmbassadorNote.objects.aexists()
        data = await self.ask(self.staff, ADD_NOTE, **args)
        assert data["createAmbassadorNote"]["success"] is True

    @pytest.mark.asyncio
    async def test_reviews(self):
        """A brand keeps the reviews it wrote; nobody reads another's."""
        contact = await sync_to_async(self.create_client)(
            "Buyer", "b@test.com", self.brand_a
        )
        review = await sync_to_async(models.AmbassadorReview.objects.create)(
            ambassador=self.ba, client=contact, tenant=self.brand_a,
            review="Great", score=5, created_by=self.client_a,
        )
        for user, sees in (
            (self.client_b, False), (self.other_ba_user, False),
            (self.client_a, True), (self.ba_user, True), (self.staff, True),
        ):
            listed = await self.ask(user, REVIEWS)
            assert bool(listed["ambassadorReviews"]["edges"]) is sees, user.email
            single = await self.ask(user, REVIEW, id=str(review.id))
            assert bool(single["ambassadorReview"]) is sees, user.email

    @pytest.mark.asyncio
    async def test_reviews_by_ignite_staff(self):
        """What Ignite wrote stays with Ignite; a distributor reads none."""
        def _reviews():
            domain_only = self.create_user(
                username=f"rmm.{self.uid}", email=f"rmm.{self.uid}@igniteproductions.co",
                role=self.roles["client"],
            )
            return [
                models.AmbassadorReview.objects.create(
                    ambassador=self.ba, tenant=self.brand_a, review=text, score=1,
                    created_by=author,
                )
                for text, author in (
                    ("Ours", self.staff), ("Ours too", domain_only),
                    ("Theirs", self.client_a),
                )
            ]

        ours, ours_too, theirs = await sync_to_async(_reviews)()
        for user, sees in (
            (self.client_a, {"Theirs"}), (self.distributor_user, set()),
            (self.client_b, set()), (self.other_ba_user, set()),
            (self.ba_user, {"Ours", "Ours too", "Theirs"}),
            (self.staff, {"Ours", "Ours too", "Theirs"}),
        ):
            rows = (await self.ask(user, REVIEWS))["ambassadorReviews"]["edges"]
            assert {row["node"]["review"] for row in rows} == sees, user.email
            for review in (ours, ours_too, theirs):
                one = await self.ask(user, REVIEW, id=str(review.id))
                assert bool(one["ambassadorReview"]) is (review.review in sees)
        for review, allowed in ((ours, False), (theirs, True)):
            args = {"input": {"reviewId": str(review.id), "score": 2}}
            edited = await self.ask(self.client_a, EDIT_REVIEW, **args)
            assert edited["updateAmbassadorReview"]["success"] is allowed
            assert "Ours" not in str(edited)
            args["input"].pop("score")
            dropped = await self.ask(self.client_a, DROP_REVIEW, **args)
            assert dropped["deleteAmbassadorReview"]["success"] is allowed
        assert await models.AmbassadorReview.objects.filter(pk=ours.pk).aexists()
