"""Distributor logins are read-only: every request and event change refuses them."""

from __future__ import annotations

import datetime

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
        out = res.data["createRequestsWave"]
        assert out["success"] is False
        assert "read-only" in out["message"]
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
            assert not res.errors, (field, res.errors)
            out = res.data[field]
            assert out["success"] is False, field
            assert "read-only" in out["message"], (field, out["message"])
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
