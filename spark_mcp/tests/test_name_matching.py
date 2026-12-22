"""Finding an ambassador's name in free text (``spark_mcp.privacy``)."""

from __future__ import annotations

import pytest
from django.core.cache import cache

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import Retailer
from recaps.models import CustomRecap, CustomRecapTemplate
from spark_mcp.privacy import (
    BA_LABEL,
    Scrubber,
    _name_pattern,
    ambassador_names,
    has_phone,
    remove_phones,
)

FOUND = [
    ("Dana Reyes", "Dana Reyes led Omaha."),
    ("Dana Reyes", "dana reyes led Omaha."),
    ("Dana Reyes", "DANA REYES led Omaha."),
    ("Dana Reyes", "Omaha went well thanks to Dana  Reyes."),
    ("Dana Reyes", "Omaha went well thanks to Dana\u00a0Reyes."),
    ("Dana Reyes", "Omaha went well thanks to Dana\nReyes."),
    ("Dana Reyes", "Dana M. Reyes led Omaha."),
    ("Dana Reyes", "Dana Marie Reyes led Omaha."),
    ("Dana Reyes", "Lead: Reyes, Dana"),
    ("Dana Reyes", "Lead: Reyes, Dana M."),
    ("Dana Reyes", "Dana Reyes's store sold out."),
    ("Dana Reyes", "Dana Reyes\u2019 store sold out."),
    ("Dana Marie Reyes", "Dana Reyes led Omaha."),
    ("Dana Reyes Jr.", "Dana Reyes led Omaha."),
    ("Dana Reyes", "Dana Reyes, Jr. led Omaha."),
    ("Sean O'Brien", "Sean O\u2019Brien led Omaha."),
    ("Sean O\u2019Brien", "Sean O'Brien led Omaha."),
    ("Sean O'Brien", "Sean OBrien led Omaha."),
    ("Mar\u00eda Jos\u00e9 Garc\u00eda", "Maria Jose Garcia led Omaha."),
    ("Maria Garcia", "Mari\u0301a Garci\u0301a led Omaha."),
    ("Destiny Smith-Jones", "Destiny Smith Jones led Omaha."),
    ("Destiny Smith Jones", "Destiny Smith-Jones led Omaha."),
    ("Maria De La Cruz", "De La Cruz, Maria led Omaha."),
    ("Reyes, Dana", "Dana Reyes led Omaha."),
    ("Dana Reyes / Pat Kelly", "Pat Kelly led Omaha."),
    ("Austin May", "Austin May led Omaha."),
    ("Austin May", "In Austin May's words, it was busy."),
]

NOT_FOUND = [
    ("Austin May", "In Austin May was the strongest month."),
    ("Austin May", "In May, Austin was the strongest market."),
    ("Austin May", "We went to Austin. May was the strongest month."),
    ("Austin May", "Whole Foods Austin May 5 sold out."),
    ("Dana Reyes", "Dana and Reyes are towns."),
    ("Dana Reyes", "Dana, Reyes and Kelly are towns."),
    ("Dana Reyes", "Dana\n\nReyes"),
    ("Pat Kelly", "Pat's Liquor sold out."),
    ("Dallas Winter", "Dallas, Texas sold out."),
    ("Grace Long", "It did not take long, Grace said."),
    ("Dana Reyes", "Danae Reyes led Omaha."),
]


def _names(*names):
    pattern = _name_pattern(list(names))
    assert pattern is not None
    return pattern


@pytest.mark.parametrize(("name", "text"), FOUND)
def test_a_name_is_found_however_it_was_typed(name, text):
    assert _names(name).search(text)


@pytest.mark.parametrize(("name", "text"), NOT_FOUND)
def test_other_words_are_left_alone(name, text):
    names = _names(name)
    assert not names.search(text)
    assert names.sub(BA_LABEL, text) == text


def test_the_whole_name_goes_and_the_rest_stays():
    names = _names("Dana Reyes", "Maria De La Cruz")
    assert (
        names.sub(BA_LABEL, "Led by Dana M. Reyes Jr. and De La Cruz, Maria today.")
        == "Led by a brand ambassador. and a brand ambassador today."
    )
    assert names.sub(BA_LABEL, "Dana Reyes's table") == "a brand ambassador's table"


@pytest.mark.parametrize("nobody", [[], [""], ["Al"], ["123"]])
def test_no_names_is_no_pattern(nobody):
    assert _name_pattern(nobody) is None


def test_a_product_code_is_not_a_phone_number():
    assert not has_phone("UPC 0123456789 was out of stock.")
    assert remove_phones("SKU #0123456789") == "SKU #0123456789"
    assert has_phone("Text Dana at 4025550134.")
    assert has_phone("UPC 402-555-0134")
    assert remove_phones("UPC 0123456789, call 4025550134") == (
        "UPC 0123456789, call [phone removed]"
    )


@pytest.mark.django_db
class TestStandInNames(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Stand In Brand")
        self.actor = self.create_user(
            username="actor-names@test.com",
            email="actor-names@test.com",
            role=self.roles["spark_admin"],
        )
        self.etype = self.create_event_type("Retail Sampling", self.tenant)
        self.template = CustomRecapTemplate.objects.create(
            tenant=self.tenant,
            name="Brand recap",
            event_type=self.etype,
            created_by=self.actor,
        )
        self.event = self.create_event(
            name="Demo", tenant=self.tenant, address="1 Main St", event_type=self.etype
        )

    def _stand_in(self, name, ambassador=None):
        CustomRecap.objects.create(
            name="Recap",
            event=self.event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            external_ba_name=name,
            ambassador=ambassador,
            created_by=self.actor,
        )

    def test_a_store_typed_as_the_stand_in_is_not_hidden(self):
        Retailer.objects.create(
            name="Total Wine & More #123", tenant=self.tenant, created_by=self.actor
        )
        for name in ("Total Wine", "Pat Kelly", "Brand Ambassador"):
            self._stand_in(name)
        assert ambassador_names(self.tenant.id) == ["Pat Kelly"]
        text = Scrubber(self.tenant.id).text("Total Wine led. Pat Kelly ran it.")
        assert text == "Total Wine led. a brand ambassador ran it."

    def test_another_brands_store_does_not_count(self):
        other = self.create_tenant(name="Other Brand")
        Retailer.objects.create(name="Pat Kelly", tenant=other, created_by=self.actor)
        self._stand_in("Pat Kelly")
        assert ambassador_names(self.tenant.id) == ["Pat Kelly"]

    def test_a_registered_ambassador_stays_hidden_even_if_a_store_has_the_name(self):
        user = self.create_user(
            username="ba-names@test.com",
            email="ba-names@test.com",
            role=self.roles["ambassador"],
            first_name="Pat",
            last_name="Kelly",
        )
        Retailer.objects.create(
            name="Pat Kelly", tenant=self.tenant, created_by=self.actor
        )
        self._stand_in("Pat Kelly", ambassador=self.create_ambassador(user))
        assert ambassador_names(self.tenant.id) == ["Pat Kelly"]
