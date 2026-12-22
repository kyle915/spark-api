"""Goals name an ambassador in short form to anyone outside Ignite."""

import pytest
from asgiref.sync import sync_to_async

from tenants.models import Goal, TenantedUser
from utils.tests.client_access_base import ClientAccessCase

USER = "user { id firstName lastName email }"
LIST = """query G($t: ID!) { goalsList(tenantId: $t, year: 2026) {
  id %s eventTargetGoal
} }""" % USER
OWN = "query O($t: ID!) { goals(tenantId: $t, year: 2026) { id %s } }" % USER
SET = "mutation S($input: SetGoalsInput!) { setGoals(input: $input) { id %s } }" % USER


@pytest.mark.django_db(transaction=True)
class TestGoalNames(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _goals(self, _brands):
        for user in (self.ba_user, self.other_ba_user):
            TenantedUser.objects.get_or_create(
                user=user, tenant=self.brand_a, defaults={"is_active": True}
            )
        for user in (self.ba_user, self.client_a):
            Goal.objects.create(user=user, tenant=self.brand_a, year=2026)

    async def _names(self, viewer):
        rows = await self.ask(viewer, LIST, t=str(self.brand_a.id))
        return {
            row["user"]["id"]: (
                row["user"]["firstName"],
                row["user"]["lastName"],
                row["user"]["email"],
            )
            for row in rows["goalsList"]
        }

    @pytest.mark.asyncio
    async def test_the_list(self):
        full = ("Quinn", "Zimmerman", self.ba_user.email)
        short = ("Quinn", "Z.", "")
        for viewer, expected in (
            (self.staff, full), (self.ba_user, full),
            (self.client_a, short), (self.other_ba_user, short),
        ):
            names = await self._names(viewer)
            assert names[str(self.ba_user.id)] == expected, viewer.email
            # A teammate stays as they are.
            assert names[str(self.client_a.id)][2] == self.client_a.email
        assert await self._names(self.client_b) == {}
        distributor = await self._names(self.distributor_user)
        assert "Zimmerman" not in str(distributor)
        assert self.ba_user.email not in str(distributor)

    @pytest.mark.asyncio
    async def test_saving_and_reading_your_own(self):
        args = {"input": {
            "tenantId": str(self.brand_a.id), "userId": str(self.ba_user.id),
            "year": 2026, "eventTargetGoal": 4,
        }}
        saved = (await self.ask(self.client_a, SET, **args))["setGoals"]["user"]
        assert saved["firstName"] == "Quinn"
        assert (saved["lastName"], saved["email"]) == ("Z.", "")
        goal = await sync_to_async(Goal.objects.get)(user=self.ba_user)
        assert goal.event_target_goal == 4
        saved = (await self.ask(self.staff, SET, **args))["setGoals"]["user"]
        assert saved["lastName"] == "Zimmerman"
        own = await self.ask(self.ba_user, OWN, t=str(self.brand_a.id))
        assert own["goals"]["user"]["email"] == self.ba_user.email
