"""Which ambassadors and logins a brand's own people are shown."""

from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import from_base64

from ambassadors.models import AmbassadorRating
from config.schema_spark import schema_spark
from events.models import UserDistributor
from recaps.models import Recap
from utils.tests.client_access_base import ClientAccessCase

BOARD = """query B($t: ID!, $year: Int) {
  tenantBaLeaderboard(tenantId: $t, year: $year) { name shiftsWorked ratingsCount }
}"""
USERS = """query U($filters: UserFiltersInput) {
  users(filters: $filters, first: 50) { totalCount edges { node { uuid } } }
}"""
USER = "query O($uuid: ID!) { user(uuid: $uuid) { uuid } }"
ASSIGNED = """query E($id: ID!) {
  event(id: $id) {
    assignedAmbassadorsCount confirmedAmbassadorsCount ambassadors { name }
  }
}"""
TRACKER = """query R {
  requests(first: 50) { edges { node {
    eventSet: event { id assignedAmbassadorsCount recapsFiledCount }
  } } }
}"""


@pytest.mark.django_db(transaction=True)
class TestPeopleLists(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _more_people(self, _brands):
        # Rosa is booked on the other distributor's demo.
        self.rosa_user = self._login(
            "rosa", "ambassador", self.brand_a, first_name="Rosa", last_name="Lund"
        )
        self._book(self.create_ambassador(self.rosa_user), self.event_2, approved=True)
        AmbassadorRating.objects.create(
            ambassador=self.other_ba, tenant=self.brand_a, event=self.event_1,
            score=5, created_by=self.staff,
        )
        self.other_rep = self._login("other_rep", "client", self.brand_a)
        self._rep(self.other_rep, self.event_2.distributor)

    def _rep(self, user, distributor):
        UserDistributor.objects.create(
            name="Rep", distributor=distributor, user=user, created_by=self.staff
        )

    def _recap(self, ambassador, event, **kwargs):
        return Recap.objects.create(
            name="Recap", event=event, ambassador=ambassador,
            created_by=self.staff, updated_by=self.staff, **kwargs,
        )

    async def _board(self, user, **variables):
        data = await self.ask(user, BOARD, t=str(self.brand_a.id), **variables)
        return {
            row["name"].split()[0]: row["shiftsWorked"]
            for row in data["tenantBaLeaderboard"]
        }

    async def _users(self, user, **filters):
        data = await self.ask(user, USERS, filters=filters or None)
        found = {edge["node"]["uuid"] for edge in data["users"]["edges"]}
        assert data["users"]["totalCount"] == len(found)
        everyone = (
            self.client_a, self.client_b, self.distributor_user, self.other_rep,
            self.ba_user, self.other_ba_user, self.rosa_user,
        )
        return {
            person.email.split("@")[0].rsplit(".", 1)[0]
            for person in everyone if str(person.uuid) in found
        }

    @pytest.mark.asyncio
    async def test_the_leaderboard_ranks_booked_people(self):
        assert await self._board(self.client_a) == {"Quinn": 1, "Rosa": 1}
        assert await self._board(self.distributor_user) == {"Quinn": 1}
        assert await self._board(self.staff) == {"Quinn": 1, "Omar": 1, "Rosa": 1}

    @pytest.mark.asyncio
    async def test_a_rating_counts_for_somebody_booked_at_another_date(self):
        await sync_to_async(
            AmbassadorRating.objects.create
        )(
            ambassador=self.ba, tenant=self.brand_a, score=4, created_by=self.staff,
        )
        await sync_to_async(self._move_a_year_back)()
        year = self.now.year
        assert await self._board(self.client_a, year=year) == {"Quinn": 0, "Rosa": 1}

    def _move_a_year_back(self):
        from datetime import timedelta

        self.event_1.date -= timedelta(days=400)
        self.event_1.start_time -= timedelta(days=400)
        self.event_1.end_time -= timedelta(days=400)
        self.event_1.save()

    @pytest.mark.asyncio
    async def test_an_approved_recap_is_enough(self):
        recap = await sync_to_async(self._recap)(self.other_ba, self.event_1)
        assert "Omar" not in await self._board(self.client_a)
        assert "omar.private" not in await self._users(self.client_a)
        recap.approved = True
        await sync_to_async(recap.save)()
        # Approving a recap has not always approved its booking.
        assert (await self._board(self.client_a))["Omar"] == 1
        assert "omar.private" in await self._users(self.client_a)
        recap.archived_at = self.now
        await sync_to_async(recap.save)()
        assert "omar.private" not in await self._users(self.client_a)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("spark", [False, True])
    async def test_the_user_list(self, spark):
        if spark:
            self.schema = schema_spark
        team = {"client_a", "dist", "other_rep"}
        brand = str(self.brand_a.id)
        for filters in ({}, {"tenantId": brand}):
            assert await self._users(self.client_a, **filters) == {
                *team, "quinn.private", "rosa",
            }
            assert await self._users(self.distributor_user, **filters) == {
                "client_a", "dist", "quinn.private",
            }
        assert await self._users(self.client_a, search="Omar") == set()
        assert await self._users(self.client_a, role="AMBASSADOR") == {
            "quinn.private", "rosa",
        }
        assert await self._users(self.staff, tenantId=brand) == {
            *team, "quinn.private", "omar.private", "rosa",
        }

    @pytest.mark.asyncio
    async def test_a_distributor_login_keeps_its_other_brand(self):
        def _join():
            self.create_tenanted_user(self.distributor_user, self.brand_b)
            self.create_tenanted_user(self.other_rep, self.brand_b)
            self.create_tenanted_user(self.rosa_user, self.brand_b)
            self._book(self.rosa_user.ambassador, self.event_b, approved=True)

        await sync_to_async(_join)()
        assert await self._users(self.distributor_user) == {
            "client_a", "client_b", "dist", "other_rep", "quinn.private", "rosa",
        }
        assert await self._users(
            self.distributor_user, tenantId=str(self.brand_a.id)
        ) == {"client_a", "dist", "quinn.private"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("spark", [False, True])
    async def test_one_user(self, spark):
        if spark:
            self.schema = schema_spark

        async def _opens(viewer, person):
            result = await self._execute_mutation(
                USER, {"uuid": str(person.uuid)}, user=viewer
            )
            return result.errors is None

        for viewer, person, shown in (
            (self.client_a, self.ba_user, True),
            (self.client_a, self.other_ba_user, False),
            (self.client_a, self.other_rep, True),
            (self.client_a, self.client_b, False),
            (self.distributor_user, self.ba_user, True),
            (self.distributor_user, self.rosa_user, False),
            (self.distributor_user, self.other_rep, False),
            (self.distributor_user, self.distributor_user, True),
            (self.staff, self.other_ba_user, True),
        ):
            assert await _opens(viewer, person) is shown, (viewer.email, person.email)

    @pytest.mark.asyncio
    async def test_the_count_of_assigned_people(self):
        """An approved booking or an approved recap; staff count everyone."""
        async def _count(user):
            data = (await self.ask(user, ASSIGNED, id=str(self.event_1.id)))["event"]
            assert data["confirmedAmbassadorsCount"] == 1
            assert len(data["ambassadors"]) == data["assignedAmbassadorsCount"]
            # The list brings what the count needs: no lookup per row.
            with patch("events.types._shown_bookings", side_effect=AssertionError):
                listed = await self.ask(user, TRACKER)
            rows = [e["node"]["eventSet"] for e in listed["requests"]["edges"]]
            counts = {row["assignedAmbassadorsCount"] for row in rows
                      if row and from_base64(row["id"])[1] == str(self.event_1.id)}
            assert counts == {data["assignedAmbassadorsCount"]}
            return data["assignedAmbassadorsCount"]

        assert (await _count(self.client_a), await _count(self.staff)) == (1, 2)
        recap = await sync_to_async(self._recap)(
            self.other_ba, self.event_1, products_sold=3
        )
        assert await _count(self.client_a) == 1
        recap.approved = True
        await sync_to_async(recap.save)()
        assert (await _count(self.client_a), await _count(self.staff)) == (2, 2)
        assert await _count(self.distributor_user) == 2
        recap.archived_at = self.now
        await sync_to_async(recap.save)()
        assert await _count(self.client_a) == 1
