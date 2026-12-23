"""A made-up brand with two product lines that share two product names."""

from __future__ import annotations

from datetime import date, datetime, time
import json

from django.core.cache import cache
from django.utils import timezone
import pytest

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.products_sampled import PRODUCTS_SAMPLED_TYPES_KEY

START, END = date(2026, 9, 1), date(2026, 9, 28)
LAGOON, SUMMIT = "Lagoon Fizz", "The Summit Tonic"
# (line, name), oldest first: the older Quince is Lagoon's.
PRODUCTS = (
    (LAGOON, "Quince"),
    (LAGOON, "Fig"),
    (LAGOON, "Kelp"),
    (SUMMIT, "Quince"),
    (SUMMIT, "Fig"),
    (SUMMIT, "Birch"),
)
STORES = ("Corner Market", "Harbor Grocer")


def ticked(line: str, name: str, dash: str = " — ") -> str:
    return f"{line}{dash}{name}"


class TwoLineBrand(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        cache.clear()
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        settings.OPENAI_API_KEY = ""
        self.sys = self.get_system_user()
        self.kinds = {
            name: recap_models.CustomRecapFieldType.objects.get_or_create(
                name=name, defaults={"created_by": self.sys}
            )[0]
            for name in ("text", "number", "multiselect")
        }
        self.tenant = self.create_tenant(name="Made Up Drinks", slug="made-up-two-lines")
        self.by = {"tenant": self.tenant, "created_by": self.sys}
        self.state, _ = event_models.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.sys}
        )
        location = self.create_location(
            name="Town", code="TWN", zip_code="00000", tenant=self.tenant
        )
        self.stores = {
            name: self.create_retailer(
                name=name,
                address="1 Example Street",
                store_contact="manager",
                location=location,
                tenant=self.tenant,
            )
            for name in STORES
        }
        self.event_type = event_models.EventType.objects.create(
            name="Retail Sampling", slug="retail-sampling-two-lines", **self.by
        )
        self.request_type = self.create_request_type("Retail Sampling", self.tenant)
        self.section = recap_models.RecapSection.objects.create(name="Results", **self.by)
        self.lines = {
            name: event_models.ProductType.objects.create(name=name, **self.by)
            for name in (LAGOON, SUMMIT)
        }
        self.products = {pair: self.product(*pair) for pair in PRODUCTS}
        self.form = self.make_form("Demo Form")
        self.summit_form = self.make_form("Summit Form", [SUMMIT])

    def product(self, line, name, **more):
        return event_models.Product.objects.create(
            name=name, product_type=self.lines[line], **self.by, **more
        )

    def make_form(self, name, lines=None):
        return recap_models.CustomRecapTemplate.objects.create(
            name=name,
            event_type=self.event_type,
            product_samples=True,
            layout={PRODUCTS_SAMPLED_TYPES_KEY: lines} if lines else {},
            **self.by,
        )

    def field(self, form, name, kind="number"):
        return recap_models.CustomField.objects.get_or_create(
            custom_recap_template=form,
            name=name,
            defaults={
                "custom_field_type": self.kinds[kind],
                "recap_section": self.section,
                "created_by": self.sys,
            },
        )[0]

    def request(self, *products):
        request = event_models.Request.objects.create(
            name="Booking",
            date=timezone.make_aware(datetime.combine(START, time(12))),
            request_type=self.request_type,
            **self.by,
        )
        for product in products:
            event_models.RequestProduct.objects.create(
                request=request, product=product, **self.by
            )
        return request

    def answer(self, recap, name, value, kind="number"):
        return recap_models.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=self.field(recap.custom_recap_template, name, kind),
            value=str(value),
            created_by=self.sys,
        )

    def demo(
        self,
        *,
        ticks=(),
        poured=None,
        sold=None,
        total=None,
        sampled=None,
        booked=(),
        form=None,
        store=STORES[0],
        comment=None,
        day=START,
    ):
        """One approved demo recap. ``poured`` is keyed by (line, name), ``sold``
        by the words after "Units sold: "."""
        event = event_models.Event.objects.create(
            name="Demo",
            date=timezone.make_aware(datetime.combine(day, time(12))),
            event_type=self.event_type,
            retailer=self.stores[store],
            state=self.state,
            request=self.request(*booked) if booked else None,
            **self.by,
        )
        recap = recap_models.CustomRecap.objects.create(
            name="Recap",
            approved=True,
            event=event,
            retailer=self.stores[store],
            custom_recap_template=form or self.form,
            **self.by,
        )
        if ticks:
            self.answer(recap, "Products Sampled", json.dumps(list(ticks)), "multiselect")
        if sampled is not None:
            self.answer(recap, "Total consumers sampled", sampled)
        if total is not None:
            self.answer(recap, "Total cans sold", total)
        if comment:
            self.answer(recap, "Consumer feedback & quotes", comment, "text")
        for name, units in (sold or {}).items():
            self.answer(recap, f"Units sold: {name}", units)
        for pair, quantity in (poured or {}).items():
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=recap,
                product=self.products[pair],
                quantity=quantity,
                created_by=self.sys,
            )
        return recap
