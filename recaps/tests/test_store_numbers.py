"""Store numbers on recaps: what each source gives, what is left blank, what
staff can do, and that a client never sees a suggestion.

Nothing here reaches the network: the web lookup is patched.
"""

from __future__ import annotations

from datetime import datetime
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.test import Client as DjangoClient
from django.test import override_settings
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from recaps import models as recap_models
from recaps import store_number_lookup, store_numbers
from recaps.recap_location import _CHAIN_BY_KEY, run
from recaps.store_number_lookup import Lookup
from recaps.store_numbers import (
    LOOKUP_FOUND,
    LOOKUP_NOTHING,
    LOOKUP_SUGGESTED,
    clean_number,
    fill_recap_store_number,
    numbered_chain,
    stamp_of,
    text_number,
)

ADDRESS = "2701 E 7th St, Austin, TX 78702"
OTHER_ADDRESS = "100 Congress Ave, Austin, TX 78701"
URL = "https://www.heb.com/heb-store/US/tx/austin/east-7th-91"


# ─── Pure rules ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "number"),
    [
        ("614", "614"), ("#0614", "614"), ("Store 614", "614"), ("store #614", "614"),
        ("T-1234", "1234"), (" 614 ", "614"),
        # A placeholder the importer wrote: chain-ZIP.
        ("HEB-78702", ""),
        ("614 Main St", ""), ("don't know", ""), ("", ""), (None, ""), ("0", ""), ("1234567", ""),
    ],
)  # fmt: skip
def test_clean_number(value, number):
    assert clean_number(value) == number


@pytest.mark.parametrize(
    ("text", "chain", "number"),
    [
        ("H-E-B #614", "H-E-B", "614"),
        ("HEB 540", "H-E-B", "540"),
        ("Kroger Store 412 Houston", "Kroger", "412"),
        ("Kroger Mueller #412", "Kroger", "412"),
        ("Total Wine & More (Sarasota) #903", "Total Wine & More", "903"),
        ("Walmart Supercenter 1234", "Walmart", "1234"),
        ("CVS Pharmacy #04412", "CVS", "4412"),
        # Not store numbers.
        ("HEB #2", "H-E-B", ""),
        ("HEB - Shift #12", "H-E-B", ""),
        ("HEB suite #200", "H-E-B", ""),
        ("HEB 2026 demo", "H-E-B", ""),
        ("HEB 10 - 2pm", "H-E-B", ""),
        ("HEB store 10 - 2pm", "H-E-B", ""),
        ("Whole Foods 06/21", "Whole Foods Market", ""),
        ("Kroger 100 samples", "Kroger", ""),
        ("Kroger 78702", "Kroger", ""),
        ("HEB 1234 Main St", "H-E-B", ""),
        ("HEB Store 2701 E 7th St", "H-E-B", ""),
        # Another chain is named first.
        ("Kroger near HEB #614", "H-E-B", ""),
    ],
)
def test_text_number(text, chain, number):
    assert text_number(text, chain, _CHAIN_BY_KEY) == number


def test_an_address_gives_a_number_only_next_to_the_chain():
    keys = _CHAIN_BY_KEY
    assert (
        text_number(f"H-E-B #614, {ADDRESS}", "H-E-B", keys, in_address=True) == "614"
    )
    for text in (
        f"HEB, {ADDRESS}, Suite #120",
        "HEB Mueller #614, 1 A St",
        "HEB 614, 1 A St",
    ):
        assert text_number(text, "H-E-B", keys, in_address=True) == ""


def test_the_house_number_is_never_a_store_number():
    assert text_number("HEB 2701", "H-E-B", _CHAIN_BY_KEY, house_number="2701") == ""
    assert text_number("HEB #2701", "H-E-B", _CHAIN_BY_KEY, house_number="2701") == ""


def test_numbered_chain():
    assert numbered_chain("H-E-B Mueller") == "H-E-B"
    assert numbered_chain("Total Wine (Sarasota)") == "Total Wine & More"
    assert numbered_chain("Target #1234") == "Target"
    assert numbered_chain("Target Practice Range") == ""
    assert numbered_chain("Joe's Corner Shop") == ""


# ─── Recaps ─────────────────────────────────────────────────────────


class StoreNumberCase(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Brand A", slug="brand-a")
        self.other_tenant = self.create_tenant(name="Brand B", slug="brand-b")
        self.setups = {t.id: self._setup(t) for t in (self.tenant, self.other_tenant)}
        self.ba = self.create_ambassador(
            self.create_user(
                username="ba@sn.test", email="ba@sn.test", role=self.roles["ambassador"]
            )
        )
        self.file_type = recap_models.FileType.objects.create(
            name="image", created_by=self.sys
        )

    def _setup(self, tenant):
        et = event_models.EventType.objects.create(
            name="Retail Sampling",
            slug=f"sn-{tenant.slug}",
            tenant=tenant,
            created_by=self.sys,
        )
        return SimpleNamespace(
            event_type=et,
            template=recap_models.CustomRecapTemplate.objects.create(
                name="Retail", event_type=et, tenant=tenant, created_by=self.sys
            ),
            request_type=event_models.RequestType.objects.create(
                name="Retail", tenant=tenant, created_by=self.sys
            ),
        )

    def _request(
        self, *, tenant=None, chain="H-E-B", address=ADDRESS, number="", **kwargs
    ):
        tenant = tenant or self.tenant
        return event_models.Request.objects.create(
            name="Gig", request_type=self.setups[tenant.id].request_type, tenant=tenant,
            created_by=self.sys, date=timezone.make_aware(datetime(2026, 10, 6, 18)),
            address=address, retailer_name=chain, store_number=number, **kwargs,
        )  # fmt: skip

    def _recap(
        self, *, tenant=None, name="Demo", address=ADDRESS, chain="H-E-B", number="", request=None,
        **kwargs,
    ):  # fmt: skip
        tenant = tenant or self.tenant
        event = event_models.Event.objects.create(
            name=name, tenant=tenant, address=address, request=request,
            date=timezone.make_aware(datetime(2026, 10, 6, 18)),
            event_type=self.setups[tenant.id].event_type, created_by=self.sys, updated_by=self.sys,
        )  # fmt: skip
        retailer = None
        if chain:
            retailer, _ = event_models.Retailer.objects.get_or_create(
                name=chain, tenant=tenant, defaults={"created_by": self.sys}
            )
        return recap_models.CustomRecap.objects.create(
            name=name, approved=True, submitted_at=event.date, event=event, tenant=tenant,
            custom_recap_template=self.setups[tenant.id].template, created_by=self.sys,
            ambassador=self.ba, retailer=retailer, store_number=number, **kwargs,
        )  # fmt: skip

    def _receipt(
        self, recap, number, *, merchant="H-E-B", address="", city="", state=""
    ):
        file = recap_models.CustomRecapFile.objects.create(
            name="r.jpg", url=f"recap_files/{recap.id}-{number}.jpg", custom_recap=recap,
            file_type=self.file_type, created_by=self.sys,
        )  # fmt: skip
        return recap_models.ReceiptReading.objects.create(
            custom_recap_file=file, status="read", merchant=merchant, store_number=number,
            address=address, city=city, state_code=state,
        )  # fmt: skip

    def _number(self, recap):
        """What the background step fills, and from where."""
        fill_recap_store_number(recap.id)
        recap.refresh_from_db()
        return recap.store_number, stamp_of(recap.location_fill).get("source", "")

    def _run(self, **kwargs):
        kwargs.setdefault("use_ai", False)
        return run(kwargs.pop("tenant", self.tenant), **kwargs)


class TestSources(StoreNumberCase):
    def test_the_requests_number(self):
        recap = self._recap(request=self._request(number="0614"))
        assert self._number(recap) == ("614", "request_store_number")
        record = stamp_of(recap.location_fill)
        assert (record["chain"], record["address"], record["before"]) == (
            "H-E-B",
            ADDRESS,
            "",
        )

    def test_a_placeholder_is_not_a_number(self):
        assert self._number(self._recap(request=self._request(number="HEB-78702"))) == (
            "",
            "",
        )

    def test_the_request_of_another_store_or_chain_is_not_used(self):
        moved = self._recap(address=OTHER_ADDRESS, request=self._request(number="614"))
        assert self._number(moved) == ("", "")
        swapped = self._recap(chain="Kroger", request=self._request(number="614"))
        assert self._number(swapped) == ("", "")

    def test_a_number_in_the_title(self):
        assert self._number(self._recap(name="H-E-B #614"))[0] == "614"

    def test_a_receipt_of_the_same_store(self):
        recap = self._recap()
        self._receipt(
            recap, "614", address="2701 East 7th Street", city="Austin", state="TX"
        )
        assert self._number(recap) == ("614", "receipt")

    def test_a_receipt_from_another_chain_or_town_is_not_used(self):
        chain = self._recap()
        self._receipt(chain, "614", merchant="Kroger")
        assert self._number(chain) == ("", "")
        town = self._recap()
        self._receipt(town, "614", city="Houston", state="TX")
        assert self._number(town) == ("", "")
        state = self._recap()
        self._receipt(state, "614", state="NM")
        assert self._number(state) == ("", "")
        street = self._recap()
        self._receipt(
            street, "614", address="100 Congress Ave", city="Austin", state="TX"
        )
        assert self._number(street) == ("", "")

    def test_another_visit_at_the_same_address(self):
        self._recap(number="614")
        spelled = self._recap(address="2701 East 7th Street, Austin, TX 78702")
        assert self._number(spelled) == ("614", "same_address")
        named = self._recap(address=f"HEB, {ADDRESS}")
        assert self._number(named) == ("614", "same_address")
        elsewhere = self._recap(address=OTHER_ADDRESS)
        assert self._number(elsewhere) == ("", "")
        same_street_other_town = self._recap(address="2701 E 7th St, Waco, TX 76701")
        assert self._number(same_street_other_town) == ("", "")

    def test_a_request_at_the_same_address(self):
        self._request(number="614")
        assert self._number(self._recap()) == ("614", "same_address")

    def test_two_visits_that_disagree_leave_it_blank_and_are_reported(self):
        self._recap(number="614")
        self._recap(number="615")
        blank = self._recap()
        assert self._number(blank) == ("", "")
        report = self._run()
        row = next(r for r in report["rows"] if r["recap_id"] == blank.id)
        assert "store_number" not in row["changes"]
        assert any(
            "sources disagree" in n and "614" in n and "615" in n for n in row["notes"]
        )
        assert report["store_numbers"]["chains"][0]["sources_disagree"] == 1

    def test_a_request_and_a_receipt_that_disagree_leave_it_blank(self):
        recap = self._recap(request=self._request(number="614"))
        self._receipt(recap, "615")
        assert self._number(recap) == ("", "")

    def test_a_receipt_read_later_takes_back_what_it_contradicts(self):
        recap = self._recap(request=self._request(number="614"))
        assert self._number(recap)[0] == "614"
        self._receipt(recap, "615")
        assert self._number(recap) == ("", "")

    def test_one_address_with_two_chains(self):
        self._recap(chain="Kroger", number="412")
        heb = self._recap()
        assert self._number(heb) == ("", "")
        self._recap(number="614")
        assert self._number(heb) == ("614", "same_address")

    def test_a_copied_number_is_not_evidence(self):
        source = self._recap(number="614")
        copy = self._recap()
        assert self._number(copy)[0] == "614"
        # The one it came from is corrected: the copy does not argue back.
        recap_models.CustomRecap.objects.filter(pk=source.pk).update(store_number="615")
        assert self._number(self._recap())[0] == "615"

    def test_brand_a_never_sees_brand_bs_numbers(self):
        self._recap(tenant=self.other_tenant, number="614")
        self._request(tenant=self.other_tenant, number="614")
        mine = self._recap()
        assert self._number(mine) == ("", "")
        self._run(apply=True)
        mine.refresh_from_db()
        assert mine.store_number == ""

    def test_a_persons_entry_is_kept(self):
        for source in ("staff", "staff_accepted", "ba_typed", "ba_kept"):
            fill = store_numbers.stamped({}, "700", source)
            recap = self._recap(
                number="700", location_fill=fill, request=self._request(number="614")
            )
            assert self._number(recap) == ("700", source)
        cleared = self._recap(
            location_fill=store_numbers.stamped({}, "", "ba_cleared"),
            request=self._request(number="614"),
        )
        assert self._number(cleared) == ("", "ba_cleared")
        self._run(apply=True)
        cleared.refresh_from_db()
        assert cleared.store_number == ""

    def test_the_run_does_not_replace_a_number_saved_while_it_ran(self):
        recap = self._recap(request=self._request(number="614"))
        typed = store_numbers.stamped({}, "700", "ba_typed")
        real = store_numbers.load_readings

        def _typed_meanwhile(page):
            """The BA's own number lands after the run has read the page."""
            assert [r.store_number for r in page] == [""]
            recap_models.CustomRecap.objects.filter(pk=recap.pk).update(
                store_number="700", location_fill=typed
            )
            return real(page)

        with patch.object(store_numbers, "load_readings", side_effect=_typed_meanwhile):
            self._run(apply=True)
        recap.refresh_from_db()
        assert (recap.store_number, stamp_of(recap.location_fill)["source"]) == (
            "700",
            "ba_typed",
        )


# ─── The website step, inside a run ─────────────────────────────────


FOUND = Lookup(LOOKUP_FOUND, "91", URL)
SUGGESTED = Lookup(LOOKUP_SUGGESTED, "91", URL, "Named on heb.com, but not checked.")
NOTHING = Lookup(LOOKUP_NOTHING)


class TestWebsiteStep(StoreNumberCase):
    @pytest.fixture(autouse=True)
    def _key(self, settings):
        settings.OPENAI_API_KEY = "test-key"

    def _apply(self, result, **kwargs):
        with (
            patch.object(store_number_lookup, "look_up", return_value=result) as look,
            patch("utils.ai_text._post_json", side_effect=AssertionError("no network")),
        ):
            report = self._run(apply=True, use_ai=True, **kwargs)
        return report["store_numbers"]["web"], look

    def test_a_store_is_looked_up_once_for_many_recaps_and_never_again(self):
        recaps = [self._recap() for _ in range(3)]
        web, look = self._apply(FOUND)
        assert look.call_count == 1
        assert look.call_args.args[0] == "H-E-B"
        assert (web["lookups"], web["found"], web["recaps_filled"]) == (1, 1, 3)
        for recap in recaps:
            recap.refresh_from_db()
            assert recap.store_number == "91"
            assert stamp_of(recap.location_fill)["source"] == "chain_website"
            assert stamp_of(recap.location_fill)["url"] == URL
        # A later recap at the store takes the number without a lookup.
        later = self._recap()
        _web, look = self._apply(FOUND)
        look.assert_not_called()
        later.refresh_from_db()
        assert later.store_number == "91"

    def test_nothing_found_is_remembered(self):
        first = self._recap()
        web, _look = self._apply(NOTHING)
        assert (web["nothing_found"], web["stores_left"]) == (1, 0)
        first.refresh_from_db()
        assert first.store_number == ""
        assert first.location_fill["store_lookup"]["result"] == LOOKUP_NOTHING
        self._recap()
        _web, look = self._apply(FOUND)
        look.assert_not_called()

    def test_a_suggestion_is_kept_but_not_written(self):
        recap = self._recap()
        web, _look = self._apply(SUGGESTED)
        assert (web["suggested"], web["recaps_filled"]) == (1, 0)
        recap.refresh_from_db()
        assert recap.store_number == ""
        assert recap.location_fill["store_lookup"]["number"] == "91"

    def test_a_failed_call_is_tried_again_another_time(self):
        recap = self._recap()
        web, _look = self._apply(Lookup())
        assert (web["failed"], web["stores_left"]) == (1, 1)
        recap.refresh_from_db()
        assert "store_lookup" not in recap.location_fill

    def test_the_cap_and_the_off_switch(self):
        self._recap()
        self._recap(address=OTHER_ADDRESS)
        web, look = self._apply(NOTHING, max_web_lookups=1)
        assert look.call_count == 1
        assert (web["cap"], web["stores_waiting"], web["stores_left"]) == (1, 2, 1)
        web, look = self._apply(NOTHING, max_web_lookups=0)
        look.assert_not_called()

    def test_only_stores_that_can_be_looked_up_are(self):
        self._recap(address="somewhere in Austin")  # no street address
        self._recap(chain="Joe's Corner Shop")  # not a numbered chain
        self._recap(address=OTHER_ADDRESS, number="700")  # has a number
        web, look = self._apply(FOUND)
        look.assert_not_called()
        assert web["stores_waiting"] == 0

    def test_a_dry_run_never_looks_anything_up_or_writes(self):
        recap = self._recap()
        filled = self._recap(
            address=OTHER_ADDRESS,
            request=self._request(address=OTHER_ADDRESS, number="614"),
        )
        with patch.object(store_number_lookup, "look_up") as look:
            report = self._run(use_ai=False)
        look.assert_not_called()
        numbers = report["store_numbers"]
        assert numbers["chains"] == [
            {
                "chain": "H-E-B", "recaps": 2, "with_number": 0,
                "fills": {"request": 1, "text": 0, "receipt": 0, "same_address": 0},
                "sources_disagree": 0, "suggested": 0, "to_look_up": 1, "stores_to_look_up": 1,
            }
        ]  # fmt: skip
        assert numbers["web"]["stores_waiting"] == 1
        for row in (recap, filled):
            row.refresh_from_db()
            assert (row.store_number, row.location_fill) == ("", {})

    @override_settings(INTERNAL_CRON_SECRET="cron-test-secret")
    def test_the_endpoint_is_dry_by_default_and_checks_its_cap(self):
        self._recap()
        http = DjangoClient()

        def post(query):
            return http.post(
                f"/internal/cron/normalize-recap-locations?tenant=brand-a{query}",
                HTTP_X_CRON_SECRET="cron-test-secret",
            )

        with patch.object(store_number_lookup, "look_up", return_value=FOUND) as look:
            dry = post("&use_ai=false").json()
            assert dry["store_numbers"]["web"]["stores_waiting"] == 1
            look.assert_not_called()
            assert post("&max_web_lookups=-1").status_code == 400
            assert post("&max_web_lookups=lots").status_code == 400
            with patch(
                "utils.ai_text._post_json", side_effect=AssertionError("no network")
            ):
                wet = post("&apply=true&max_web_lookups=5").json()
        assert look.call_count == 1
        assert wet["store_numbers"]["web"]["recaps_filled"] == 1

    def test_the_command_prints_the_counts(self):
        self._recap()
        out = StringIO()
        call_command(
            "normalize_recap_locations", tenant="brand-a", no_ai=True, stdout=out
        )
        text = out.getvalue()
        assert "H-E-B: recaps=1 with_number=0 would fill: request=0" in text
        assert "to_look_up=1 (stores=1)" in text


# ─── Staff, and what a client can see ───────────────────────────────

VIEW_Q = """
query($id: ID!) {
  recapStoreNumber(recapId: $id) {
    chain number sourceLabel sourceUrl note otherBlankRecaps
    suggestion { number reason sourceUrl }
  }
}"""
DECIDE_M = """
mutation($input: DecideRecapStoreNumberInput!) {
  decideRecapStoreNumber(input: $input) {
    success message updatedRecaps storeNumber { number sourceLabel suggestion { number } }
  }
}"""


@pytest.mark.django_db(transaction=True)
class TestStaff(StoreNumberCase):
    def _people(self):
        staff = self.create_user(
            username="staff@sn.test",
            email="staff@sn.test",
            role=self.roles["spark_admin"],
        )
        client = self.create_user(
            username="client@sn.test", email="client@sn.test", role=self.roles["client"]
        )
        self.create_tenanted_user(user=client, tenant=self.tenant)
        return staff, client

    def _ask(self, query, variables, user):
        result = async_to_sync(self._execute_mutation)(
            query, variables, self.endpoint_path, user=user
        )
        assert result.errors is None, result.errors
        return result.data

    def _decide(self, recap, user, action, number=""):
        data = self._ask(
            DECIDE_M,
            {"input": {"recapId": str(recap.id), "action": action, "number": number}},
            user,
        )
        return data["decideRecapStoreNumber"]

    def _suggested(self, **kwargs):
        spot = store_numbers.Spot.of(kwargs.get("address", ADDRESS))
        return self._recap(
            location_fill={"store_lookup": SUGGESTED.as_memory("H-E-B", spot)}, **kwargs
        )

    def test_staff_see_and_accept_a_suggestion_for_the_whole_store(self):
        staff, _client = self._people()
        recap = self._suggested()
        same_store = self._recap()
        elsewhere = self._recap(address=OTHER_ADDRESS)
        other_brand = self._recap(tenant=self.other_tenant)
        typed = self._recap(
            number="700", location_fill=store_numbers.stamped({}, "700", "ba_typed")
        )
        cleared = self._recap(location_fill=store_numbers.stamped({}, "", "ba_cleared"))

        view = self._ask(VIEW_Q, {"id": str(recap.id)}, staff)["recapStoreNumber"]
        assert view["number"] == ""
        assert view["suggestion"] == {
            "number": "91", "reason": "Named on heb.com, but not checked.", "sourceUrl": URL,
        }  # fmt: skip
        assert view["otherBlankRecaps"] == 1

        done = self._decide(recap, staff, "accept")
        assert done["success"] is True
        assert done["updatedRecaps"] == 2
        assert done["storeNumber"] == {
            "number": "91", "sourceLabel": "Accepted by staff", "suggestion": None,
        }  # fmt: skip
        expected = [
            (recap, "91"), (same_store, "91"), (elsewhere, ""), (other_brand, ""),
            (typed, "700"), (cleared, ""),
        ]  # fmt: skip
        for row, number in expected:
            row.refresh_from_db()
            assert row.store_number == number

    def test_dismissed_is_not_suggested_or_looked_up_again(self):
        staff, _client = self._people()
        recap = self._suggested()
        same_store = self._recap()
        assert self._decide(recap, staff, "dismiss")["success"] is True
        for row in (recap, same_store):
            view = self._ask(VIEW_Q, {"id": str(row.id)}, staff)["recapStoreNumber"]
            assert view["suggestion"] is None
        with (
            override_settings(OPENAI_API_KEY="test-key"),
            patch.object(store_number_lookup, "look_up") as look,
            patch("utils.ai_text._post_json", side_effect=AssertionError("no network")),
        ):
            self._run(apply=True, use_ai=True)
        look.assert_not_called()

    def test_staff_type_correct_and_remove(self):
        staff, _client = self._people()
        recap, copy = self._recap(), self._recap()
        assert (
            self._decide(recap, staff, "set", "#0614")["storeNumber"]["number"] == "614"
        )
        copy.refresh_from_db()
        assert copy.store_number == "614"
        # A correction reaches the visits that only repeat the old number.
        assert self._decide(recap, staff, "set", "615")["updatedRecaps"] == 2
        copy.refresh_from_db()
        assert copy.store_number == "615"
        refused = self._decide(recap, staff, "set", "614 Main St")
        assert (refused["success"], refused["storeNumber"]) == (False, None)
        assert self._decide(recap, staff, "set", "")["message"].startswith(
            "Store number removed."
        )
        assert self._number(recap) == ("", "staff")

    def test_a_client_never_sees_a_suggestion(self):
        _staff, client = self._people()
        recap = self._suggested()
        assert (
            self._ask(VIEW_Q, {"id": str(recap.id)}, client)["recapStoreNumber"] is None
        )
        for action in ("accept", "dismiss", "set"):
            denied = self._decide(recap, client, action, "91")
            assert denied == {
                "success": False, "message": "Not allowed.", "updatedRecaps": 0, "storeNumber": None,
            }  # fmt: skip
        recap.refresh_from_db()
        assert recap.store_number == ""
        assert recap.location_fill["store_lookup"]["result"] == LOOKUP_SUGGESTED

    def test_no_client_type_carries_the_record_it_is_kept_in(self):
        sdl = schema_clients.as_str()
        names = ("locationFill", "location_fill", "storeLookup", "store_lookup")
        lines = [x.strip() for x in sdl.splitlines()]
        assert [x for x in lines if x.startswith(names)] == []

    def test_a_signed_out_visitor_gets_nothing(self):
        recap = self._suggested()
        result = async_to_sync(self._execute_mutation)(
            VIEW_Q, {"id": str(recap.id)}, self.endpoint_path
        )
        assert not (result.data or {}).get("recapStoreNumber")

    def test_a_recap_moved_to_another_store_loses_the_filled_number(self):
        recap = self._recap(number="", request=self._request(number="614"))
        self._number(recap)
        assert store_numbers.store_changed(recap) == {}
        recap.retailer = event_models.Retailer.objects.create(
            name="Kroger", tenant=self.tenant, created_by=self.sys
        )
        assert store_numbers.store_changed(recap)["store_number"] == ""
        recap.location_fill = store_numbers.stamped({}, "614", "staff")
        assert store_numbers.store_changed(recap) == {}


class TestResolve(StoreNumberCase):
    def test_the_event_step_fills_its_recaps(self):
        from events.recap_store_geocoder import resolve_after_recap

        recap = self._recap(request=self._request(number="614"))
        with patch(
            "events.recap_store_geocoder.resolve_event_store_location"
        ) as resolve:
            assert resolve_after_recap(recap.event.pk) is resolve.return_value
        recap.refresh_from_db()
        assert recap.store_number == "614"

    def test_reading_a_receipt_fills_its_recap(self):
        from recaps.receipt_reader import _use_store_numbers

        recap = self._recap()
        self._receipt(recap, "614")
        _use_store_numbers({recap.id, None})
        recap.refresh_from_db()
        assert recap.store_number == "614"

    def test_a_failure_never_reaches_the_step_it_runs_in(self):
        with patch.object(
            store_numbers, "fill_recap_store_number", side_effect=ValueError("x")
        ):
            store_numbers.fill_quietly(1)
