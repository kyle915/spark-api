"""The Account Map store note uses approved recaps only.

Brand users read this note, so a recap still in review must not change it, and
its figures must match the store page the rest of the card uses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz
from unittest import mock

import pytest

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import account_map_intel as intel
from events import models as event_models
from recaps import models as recap_models
from recaps.report_cache import bump_tenant_report_cache
from recaps.store_places import tenant_places
from recaps.store_profile import build_store_profile

ADDRESS = "525 N Lamar Blvd, Austin, TX 78703"


def _note(tenant_id, key) -> str:
    note = intel._build_first_party_store_brief(tenant_id, key)
    assert note is not None, "the note could not be read"
    return note


def test_roster_only_store_and_all_brands_view_need_no_recaps():
    assert "Roster account" in _note(5, "list:12")
    assert _note(None, "r:12") == ""


def test_day_label_is_plain_and_blank_when_not_a_date():
    assert intel._day_label("2026-12-03") == "Dec 3, 2026"
    assert intel._day_label("") == ""
    assert intel._day_label(None) == ""
    assert intel._day_label("soon") == ""


def test_a_failure_hides_the_note_instead_of_guessing():
    with mock.patch(
        "recaps.store_profile.build_store_profile", side_effect=RuntimeError("down")
    ):
        assert intel._build_first_party_store_brief(5, "r:12") is None


def test_a_blank_after_a_failure_is_not_kept():
    intel.clear_intel_cache()
    args = (5, "r:12", "Whole Foods Lamar", ADDRESS, 30.27, -97.75)
    with mock.patch.object(intel, "_google_maps_api_key", return_value=""), mock.patch.object(
        intel, "_build_first_party_store_brief", side_effect=[None, "2 approved recaps."]
    ) as build:
        assert intel.fetch_account_map_place_intel_sync(*args).ai_brief == ""
        assert intel.fetch_account_map_place_intel_sync(*args).ai_brief == "2 approved recaps."
        # The note that was read is kept.
        assert intel.fetch_account_map_place_intel_sync(*args).ai_brief == "2 approved recaps."
        assert build.call_count == 2


@pytest.mark.django_db(transaction=True)
class TestAccountMapStoreNote(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Map Note Brand")
        self.day = datetime.now(_tz.utc) - timedelta(days=6)
        self.request_type = self.create_request_type(
            name="Retail Sampling", tenant=self.tenant
        )
        self.status = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved"
        )
        self.request_row = event_models.Request.objects.create(
            tenant=self.tenant,
            request_type=self.request_type,
            status=self.status,
            name="Whole Foods Lamar",
            retailer_name="Whole Foods Lamar",
            address=ADDRESS,
            coordinates=[30.2705, -97.7532],
            date=self.day,
            created_by=self.system_user,
        )
        self.event = self.create_event(
            name="Whole Foods Lamar",
            tenant=self.tenant,
            address=ADDRESS,
            coordinates=[30.2705, -97.7532],
            request=self.request_row,
            date=self.day,
            start_time=self.day,
            end_time=self.day + timedelta(hours=3),
        )
        self.key = tenant_places(self.tenant.id).for_event_ids([self.event.id])[
            self.event.id
        ]

    def _recap(self, *, approved: bool, sampled: int, sold: int):
        recap = recap_models.Recap.objects.create(
            name="Demo recap",
            event=self.event,
            approved=approved,
            products_sold=sold,
            total_engagements=sampled,
            submited_at=self.day,
            created_by=self.system_user,
        )
        recap_models.ConsumerEngagements.objects.create(
            recap=recap, total_consumer=sampled, created_by=self.system_user
        )
        bump_tenant_report_cache(self.tenant.id)
        return recap

    def test_recap_in_review_never_reaches_the_note(self):
        self._recap(approved=False, sampled=987, sold=654)
        note = _note(self.tenant.id, self.key)
        assert note == "No approved results from this store yet."

        self._recap(approved=True, sampled=40, sold=10)
        note = _note(self.tenant.id, self.key)
        assert note.startswith("1 approved recap")
        assert "40 people sampled" in note
        assert "987" not in note and "654" not in note
        assert "filed" not in note

    def test_averages_match_the_store_page(self):
        self._recap(approved=True, sampled=40, sold=10)
        self._recap(approved=True, sampled=60, sold=20)
        self._recap(approved=False, sampled=900, sold=900)
        profile = build_store_profile(self.tenant.id, self.key, staff=False)
        assert profile is not None
        totals = profile.totals
        note = _note(self.tenant.id, self.key)
        assert totals.approved_recaps == 2
        assert note.startswith("2 approved recaps")
        assert f"{totals.average_consumers:g} people sampled" in note
        if totals.average_units_sold:
            assert f"{totals.average_units_sold:g} units sold" in note
        assert intel._day_label(self.day.date().isoformat()) in note

    def test_another_brands_store_key_gives_nothing(self):
        self._recap(approved=True, sampled=40, sold=10)
        other = self.create_tenant(name="Other Brand")
        note = _note(other.id, self.key)
        assert "40" not in note and "approved recap" not in note

    def test_the_note_asks_no_model(self):
        self._recap(approved=True, sampled=40, sold=10)
        with mock.patch("recaps.explain_text.write", side_effect=AssertionError("model")), mock.patch(
            "utils.ai_text._post_json", side_effect=AssertionError("model")
        ):
            assert _note(self.tenant.id, self.key).startswith("1 approved recap")

    def test_a_store_typed_as_an_ambassadors_name_gets_no_note(self):
        self._recap(approved=True, sampled=40, sold=10)
        user = self.create_user(
            username="note-ba", email="note-ba@test.com", role=self.roles["ambassador"]
        )
        user.first_name, user.last_name = "Dana", "Reyes"
        user.save()
        ambassador = self.create_ambassador(user)
        recap_models.Recap.objects.filter(event=self.event).update(ambassador=ambassador)
        event_models.Request.objects.filter(id=self.request_row.id).update(
            name="Dana Reyes", retailer_name="Dana Reyes"
        )
        event_models.Event.objects.filter(id=self.event.id).update(name="Dana Reyes")
        bump_tenant_report_cache(self.tenant.id)
        key = tenant_places(self.tenant.id).for_event_ids([self.event.id])[self.event.id]
        assert _note(self.tenant.id, key) == ""

    @pytest.mark.asyncio
    async def test_each_login_gets_the_note_for_its_own_visits(self):
        from asgiref.sync import sync_to_async

        from config.schema_client import schema_clients

        self.schema = schema_clients
        endpoint = "/api/v1/graphql/clients"
        intel.clear_intel_cache()

        def arrange():
            self._recap(approved=True, sampled=40, sold=10)
            other_brand = self.create_tenant(name="Other Map Brand")
            users = {}
            for name, role, tenant in (
                ("staff", "spark_admin", None),
                ("brand", "client", self.tenant),
                ("north", "client", self.tenant),
                ("south", "client", self.tenant),
                ("outsider", "client", other_brand),
                ("ambassador", "ambassador", self.tenant),
            ):
                users[name] = self.create_user(
                    username=f"map-{name}", email=f"map-{name}@test.com", role=self.roles[role]
                )
                if tenant is not None:
                    self.create_tenanted_user(users[name], tenant)
            for name in ("north", "south"):
                distributor = event_models.Distributor.objects.create(
                    name=name, tenant=self.tenant, created_by=self.system_user
                )
                event_models.UserDistributor.objects.create(
                    name=name,
                    user=users[name],
                    distributor=distributor,
                    created_by=self.system_user,
                )
                if name == "north":
                    event_models.Event.objects.filter(id=self.event.id).update(
                        distributor=distributor
                    )
            bump_tenant_report_cache(self.tenant.id)
            return users

        users = await sync_to_async(arrange)()
        query = """
        query Intel($storeKey: String!, $name: String!, $address: String!,
                    $lat: Float!, $lng: Float!, $tenantId: ID) {
          accountMapPlaceIntel(storeKey: $storeKey, name: $name, address: $address,
                               lat: $lat, lng: $lng, tenantId: $tenantId) {
            storeKey placeId businessStatus openNow hoursSummary weekdayHours rating
            userRatingCount googleMapsUri hasStreetView streetViewPanoId
            streetViewHeading aiBrief
          }
        }"""
        page = """
        query Store($tenantId: ID!, $storeKey: String!) {
          storeProfile(tenantId: $tenantId, storeKey: $storeKey) {
            name summary shareToken benchmark { brandAvgConsumers }
            totals { visits approvedRecaps consumers }
          }
        }"""
        where = {"tenantId": str(self.tenant.id), "storeKey": self.key}
        spot = {
            **where, "name": "Whole Foods Lamar", "address": ADDRESS,
            "lat": 30.2705, "lng": -97.7532,
        }

        async def run(text, variables, user):
            with mock.patch.object(intel, "_google_maps_api_key", return_value=""), mock.patch(
                "utils.ai_text._post_json", side_effect=RuntimeError("no model in tests")
            ):
                return await self._execute_query_authenticated(text, variables, user, endpoint)

        for name in ("staff", "brand", "north"):
            result = await run(query, spot, users[name])
            assert result.errors is None, result.errors
            assert "40 people sampled" in result.data["accountMapPlaceIntel"]["aiBrief"], name
            profile = (await run(page, where, users[name])).data["storeProfile"]
            assert profile["totals"] == {"visits": 1, "approvedRecaps": 1, "consumers": 40}
            # Brand averages and the whole-store share link stay with the brand.
            assert bool(profile["shareToken"]) is (name != "north")
            assert (profile["benchmark"] is None) is (name == "north")

        # The other distributor's login learns nothing about this visit, and
        # the note kept for the brand is not handed to it.
        result = await run(query, spot, users["south"])
        assert result.errors is None and result.data["accountMapPlaceIntel"]["aiBrief"] == ""
        result = await run(page, where, users["south"])
        assert result.errors is None and result.data["storeProfile"] is None

        for name in ("outsider", "ambassador"):
            result = await run(query, spot, users[name])
            assert result.errors and not (result.data or {}).get("accountMapPlaceIntel"), name
