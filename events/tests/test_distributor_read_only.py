"""Distributor logins are read-only: every request and event change refuses them."""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from asgiref.sync import sync_to_async

from events import models as em
from events.tests.base import EventsGraphQLTestCase

WAVE = """
mutation($input: CreateRequestsWaveInput!) {
  createRequestsWave(input: $input) { success message successCount }
}
"""


@pytest.mark.django_db(transaction=True)
class TestDistributorReadOnly(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.tenant = self.create_tenant(name="Brand")
        self.admin = self.create_user(
            username="ro-admin", email="ro-admin@igniteproductions.co",
            role=self.roles["spark_admin"], is_staff=True,
        )
        self.client_user = self._member("ro-client")
        self.broker = self._member("ro-broker")
        distributor = em.Distributor.objects.create(
            tenant=self.tenant, name="UNFI West", created_by=self.admin
        )
        em.UserDistributor.objects.create(
            name="broker", user=self.broker, distributor=distributor,
            created_by=self.admin,
        )
        self.tz, _ = em.TimeZone.objects.get_or_create(
            code="PST", defaults={"name": "Pacific Standard Time", "offset": -8}
        )
        for slug in ("approved", "pending", "declined", "suspended", "archived"):
            for model in (em.RequestStatus, em.EventStatus):
                model.objects.create(
                    tenant=self.tenant, name=slug.title(), slug=slug,
                    is_default=slug == "approved", created_by=self.admin,
                )
        self.req_type = em.RequestType.objects.create(
            tenant=self.tenant, name="Retail Sampling", created_by=self.admin
        )
        self.ev_type = em.EventType.objects.create(
            tenant=self.tenant, name="Retail Sampling", is_default=True,
            created_by=self.admin,
        )
        when = datetime.datetime(2027, 1, 15, 18, tzinfo=datetime.timezone.utc)
        common = dict(
            tenant=self.tenant, date=when, start_time=when,
            end_time=when + datetime.timedelta(hours=4), address="1 Main St",
            timezone=self.tz, distributor=distributor, created_by=self.admin,
        )
        self.request = em.Request.objects.create(
            name="Demo", request_type=self.req_type,
            status=em.RequestStatus.objects.get(tenant=self.tenant, slug="pending"),
            **common,
        )
        self.event = em.Event.objects.create(
            name="Demo", event_type=self.ev_type, request=self.request,
            status=em.EventStatus.objects.get(tenant=self.tenant, slug="pending"),
            **common,
        )

    def _member(self, name):
        user = self.create_user(
            username=name, email=f"{name}@brand.test", role=self.roles["client"]
        )
        self.create_tenanted_user(user, self.tenant)
        return user

    def _wave(self, store="Store 9", **extra) -> dict:
        return {"input": {
            "tenantId": str(self.tenant.id),
            "requestTypeId": str(self.req_type.id),
            "defaultTimezoneId": str(self.tz.id),
            "items": [{
                "storeName": store, "address": "9 Oak Ave, Reno, NV 89501",
                "date": "2027-02-05", "startTime": "12:00", "endTime": "16:00",
            }],
            **extra,
        }}

    def _snapshot(self):
        return (
            list(em.Request.objects.order_by("id").values(
                "id", "name", "status_id", "deleted_at", "reviewed", "address")),
            list(em.Event.objects.order_by("id").values(
                "id", "name", "status_id", "address")),
        )

    async def _run(self, mutation, variables, user):
        return await self._execute_mutation(mutation, variables, user=user)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dry_run", [True, False])
    async def test_wave_is_refused(self, dry_run):
        before = await sync_to_async(self._snapshot)()
        res = await self._run(WAVE, self._wave(dryRun=dry_run), self.broker)
        assert res.data is None
        assert "read-only" in res.errors[0].message
        assert await sync_to_async(self._snapshot)() == before

    @pytest.mark.asyncio
    async def test_wave_still_works_for_brand_and_ignite(self):
        for user, store in ((self.client_user, "Store 9"), (self.admin, "Store 10")):
            res = await self._run(WAVE, self._wave(store, dryRun=True), user)
            out = res.data["createRequestsWave"]
            assert out["success"] is True, out["message"]

    @pytest.mark.asyncio
    async def test_every_other_request_and_event_change_is_refused(self):
        rid, eid, tid = str(self.request.id), str(self.event.id), str(self.tenant.id)
        times = {
            "date": "2027-02-05T00:00:00Z", "startTime": "2027-02-05T20:00:00Z",
            "endTime": "2027-02-06T00:00:00Z", "address": "2 New St",
        }
        request_input = {
            "name": "New", "tenantId": tid, "coordinates": [1.0, 2.0], "details": [], "products": [],
            "timezoneId": str(self.tz.id), "requestTypeId": str(self.req_type.id),
            **times,
        }
        cases = {
            "createRequest": ("CreateRequestInput", request_input),
            # Same date and times: moving a booked date has its own refusal.
            "updateRequest": ("UpdateRequestInput", {
                **request_input, "id": rid, "date": "2027-01-15T18:00:00Z",
                "startTime": "2027-01-15T18:00:00Z",
                "endTime": "2027-01-15T22:00:00Z"}),
            "bulkCloneRequest": ("BulkCloneRequestInput", {
                "sourceRequestId": rid, "copies": [{"dateIso": "2027-02-05"}]}),
            "createRecurringRequestSeries": ("CreateRecurringRequestSeriesInput", {
                "sourceRequestId": rid, "cadence": "weekly", "occurrences": 2}),
            "importRequestsBatch": ("ImportRequestsBatchInput", {
                "tenantId": tid, "file": "x.xlsx"}),
            "approveRequest": ("ApproveRequestInput", {"id": rid}),
            "declineRequest": ("DeclineRequestInput", {"id": rid}),
            "cancelDemo": ("CancelDemoInput", {"requestId": rid, "reason": "No stock"}),
            "deleteRequest": ("DeleteRequestInput", {"id": rid}),
            "upsertRequestReviewed": ("UpsertRequestReviewedInput", {
                "id": rid, "reviewed": True}),
            "createEvent": ("CreateEventInput", {
                "name": "New", "tenantId": tid, "eventTypeId": str(self.ev_type.id),
                "notes": "", **times}),
            "updateEvent": ("UpdateEventInput", {
                "id": eid, "tenantId": tid, "name": "Renamed"}),
            "suspendEvent": ("SuspendEventInput", {"id": eid}),
            "archiveEvent": ("ArchiveEventInput", {"id": eid}),
            "approveEvent": ("ApproveEventInput", {"id": eid}),
            "declineEvent": ("DeclineEventInput", {"id": eid}),
        }
        before = await sync_to_async(self._snapshot)()
        for field, (input_type, value) in cases.items():
            res = await self._run(
                f"mutation($input: {input_type}!) {{ {field}(input: $input) "
                "{ success message } }",
                {"input": value}, self.broker,
            )
            assert res.data is None, field
            assert "read-only" in res.errors[0].message, (field, res.errors)
            assert await sync_to_async(self._snapshot)() == before, field

    @pytest.mark.asyncio
    async def test_brand_user_can_still_approve(self):
        res = await self._run(
            "mutation($input: ApproveRequestInput!) { approveRequest(input: $input) "
            "{ success message } }",
            {"input": {"id": str(self.request.id)}}, self.client_user,
        )
        assert "read-only" not in (res.data["approveRequest"]["message"] or "")
        assert res.data["approveRequest"]["success"] is True

    @pytest.mark.asyncio
    async def test_every_schema_refuses_every_other_write(self):
        """The gate is on the operation, so a write nobody thought of is
        refused as well, including one hidden next to an allowed one."""
        from config.schema_ambassador import schema_ambassador
        from config.schema_client import schema_clients
        from config.schema_mobile import schema_mobile
        from config.schema_spark import schema_spark

        for schema in (schema_clients, schema_spark, schema_ambassador, schema_mobile):
            self.schema = schema
            root: Any = schema._schema.mutation_type
            field = next(
                f for f in root.fields if f.startswith(("create", "update", "clock"))
            )
            for query in (
                "mutation { %s }" % field,
                "mutation { __typename a: %s }" % field,
                "mutation { ...F } fragment F on Mutation { %s }" % field,
            ):
                request_ok = await self._gate(schema, query, self.client_user)
                assert request_ok is False, (field, query)
                assert await self._gate(schema, query, self.broker), (field, query)

    async def _gate(self, schema, query, user, headers=None) -> bool:
        """Whether the read-only gate refused this operation."""
        from types import SimpleNamespace

        from graphql import parse

        from events.distributor_scope import DistributorReadOnly

        gate: Any = DistributorReadOnly(execution_context=None)
        gate.execution_context = SimpleNamespace(
            context=SimpleNamespace(
                request=SimpleNamespace(user=user, headers=headers or {})
            ),
            graphql_document=parse(query), operation_name=None, variables={},
            result=None,
        )
        async for _ in gate.on_execute():
            pass
        return gate.execution_context.result is not None

    @pytest.mark.asyncio
    async def test_own_settings_still_work(self):
        res = await self._run(
            "mutation($input: SetMyPreferencesInput!) "
            "{ setMyPreferences(input: $input) { success message } }",
            {"input": {"prefs": {"timezone": "America/Denver"}}}, self.broker,
        )
        assert res.errors is None
        assert res.data["setMyPreferences"]["success"] is True

    @pytest.mark.asyncio
    async def test_switching_between_its_own_brands_works(self):
        def _brands():
            second, full, foreign = (
                self.create_tenant(name=name) for name in ("Second", "Full", "Foreign")
            )
            for brand in (second, full):
                self.create_tenanted_user(self.broker, brand)
            em.UserDistributor.objects.create(
                name="broker", user=self.broker, created_by=self.admin,
                distributor=em.Distributor.objects.create(
                    tenant=second, name="KeHE", created_by=self.admin
                ),
            )
            return second, full, foreign

        second, full, foreign = await sync_to_async(_brands)()
        # On to its other distributor brand, to one it reads in full, and back.
        for brand, works in (
            (second, True), (full, True), (self.tenant, True), (foreign, False),
        ):
            res = await self._run(
                "mutation($t: String) { switchWorkspaceContext(tenantUuid: $t) "
                "{ ok error targetUuid } }",
                {"t": str(brand.uuid)}, self.broker,
            )
            assert res.errors is None
            out = res.data["switchWorkspaceContext"]
            assert out["ok"] is works, (brand.name, out)
            assert out["targetUuid"] == (str(brand.uuid) if works else None)

    @pytest.mark.asyncio
    async def test_full_client_of_another_brand_can_write_there(self):
        other = await sync_to_async(self.create_tenant)(name="Other")
        await sync_to_async(self.create_tenanted_user)(self.broker, other)
        add = (
            "mutation($input: CreateProductTypeInput!) "
            "{ createProductType(input: $input) { success message } }"
        )
        for tenant, works in ((other, True), (self.tenant, False), (None, False)):
            named = {"tenantId": str(tenant.id)} if tenant else {}
            res = await self._run(add, {"input": {"name": "Tea", **named}}, self.broker)
            done = bool(res.data and res.data["createProductType"]["success"])
            assert done is works, (tenant, res.errors, res.data)

    def _full_brand_with_requests(self):
        """The broker is a full member of a second brand with two pending requests."""
        other = self.create_tenant(name="Other")
        self.create_tenanted_user(self.broker, other)
        for slug in ("approved", "pending", "declined"):
            for model in (em.RequestStatus, em.EventStatus):
                model.objects.create(
                    tenant=other, name=slug.title(), slug=slug,
                    is_default=slug == "approved", created_by=self.admin,
                )
        em.EventType.objects.create(
            tenant=other, name="Retail Sampling", is_default=True,
            created_by=self.admin,
        )
        kind = em.RequestType.objects.create(
            tenant=other, name="Retail Sampling", created_by=self.admin
        )
        pending = em.RequestStatus.objects.get(tenant=other, slug="pending")
        when = datetime.datetime(2027, 1, 15, 18, tzinfo=datetime.timezone.utc)
        return other, [
            em.Request.objects.create(
                tenant=other, name=name, request_type=kind, status=pending, date=when,
                start_time=when, end_time=when + datetime.timedelta(hours=4),
                address="1 Main St", timezone=self.tz, created_by=self.admin,
            )
            for name in ("One", "Two")
        ]

    @pytest.mark.asyncio
    async def test_request_decisions_follow_the_brand_of_the_request(self):
        other, (first, second) = await sync_to_async(self._full_brand_with_requests)()
        decide = "mutation($input: %sInput!) { %s(input: $input) { success message } }"
        for field, target in (("approveRequest", first), ("declineRequest", second)):
            query = decide % (field[0].upper() + field[1:], field)
            # No brand named: the request says which brand it is.
            res = await self._run(query, {"input": {"id": str(target.id)}}, self.broker)
            assert res.errors is None, res.errors
            assert res.data[field]["success"] is True, res.data

            before = await sync_to_async(self._snapshot)()
            res = await self._run(
                query, {"input": {"id": str(self.request.id)}}, self.broker
            )
            assert not (res.data and res.data[field]["success"]), field
            assert await sync_to_async(self._snapshot)() == before, field

            one = "mutation { %s(input: {id: 1}) { success } }" % field
            for brand, refused in ((self.tenant, True), (other, False)):
                headers = {"X-Spark-Tenant": str(brand.uuid)}
                got = await self._gate(self.schema, one, self.broker, headers)
                assert got is refused, (field, brand.name)
            # Next to a write that relies on the call for its brand.
            both = "mutation { %s(input: {id: 1}) { success } createEvent }" % field
            assert await self._gate(self.schema, both, self.broker), field
