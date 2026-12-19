"""Tests for Account Map state/ZIP coordinate validation, self-healing geocode
repair, Google Places / Street View / Routes integration, and OpenAI Ask-the-Map
+ distributor CSV cleanup.
"""

from __future__ import annotations

from io import StringIO
from unittest import mock

import pytest
from django.core.management import call_command
from django.utils import timezone

from events import account_map_intel as intel
from events import models as em
from events.account_list import AccountListEntryInput
from events.admin_payloads import list_account_map_pins, scoped_requests
from events.tests.base import EventsGraphQLTestCase
from events.us_state_bounds import point_matches_address_state, trusted_account_map_point

MENOMONIE_ADDR = "207 Pine Ave E, Menomonie, WI 54751, USA"
MINOT_ND = [48.2325, -101.2963]
MENOMONIE_WI = (44.8768, -91.9195)


def test_point_matches_address_state_catches_menomonie_wi_in_minot_nd():
    assert not point_matches_address_state(MINOT_ND[0], MINOT_ND[1], MENOMONIE_ADDR)
    assert point_matches_address_state(MENOMONIE_WI[0], MENOMONIE_WI[1], MENOMONIE_ADDR)
    # Unparsed bare street addresses stay fail-open so legacy test fixtures work.
    assert point_matches_address_state(40.0, -90.0, "2 Done St")


def test_geocoding_lookup_rejects_wrong_state_and_retries_postal_code():
    from events import geocoding

    wrong_nd_resp = mock.MagicMock(status_code=200)
    wrong_nd_resp.json.return_value = {
        "status": "OK",
        "results": [
            {
                "formatted_address": "1930 S Broadway, Minot, ND 58701, USA",
                "geometry": {
                    "location": {"lat": MINOT_ND[0], "lng": MINOT_ND[1]},
                    "location_type": "ROOFTOP",
                },
            }
        ],
    }
    right_wi_resp = mock.MagicMock(status_code=200)
    right_wi_resp.json.return_value = {
        "status": "OK",
        "results": [
            {
                "formatted_address": MENOMONIE_ADDR,
                "geometry": {
                    "location": {"lat": MENOMONIE_WI[0], "lng": MENOMONIE_WI[1]},
                    "location_type": "ROOFTOP",
                },
            }
        ],
    }
    with mock.patch("events.geocoding._api_key", return_value="test-key"), mock.patch(
        "events.geocoding.requests.get", side_effect=[wrong_nd_resp, right_wi_resp]
    ) as mock_get:
        pt = geocoding.geocode_address(MENOMONIE_ADDR)

    assert pt == MENOMONIE_WI
    assert mock_get.call_count == 2
    assert "postal_code:54751" in mock_get.call_args_list[1].kwargs["params"]["components"]


def test_decode_encoded_polyline_roundtrip():
    # Standard Google polyline example: (38.5, -120.2), (40.7, -120.95), (43.252, -126.453)
    pts = intel.decode_encoded_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
    assert len(pts) == 3
    assert abs(pts[0][0] - 38.5) < 1e-4
    assert abs(pts[0][1] - (-120.2)) < 1e-4
    assert abs(pts[2][0] - 43.252) < 1e-4


def test_deterministic_nl_parse_extracts_states_coverage_overdue_and_signals():
    parsed = intel._deterministic_nl_parse(
        "unvisited liquor stores in Wisconsin and Minnesota"
    )
    assert parsed.coverage == "never_visited"
    assert set(parsed.states) == {"WI", "MN"}
    assert "liquor" in parsed.search_text.lower()

    overdue = intel._deterministic_nl_parse(
        "Florida stores we haven't visited in 45 days with OOS or reorder leads"
    )
    assert overdue.states == ["FL"]
    assert overdue.overdue_days == 45
    assert overdue.signals_only is True


def test_clean_account_list_upload_expands_abbrevs_splits_address_and_dedupes():
    rows = [
        AccountListEntryInput(
            name="MKTPLC FOODS #04 - MENOMONIE",
            address="207 PINE AVE E, MENOMONIE, WI 54751",
            city="",
            state="",
            zip="",
            chain="",
        ),
        # Exact duplicate after normalization -> deduped
        AccountListEntryInput(
            name="Marketplace Foods #04",
            address="207 Pine Ave E",
            city="Menomonie",
            state="WI",
            zip="54751",
            chain="Marketplace Foods",
        ),
    ]
    with mock.patch("events.account_map_intel._auth_headers", side_effect=intel.AiUnavailable("off")):
        res = intel.clean_account_list_upload_sync(rows)
    assert len(res.rows) == 1
    assert res.deduped_in_file == 1
    row = res.rows[0]
    assert row.name == "Marketplace Foods"
    assert row.chain == "Marketplace Foods"
    assert row.city == "Menomonie"
    assert row.state == "WI"
    assert row.zip == "54751"
    assert "Store #04" in row.notes


@pytest.mark.django_db(transaction=True)
class TestAccountMapPinRepairAndIntel(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Torch Map Tenant")
        self.rt = em.RequestType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.approved = em.RequestStatus.objects.create(
            name="Approved", tenant=self.tenant, created_by=self.sys
        )

    def _make_poisoned_menomonie_request(self):
        return em.Request.objects.create(
            name="Marketplace Foods",
            address=MENOMONIE_ADDR,
            request_type=self.rt,
            tenant=self.tenant,
            created_by=self.sys,
            status=self.approved,
            date=timezone.now(),
            coordinates=list(MINOT_ND),
        )

    def test_poisoned_minot_nd_coordinates_rejected_and_repaired_to_menomonie_wi(self):
        req = self._make_poisoned_menomonie_request()
        assert trusted_account_map_point(req) is None

        # Before repair: poisoned ND coordinates are NOT drawn on the Account Map!
        pins_before = list_account_map_pins(
            scoped_requests(self.tenant.id), tenant_id=self.tenant.id
        )
        assert pins_before == []

        # Self-healing repair places `RequestMapPoint` in Menomonie, WI without
        # mutating `Request.coordinates`.
        with mock.patch(
            "events.account_map_intel.geocoding.lookup_address",
            return_value=("ok", MENOMONIE_WI, "found"),
        ):
            res = intel.repair_account_map_pins_sync(self.tenant.id, limit=10)

        assert res.repaired == 1
        assert res.remaining == 0

        pins_after = list_account_map_pins(
            scoped_requests(self.tenant.id), tenant_id=self.tenant.id
        )
        assert len(pins_after) == 1
        assert abs(pins_after[0].lat - MENOMONIE_WI[0]) < 1e-4
        assert abs(pins_after[0].lng - MENOMONIE_WI[1]) < 1e-4
        assert pins_after[0].location_source == "geocoded"

    def test_geocode_account_map_command_also_repairs_mismatched_state_coords(self):
        req = self._make_poisoned_menomonie_request()
        out = StringIO()
        with mock.patch(
            "events.management.commands.geocode_account_map.geocoding.geocoding_status",
            return_value="Google geocoding: working.",
        ), mock.patch(
            "events.management.commands.geocode_account_map.geocoding.lookup_address",
            return_value=("ok", MENOMONIE_WI, "found"),
        ):
            call_command("geocode_account_map", apply=True, sleep=0, stdout=out)

        rmp = em.RequestMapPoint.objects.get(request=req)
        assert rmp.status == "ok"
        assert (rmp.lat, rmp.lng) == MENOMONIE_WI

    def test_compute_wave_route_with_google_routes_api(self):
        intel.clear_intel_cache()
        stops = [
            intel.AccountMapRouteStopInput(key="s1", name="Stop A", lat=28.5383, lng=-81.3792),
            intel.AccountMapRouteStopInput(key="s2", name="Stop B", lat=28.2919, lng=-81.4076),
            intel.AccountMapRouteStopInput(key="s3", name="Stop C", lat=28.4200, lng=-81.3900),
        ]
        fake_resp = mock.MagicMock(status_code=200)
        fake_resp.json.return_value = {
            "routes": [
                {
                    "distanceMeters": 32186,
                    "duration": "1800s",
                    "optimizedIntermediateWaypointIndex": [0],
                    "polyline": {"encodedPolyline": "_p~iF~ps|U_ulLnnqC"},
                    "legs": [
                        {"distanceMeters": 16093, "duration": "900s"},
                        {"distanceMeters": 16093, "duration": "900s"},
                    ],
                }
            ]
        }
        with mock.patch("events.account_map_intel._google_maps_api_key", return_value="test-gmaps-key"), mock.patch(
            "events.account_map_intel.requests.post", return_value=fake_resp
        ):
            route = intel.compute_wave_route_sync(stops, optimize_order=True)

        assert route.ok is True
        assert route.source == "google_routes"
        assert route.total_miles == 20.0
        assert route.total_minutes == 30
        assert set(route.ordered_keys) == {"s1", "s2", "s3"}
        assert len(route.path) == 2

    def test_discover_nearby_prospects_excludes_existing_tenant_stores(self):
        intel.clear_intel_cache()
        em.Request.objects.create(
            name="Bronson Liquors",
            address="2264 E Irlo Bronson Memorial Hwy, Kissimmee, FL 34744",
            request_type=self.rt,
            tenant=self.tenant,
            created_by=self.sys,
            status=self.approved,
            date=timezone.now(),
            coordinates=[28.2810, -81.3450],
        )
        fake_resp = mock.MagicMock(status_code=200)
        fake_resp.json.return_value = {
            "places": [
                # Existing store within 95m -> must be filtered out!
                {
                    "id": "existing-1",
                    "displayName": {"text": "Bronson Liquors"},
                    "formattedAddress": "2264 E Irlo Bronson Memorial Hwy, Kissimmee, FL 34744",
                    "location": {"latitude": 28.2811, "longitude": -81.3451},
                    "businessStatus": "OPERATIONAL",
                },
                # Brand new prospect 3km away -> kept!
                {
                    "id": "prospect-2",
                    "displayName": {"text": "Sunset Fine Spirits"},
                    "formattedAddress": "1900 Simpson Rd, Kissimmee, FL 34744",
                    "location": {"latitude": 28.3120, "longitude": -81.3480},
                    "rating": 4.7,
                    "userRatingCount": 148,
                    "primaryTypeDisplayName": {"text": "Liquor Store"},
                    "businessStatus": "OPERATIONAL",
                    "googleMapsUri": "https://maps.google.com/?cid=123",
                },
            ]
        }
        with mock.patch("events.account_map_intel._google_maps_api_key", return_value="test-gmaps-key"), mock.patch(
            "events.account_map_intel.requests.post", return_value=fake_resp
        ):
            prospects = intel.discover_nearby_prospects_sync(
                self.tenant.id, 28.2810, -81.3450, radius_miles=8.0, category="liquor"
            )

        assert len(prospects) == 1
        assert prospects[0].name == "Sunset Fine Spirits"
        assert prospects[0].state_code == "FL"
        assert prospects[0].rating == 4.7
