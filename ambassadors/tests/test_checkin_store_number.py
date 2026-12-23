"""The recap form's store number: when a BA is asked, what is saved, and that
skipping it never gets in the way of filing the recap."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import Client as DjangoClient
from django.urls import reverse
from django.utils import timezone

from ambassadors import checkin_web
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.checkin_tokens import make_checkin_session_token
from events.models import Request, RequestType
from recaps.models import CustomRecap, CustomRecapTemplate, FileType
from recaps.store_numbers import stamp_of, stamped, store_number_ask

ADDRESS = "2701 E 7th St, Austin, TX 78702"


@pytest.mark.django_db(transaction=True)
class TestCheckinStoreNumber(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.actor = self.create_user(
            username="actor@csn.test",
            email="actor@csn.test",
            role=self.roles["spark_admin"],
        )
        self.ba = self.create_ambassador(
            self.create_user(
                username="ba@csn.test",
                email="ba@csn.test",
                role=self.roles["ambassador"],
            )
        )
        FileType.objects.get_or_create(
            name="image", defaults={"created_by": self.actor}
        )
        self.http = DjangoClient()
        self.tenant = self.create_tenant(name="Liquid Death", slug="liquid-death")

    def _event(
        self, *, tenant=None, name="HEB demo", address=ADDRESS, kind="Retail Sampling",
        number=None, code="LD-CSN",
    ):  # fmt: skip
        tenant = tenant or self.tenant
        event_type = self.create_event_type(kind, tenant)
        CustomRecapTemplate.objects.create(
            tenant=tenant, name="Recap", event_type=event_type, created_by=self.actor
        )
        request = None
        if number is not None:
            request = Request.objects.create(
                name=name, tenant=tenant, address=address, store_number=number,
                retailer_name="H-E-B", created_by=self.actor, date=timezone.now(),
                request_type=RequestType.objects.create(
                    name="Retail", tenant=tenant, created_by=self.actor
                ),
            )  # fmt: skip
        event = self.create_event(
            name=name,
            tenant=tenant,
            address=address,
            event_type=event_type,
            date=timezone.now(),
        )
        event.walkup_code, event.request = code, request
        event.save(update_fields=["walkup_code", "request"])
        return event

    def _file(self, event, **extra):
        res = self.http.post(
            reverse("events.public_checkin_recap", kwargs={"code": event.walkup_code}),
            data={
                "session": make_checkin_session_token(event.id, self.ba.id),
                "fieldValues": [],
                "files": [{"blobName": f"recap_files/checkin/{event.uuid}/a.jpg"}],
                **extra,
            },
            content_type="application/json",
        )
        assert res.status_code == 200, res.content
        recap = CustomRecap.objects.get(event=event)
        return recap, stamp_of(recap.location_fill).get("source", "")

    # Asking

    def test_asks_at_a_retail_demo_at_a_known_chain(self):
        assert store_number_ask(self._event()) == {"number": ""}

    def test_is_filled_in_when_spark_knows_the_number(self):
        assert store_number_ask(self._event(number="0614")) == {
            "number": "614",
        }

    def test_a_placeholder_is_not_filled_in(self):
        ask = store_number_ask(self._event(number="HEB-78702"))
        assert ask == {"number": ""}

    @pytest.mark.parametrize(
        "event",
        [
            {"name": "Joe's Corner Shop"},
            {"name": "Zilker Park sampling"},
            {"kind": "Special Event"},
            {"kind": "On-Premise"},
        ],
    )
    def test_never_asks_elsewhere(self, event):
        assert store_number_ask(self._event(**event)) is None

    def _context(self, event):
        return checkin_web.build_public_context(event, ambassador=self.ba)

    def test_the_form_gets_it_only_once_signed_in_and_never_for_torch(self):
        event = self._event(number="614")
        assert self._context(event)["storeNumberAsk"] == {
            "number": "614",
        }
        assert "storeNumberAsk" not in checkin_web.build_public_context(event)
        torch = self.create_tenant(name="Torch THC", slug="keee-torch-thc")
        payload = self._context(self._event(tenant=torch, code="TH-CSN"))
        assert "storeNumberAsk" not in payload
        assert "storeIdentity" in payload

    def test_a_failure_never_blocks_check_in(self):
        event = self._event()
        with patch(
            "recaps.store_numbers.store_number_ask", side_effect=ValueError("x")
        ):
            assert "storeNumberAsk" not in self._context(event)

    # Saving

    def test_what_the_ba_types_is_saved_and_the_title_stays(self):
        event = self._event()
        recap, source = self._file(event, storeNumber="#0614", storeNumberShown="")
        assert (recap.store_number, source, recap.name) == (
            "614",
            "ba_typed",
            "HEB demo",
        )
        record = stamp_of(recap.location_fill)
        assert (record["chain"], record["address"]) == ("H-E-B", ADDRESS)

    def test_the_bas_number_wins_over_the_requests(self):
        event = self._event(number="614")
        recap, source = self._file(event, storeNumber="615", storeNumberShown="614")
        assert (recap.store_number, source) == ("615", "ba_typed")

    def test_a_kept_and_an_emptied_prefill(self):
        kept, source = self._file(
            self._event(number="614"), storeNumber="614", storeNumberShown="614"
        )
        assert (kept.store_number, source) == ("614", "ba_kept")
        emptied, source = self._file(
            self._event(number="614", code="LD-CSN2", address="100 Congress Ave, Austin, TX 78701"),
            storeNumber="", storeNumberShown="614",
        )  # fmt: skip
        assert (emptied.store_number, source) == ("", "ba_cleared")

    def test_skipping_it_files_the_recap_and_leaves_the_rest_to_spark(self):
        recap, source = self._file(self._event(), storeNumber="", storeNumberShown="")
        assert (recap.store_number, source) == ("", "")
        # Words are not a number, and never stop the recap.
        recap, source = self._file(
            self._event(code="LD-CSN3"), storeNumber="no idea", storeNumberShown=""
        )
        assert (recap.store_number, source) == ("", "")
        # A page from before this change does not send the box at all; the
        # background step still takes the request's number.
        recap, source = self._file(self._event(code="LD-CSN4", number="614"))
        assert (recap.store_number, source) == ("614", "request_store_number")

    def test_filing_again_corrects_it_but_not_what_staff_set(self):
        event = self._event()
        self._file(event, storeNumber="614", storeNumberShown="")
        recap, source = self._file(event, storeNumber="615", storeNumberShown="")
        assert (recap.store_number, source) == ("615", "ba_typed")
        CustomRecap.objects.filter(pk=recap.pk).update(
            store_number="700", location_fill=stamped({}, "700", "staff")
        )
        recap, source = self._file(event, storeNumber="615", storeNumberShown="")
        assert (recap.store_number, source) == ("700", "staff")

    def test_torch_saves_the_number_and_keeps_its_title(self):
        torch = self.create_tenant(name="Torch THC", slug="keee-torch-thc")
        event = self._event(tenant=torch, name="Walk in", code="TH-CSN")
        recap, source = self._file(
            event, storeName="Total Wine & More", storeNumber="903"
        )
        assert (recap.name, recap.store_number, source) == (
            "Total Wine & More #903", "903", "ba_typed",
        )  # fmt: skip
        none = self._event(tenant=torch, name="Walk in", code="TH-CSN2")
        recap, _source = self._file(none, storeName="Big Bend Liquor", storeNumber="")
        assert (recap.name, recap.store_number) == ("Big Bend Liquor", "")
