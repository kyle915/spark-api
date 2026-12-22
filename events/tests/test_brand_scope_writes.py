"""A brand's requests, events and products link to that brand's own rows."""

from datetime import timedelta

import pytest

from events import models
from tenants.models import TenantedUser
from utils.tests.client_access_base import ClientAccessCase


@pytest.mark.django_db(transaction=True)
class TestBrandLinks(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _catalogs(self, _brands):
        by = {"created_by": self.staff}
        self.zone = models.TimeZone.objects.create(name="CT", code="CT", offset=-6, **by)
        self.rows = {}
        for brand, request in (
            (self.brand_a, self.request_2), (self.brand_b, self.request_b)
        ):
            for model in (models.EventStatus, models.RequestStatus):
                for slug in ("approved", "pending"):
                    if not model.objects.filter(tenant=brand, slug=slug).exists():
                        model.objects.create(
                            name=slug.title(), slug=slug, tenant=brand, **by
                        )
            kind = models.ProductType.objects.create(
                name=f"{brand.name} line", tenant=brand, **by
            )
            self.rows[brand] = {
                "product_type": kind,
                "product": models.Product.objects.create(
                    name=f"{brand.name} can", product_type=kind, tenant=brand, **by
                ),
                "event_type": models.EventType.objects.create(
                    name=f"{brand.name} demo", tenant=brand, **by
                ),
                "request": request,
                "retailer": request.retailer,
                "distributor": request.distributor,
                "request_type": request.request_type,
            }

    def _times(self):
        start = self.now + timedelta(days=9)
        return {
            "date": start.date().isoformat(),
            "startTime": start.isoformat(),
            "endTime": (start + timedelta(hours=3)).isoformat(),
            "address": "9 New St",
        }

    def _request(self, **changes):
        own = self.rows[self.brand_a]
        return {
            "name": "New demo", **self._times(), "coordinates": [1.0, 2.0],
            "timezoneId": str(self.zone.pk),
            "requestTypeId": str(own["request_type"].pk),
            "retailerId": str(own["retailer"].pk),
            "distributorId": str(own["distributor"].pk),
            "details": [], "products": [{"productId": str(own["product"].pk)}],
            **changes,
        }

    def _event(self, **changes):
        own = self.rows[self.brand_a]
        return {
            "name": "New event", **self._times(), "notes": "",
            "eventTypeId": str(own["event_type"].pk),
            "retailerId": str(own["retailer"].pk),
            "distributorId": str(own["distributor"].pk),
            "timezoneId": str(self.zone.pk),
            **changes,
        }

    async def _write(self, user, field, values, kind=None):
        kind = kind or f"{field[0].upper()}{field[1:]}Input"
        query = "mutation W($input: %s!) { %s(input: $input) { success message } }" % (
            kind, field
        )
        return (await self.ask(user, query, input=values))[field]

    async def _counts(self):
        return [
            await model.objects.acount()
            for model in (models.Request, models.Event, models.Product,
                          models.RequestProduct)
        ]

    @pytest.mark.asyncio
    async def test_new_rows_link_to_the_same_brand(self):
        other = {key: str(row.pk) for key, row in self.rows[self.brand_b].items()}
        product = [{"productId": other["product"]}]
        refused = [
            ("createProduct", {"name": "Can", "productTypeId": other["product_type"]},
             "Product type not found."),
            ("createRequest", self._request(retailerId=other["retailer"]),
             "Retailer not found."),
            ("createRequest", self._request(distributorId=other["distributor"]),
             "Distributor not found."),
            ("createRequest", self._request(requestTypeId=other["request_type"]),
             "Request type not found."),
            ("createRequest", self._request(products=product), "Product not found."),
            ("createEvent", self._event(retailerId=other["retailer"]),
             "Retailer not found."),
            ("createEvent", self._event(eventTypeId=other["event_type"]),
             "Event type not found."),
            ("createEventWithRequest", {
                "request": self._request(retailerId=other["retailer"]),
                "event": self._event()}, "Retailer not found."),
            ("createEventWithRequest", {
                "request": self._request(),
                "event": self._event(distributorId=other["distributor"])},
             "Distributor not found."),
        ]
        before = await self._counts()
        for field, values, message in refused:
            answer = await self._write(self.client_a, field, values)
            assert answer == {"success": False, "message": message}, (field, values)
        assert await self._counts() == before
        answer = await self._write(
            self.client_a, "createEvent", self._event(requestId=other["request"])
        )
        assert answer["success"] is False
        assert await self._counts() == before

    @pytest.mark.asyncio
    async def test_edits_link_to_the_same_brand(self):
        other = {key: str(row.pk) for key, row in self.rows[self.brand_b].items()}
        own = self.rows[self.brand_a]
        event = {"id": str(self.event_2.pk)}
        # Its events move through rescheduleEvent, so the request keeps its times.
        request = self._request(id=str(self.request_2.pk), **{
            key: value.isoformat() for key, value in (
                ("date", self.request_2.date),
                ("startTime", self.request_2.start_time),
                ("endTime", self.request_2.end_time))
        })
        before = await self._counts()
        for field, values, message in (
            ("updateProduct", {
                "id": str(own["product"].pk), "name": "Can",
                "productTypeId": other["product_type"]}, "Product type not found."),
            ("updateEvent", {**event, "requestId": other["request"]},
             "Request not found."),
            ("updateEvent", {**event, "retailerId": other["retailer"]},
             "Retailer not found."),
            ("updateRequest", {**request, "retailerId": other["retailer"]},
             "Retailer not found."),
            ("updateRequest", {**request, "products": [
                {"productId": other["product"]}]}, "Product not found."),
        ):
            answer = await self._write(self.client_a, field, values)
            assert answer == {"success": False, "message": message}, (field, values)
        assert await self._counts() == before
        assert await models.Event.objects.filter(
            pk=self.event_2.pk, request=self.request_2
        ).aexists()

        for field, values in (
            ("updateEvent", {**event, "retailerId": str(own["retailer"].pk)}),
            ("updateRequest", request),
        ):
            answer = await self._write(self.client_a, field, values)
            assert answer["success"] is True, (field, answer)

    @pytest.mark.asyncio
    async def test_an_old_link_does_not_block_an_edit(self):
        """A row saved with a shared store before today can still be edited."""
        store = self.rows[self.brand_b]["retailer"]
        await models.Event.objects.filter(pk=self.event_2.pk).aupdate(retailer=store)
        answer = await self._write(self.client_a, "updateEvent", {
            "id": str(self.event_2.pk), "retailerId": str(store.pk), "notes": "Hi",
        })
        assert answer["success"] is True, answer

    @pytest.mark.asyncio
    async def test_the_assigned_manager_is_someone_the_brand_knows(self):
        async def _assign(user, person):
            answer = await self._write(user, "updateEvent", {
                "id": str(self.event_2.pk), "rmmAsignedId": str(person.pk),
            })
            return answer["success"], answer["message"]

        refused = (False, "User not found.")
        assert await _assign(self.client_a, self.client_b) == refused
        assert await models.Event.objects.filter(
            pk=self.event_2.pk, rmm_asigned=None
        ).aexists()
        for person in (self.client_a, self.distributor_user, self.staff):
            assert (await _assign(self.client_a, person))[0], person.email
        assert (await _assign(self.staff, self.client_b))[0]

    @pytest.mark.asyncio
    async def test_own_brand_and_staff_writes_still_work(self):
        for field, values in (
            ("createProduct", {
                "name": "Can",
                "productTypeId": str(self.rows[self.brand_a]["product_type"].pk)}),
            ("createRequest", self._request()),
            ("createEvent", self._event()),
            ("createEvent", self._event(requestId=str(self.request_2.pk))),
            ("createEventWithRequest", {
                "request": self._request(), "event": self._event()}),
        ):
            answer = await self._write(self.client_a, field, values)
            assert answer["success"] is True, (field, answer)
        # Someone on both brands may use either brand's stores.
        await TenantedUser.objects.acreate(
            user=self.client_a, tenant=self.brand_b, created_by=self.staff
        )
        shared = self._event(
            tenantId=str(self.brand_a.pk),
            retailerId=str(self.rows[self.brand_b]["retailer"].pk),
        )
        for user in (self.client_a, self.staff):
            answer = await self._write(user, "createEvent", shared)
            assert answer["success"] is True, (user.email, answer)
