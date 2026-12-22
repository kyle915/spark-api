"""Two brands and one of every kind of login, for "who may read this" tests.

Brand A runs two demos for two distributors, brand B runs one. ``self.ba`` is
booked on brand A's first demo; ``self.other_ba`` has only applied to it.
"""

import json
import uuid
from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from ambassadors.models import AmbassadorEvent
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events.models import UserDistributor

CLIENTS_PATH = "/api/v1/graphql/clients"

# Anything here in a brand user's response is a leak. The last name is one no
# other row uses, so "Quinn Z." passes and "Quinn Zimmerman" does not.
PRIVATE = ("Zimmerman", "quinn.private", "555-0142", "Vandermeer", "omar.private")


class ClientAccessCase(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def _brands(self, db):
        self.schema = schema_clients
        self.endpoint_path = CLIENTS_PATH
        self.roles = self.setup_default_roles()
        self.uid = uuid.uuid4().hex[:8]
        self.now = timezone.now()
        self.brand_a = self.create_tenant(name=f"Brand A {self.uid}")
        self.brand_b = self.create_tenant(name=f"Brand B {self.uid}")

        self.staff = self._login("staff", "spark_admin", is_staff=True)
        self.client_a = self._login("client_a", "client", self.brand_a)
        self.client_b = self._login("client_b", "client", self.brand_b)
        self.distributor_user = self._login("dist", "client", self.brand_a)
        self.ba_user = self._login(
            "quinn.private", "ambassador", self.brand_a,
            first_name="Quinn", last_name="Zimmerman",
        )
        self.other_ba_user = self._login(
            "omar.private", "ambassador", self.brand_a,
            first_name="Omar", last_name="Vandermeer",
        )
        self.ba = self.create_ambassador(self.ba_user, phone="312-555-0142")
        self.other_ba = self.create_ambassador(self.other_ba_user)

        self.request_1, self.event_1, self.distributor_1 = self._demo(
            self.brand_a, "Store One"
        )
        self.request_2, self.event_2, _ = self._demo(self.brand_a, "Store Two")
        self.request_b, self.event_b, _ = self._demo(self.brand_b, "Store Bee")
        UserDistributor.objects.create(
            name="Rep",
            distributor=self.distributor_1,
            user=self.distributor_user,
            created_by=self.get_system_user(),
        )
        self.booking = self._book(self.ba, self.event_1, approved=True)
        self.application = self._book(self.other_ba, self.event_1, approved=False)

    def clients(self):
        return [self.client_b, self.client_a, self.distributor_user]

    def _login(self, name, role, tenant=None, **kwargs):
        email = f"{name}.{self.uid}@test.com"
        user = self.create_user(
            username=email, email=email, role=self.roles[role], **kwargs
        )
        if tenant is not None:
            self.create_tenanted_user(user, tenant)
        return user

    def _demo(self, tenant, store):
        """(request, event, distributor) that ended two days ago."""
        location = self.create_location("Chicago", "IL", "60601", tenant)
        distributor = self.create_distributor(
            f"{store} Distributing", "d@test.com", location, tenant
        )
        retailer = self.create_retailer(store, f"1 {store} St", "", location, tenant)
        start = self.now - timedelta(days=2, hours=3)
        request = self.create_request(
            name=f"{store} demo",
            date=start,
            start_time=start,
            end_time=start + timedelta(hours=3),
            address=f"1 {store} St",
            client=self.create_client(f"{store} contact", "c@test.com", tenant),
            distributor=distributor,
            retailer=retailer,
            request_type=self.create_request_type(f"Demo {store}", tenant),
            tenant=tenant,
        )
        event = self.create_event(
            f"{store} demo", tenant, f"1 {store} St",
            date=start, start_time=start, end_time=start + timedelta(hours=3),
            request=request, distributor=distributor, retailer=retailer,
        )
        return request, event, distributor

    def _book(self, ambassador, event, *, approved):
        return AmbassadorEvent.objects.create(
            ambassador=ambassador,
            event=event,
            tenant=event.tenant,
            is_approved=approved,
            created_by=self.get_system_user(),
        )

    async def ask(self, user, query, **variables):
        """``data`` for this login. A GraphQL error fails the test: Relay drops
        the whole page on one, so these fields must answer, not raise."""
        user = await sync_to_async(type(user).objects.get)(pk=user.pk)
        result = await self._execute_mutation(
            query, variables, self.endpoint_path, user=user
        )
        assert result.errors is None, result.errors
        return result.data

    async def assert_private(self, query, field, empty, users=None, **variables):
        """Everyone outside Ignite gets ``empty``; staff still get something."""
        for user in users or (
            self.client_b, self.client_a, self.distributor_user, self.other_ba_user
        ):
            data = await self.ask(user, query, **variables)
            assert _shape(data[field]) == empty, (user.email, data[field])
        staff = await self.ask(self.staff, query, **variables)
        assert _shape(staff[field]) != empty, "staff lost this"
        return staff[field]

    @staticmethod
    def assert_no_private(data):
        text = json.dumps(data)
        for word in PRIVATE:
            assert word not in text, word


def _shape(value):
    """A connection as its list of nodes; anything else unchanged."""
    if isinstance(value, dict) and "edges" in value:
        return [edge["node"] for edge in value["edges"]]
    return value
