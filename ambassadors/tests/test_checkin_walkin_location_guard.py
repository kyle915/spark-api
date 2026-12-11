"""Regression guards for walk-up check-in store coordinates, GPS snapping,
and immediate geofence mismatch detection (American Ice Dec 10 incident).

Covers:
1. ``recent_checkin_locations`` carries ``lat``/``lng`` when Event or Request
   coordinates exist and omits them when absent.
2. ``POST /api/public/checkin/<code>/where`` snaps house-numberless Photon
   reverse-geocodes (and Photon outages) within 150 m to a known tenant store's
   numbered address + ``storeName``.
3. ``POST /api/public/checkin/<code>/identify`` with ``gpsTrusted=True`` stamps
   the BA's live GPS coordinates onto newly created walk-in events.
4. Picking yesterday's Phoenix Circle K address on a new walk-in stamps Phoenix
   coordinates immediately so clocking in from Chandler (~20 mi away) raises
   HTTP 409 ``geofence_mismatch`` on the very first clock-in attempt instead of
   waiting for the background geocoding cron.
"""

from __future__ import annotations

import datetime
import json
import uuid

import pytest
from django.core.cache import cache
from django.test import Client as DjangoClient
from django.urls import reverse
from django.utils import timezone as dj_tz

from ambassadors import checkin_web
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.map_points import address_hash
from events.models import Event, EventMapPoint, Request, RequestMapPoint, State

PHOENIX_ADDR = "13802 N. 40th Street, Phoenix, AZ 85032"
PHOENIX_PHOTON_ADDR = "North 40th Street, Phoenix, Arizona 85032"
PHOENIX_COORDS = [33.6122, -111.9955]

CHANDLER_ADDR = "3033 N. Dobson Rd., Chandler, AZ 85224"
CHANDLER_COORDS = [33.3528, -111.8765]


@pytest.mark.django_db(transaction=True)
class TestCheckinWalkinLocationGuard(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.system_user = self.get_system_user()
        self.roles = self.setup_default_roles()
        uid = str(uuid.uuid4())[:8]
        self.tenant = self.create_tenant(name=f"American Ice {uid}")
        self.tenant.checkin_code = f"AI-{uid[:6].upper()}"
        self.retail = self.create_event_type("Retail Sampling", self.tenant)
        self.tenant.checkin_event_type = self.retail
        self.tenant.save(update_fields=["checkin_code", "checkin_event_type"])
        self.tenant.checkin_event_types.set([self.retail])
        self.req_type = self.create_request_type("Demo", self.tenant)
        if not State.objects.filter(code="AZ").exists():
            State.objects.create(
                code="AZ", name="Arizona", created_by=self.system_user
            )
        self.http = DjangoClient()
        self.today = dj_tz.localdate()

    def _post(self, view_name: str, body: dict):
        return self.http.post(
            reverse(view_name, kwargs={"code": self.tenant.checkin_code}),
            data=json.dumps(body),
            content_type="application/json",
        )

    def test_recent_checkin_locations_includes_coords_only_when_available(self):
        Event.objects.create(
            tenant=self.tenant,
            name="American Ice - Circle K Chandler (3033 N. Dobson Rd.)",
            address=CHANDLER_ADDR,
            coordinates=CHANDLER_COORDS,
            created_by=self.system_user,
        )
        Event.objects.create(
            tenant=self.tenant,
            name="Ungeocoded Walk-In",
            address="100 Ungeocoded Way, Mesa, AZ 85201",
            created_by=self.system_user,
        )
        Request.objects.create(
            tenant=self.tenant,
            request_type=self.req_type,
            date=dj_tz.now(),
            name="American Ice - Circle K Phoenix (13802 N. 40th Street)",
            retailer_name="Circle K",
            address=PHOENIX_ADDR,
            coordinates=PHOENIX_COORDS,
            created_by=self.system_user,
        )
        Event.objects.create(
            tenant=self.tenant,
            name="Phoenix Event Without Coords",
            address=PHOENIX_ADDR,
            created_by=self.system_user,
        )

        out = checkin_web.recent_checkin_locations(self.tenant)
        by_addr = {row["address"]: row for row in out}

        assert by_addr[CHANDLER_ADDR]["lat"] == pytest.approx(CHANDLER_COORDS[0])
        assert by_addr[CHANDLER_ADDR]["lng"] == pytest.approx(CHANDLER_COORDS[1])
        # Event lacked coords -> inherits same-address Request coords.
        assert by_addr[PHOENIX_ADDR]["lat"] == pytest.approx(PHOENIX_COORDS[0])
        assert by_addr[PHOENIX_ADDR]["lng"] == pytest.approx(PHOENIX_COORDS[1])
        # Un-geocoded row keeps exact legacy keys (no lat/lng keys).
        assert set(by_addr["100 Ungeocoded Way, Mesa, AZ 85201"].keys()) == {
            "name",
            "address",
        }

    def test_where_snaps_house_numberless_photon_and_outage_to_known_nearby_store(
        self, monkeypatch
    ):
        Request.objects.create(
            tenant=self.tenant,
            request_type=self.req_type,
            date=dj_tz.now(),
            name="American Ice - Circle K Chandler (3033 N. Dobson Rd.)",
            retailer_name="Circle K",
            address=CHANDLER_ADDR,
            coordinates=CHANDLER_COORDS,
            created_by=self.system_user,
        )

        # Case 1: Photon drops the house number ("North Dobson Road, Chandler...").
        monkeypatch.setattr(
            "utils.geocoding.photon_reverse",
            lambda lat, lng, **_kw: {
                "address": "North Dobson Road, Chandler, Arizona 85224",
                "city": "Chandler",
                "state": "Arizona",
                "postcode": "85224",
            },
        )
        res = self._post(
            "events.public_checkin_where",
            {"latitude": CHANDLER_COORDS[0] + 0.0002, "longitude": CHANDLER_COORDS[1]},
        )
        assert res.status_code == 200, res.content
        body = res.json()
        assert body["address"] == CHANDLER_ADDR
        assert body["storeName"] == "Circle K"

        # Case 2: Photon fails/returns None -> nearby tenant Request still resolves.
        monkeypatch.setattr("utils.geocoding.photon_reverse", lambda *a, **k: None)
        res_fallback = self._post(
            "events.public_checkin_where",
            {"latitude": CHANDLER_COORDS[0], "longitude": CHANDLER_COORDS[1]},
        )
        assert res_fallback.status_code == 200, res_fallback.content
        fb = res_fallback.json()
        assert fb["address"] == CHANDLER_ADDR
        assert fb["storeName"] == "Circle K"

    def test_identify_with_gps_trusted_stamps_live_gps_on_new_walkin_event(self):
        res = self._post(
            "events.public_checkin_identify",
            {
                "firstName": "Jamie",
                "lastName": "Ambassador",
                "phone": "4805550191",
                "eventDate": self.today.isoformat(),
                "storeName": "Circle K",
                "address": CHANDLER_ADDR,
                "latitude": CHANDLER_COORDS[0],
                "longitude": CHANDLER_COORDS[1],
                "gpsTrusted": True,
                "shiftIsToday": True,
                "planEventId": "none",
            },
        )
        assert res.status_code == 200, res.content
        ev = Event.objects.get(uuid=res.json()["event"]["uuid"])
        assert ev.coordinates == pytest.approx(CHANDLER_COORDS)

    def test_phoenix_walkin_address_stamps_known_coords_and_blocks_chandler_clock_in(
        self,
    ):
        # Earlier Phoenix Circle K already has Phoenix coordinates in Postgres.
        yesterday = dj_tz.now() - datetime.timedelta(days=2)
        Event.objects.create(
            tenant=self.tenant,
            name="American Ice - Circle K Phoenix (13802 N. 40th Street)",
            address=PHOENIX_ADDR,
            coordinates=PHOENIX_COORDS,
            date=yesterday,
            event_type=self.retail,
            created_by=self.system_user,
        )

        # Today Jamie accidentally picks the house-numberless Phoenix address
        # ("North 40th Street, Phoenix, Arizona 85032") without GPS-trusted pin.
        ident = self._post(
            "events.public_checkin_identify",
            {
                "firstName": "Jamie",
                "lastName": "Ambassador",
                "phone": "4805550192",
                "eventDate": self.today.isoformat(),
                "storeName": "Circle k",
                "address": PHOENIX_PHOTON_ADDR,
                "shiftIsToday": True,
                "planEventId": "none",
            },
        )
        assert ident.status_code == 200, ident.content
        payload = ident.json()
        ev = Event.objects.get(uuid=payload["event"]["uuid"])
        assert ev.coordinates == pytest.approx(PHOENIX_COORDS)

        # Clocking in from Chandler (~19 mi away) IMMEDIATELY returns 409 geofence_mismatch
        # before any background geocoding cron runs.
        clock_res = self._post(
            "events.public_checkin_clock",
            {
                "session": payload["sessionToken"],
                "kind": "in",
                "latitude": CHANDLER_COORDS[0],
                "longitude": CHANDLER_COORDS[1],
            },
        )
        assert clock_res.status_code == 409, clock_res.content
        err_body = clock_res.json()
        assert err_body["code"] == "geofence_mismatch"
        assert err_body["geofenceMismatchMiles"] > 15.0

    def test_map_points_power_recent_locations_where_snap_and_clock_geofence_without_event_coordinates(
        self, monkeypatch
    ):
        """Production geocoders populate EventMapPoint / RequestMapPoint and
        leave Event.coordinates / Request.coordinates empty."""
        earlier = dj_tz.now() - datetime.timedelta(days=2)
        phx_ev = Event.objects.create(
            tenant=self.tenant,
            name="American Ice - Circle K Phoenix (13802 N. 40th Street)",
            address=PHOENIX_ADDR,
            coordinates=None,
            date=earlier,
            event_type=self.retail,
            created_by=self.system_user,
        )
        EventMapPoint.objects.create(
            event=phx_ev,
            lat=PHOENIX_COORDS[0],
            lng=PHOENIX_COORDS[1],
            address_hash=address_hash(PHOENIX_ADDR),
            status=EventMapPoint.STATUS_OK,
        )

        ch_req = Request.objects.create(
            tenant=self.tenant,
            request_type=self.req_type,
            date=dj_tz.now(),
            name="American Ice - Circle K Chandler (3033 N. Dobson Rd.)",
            retailer_name="Circle K",
            address=CHANDLER_ADDR,
            coordinates=[],
            created_by=self.system_user,
        )
        RequestMapPoint.objects.create(
            request=ch_req,
            lat=CHANDLER_COORDS[0],
            lng=CHANDLER_COORDS[1],
            address_hash=address_hash(CHANDLER_ADDR),
            status=RequestMapPoint.STATUS_OK,
        )
        Event.objects.create(
            tenant=self.tenant,
            name="American Ice - Circle K Chandler (3033 N. Dobson Rd.)",
            address=CHANDLER_ADDR,
            coordinates=None,
            date=earlier,
            event_type=self.retail,
            created_by=self.system_user,
        )

        # 1. recent_checkin_locations reads EventMapPoint and RequestMapPoint.
        out = checkin_web.recent_checkin_locations(self.tenant)
        by_addr = {row["address"]: row for row in out}
        assert by_addr[PHOENIX_ADDR]["lat"] == pytest.approx(PHOENIX_COORDS[0])
        assert by_addr[PHOENIX_ADDR]["lng"] == pytest.approx(PHOENIX_COORDS[1])
        assert by_addr[CHANDLER_ADDR]["lat"] == pytest.approx(CHANDLER_COORDS[0])
        assert by_addr[CHANDLER_ADDR]["lng"] == pytest.approx(CHANDLER_COORDS[1])

        # 2. /where snaps within 150 m using RequestMapPoint.
        monkeypatch.setattr("utils.geocoding.photon_reverse", lambda *a, **k: None)
        where_res = self._post(
            "events.public_checkin_where",
            {"latitude": CHANDLER_COORDS[0], "longitude": CHANDLER_COORDS[1]},
        )
        assert where_res.status_code == 200, where_res.content
        assert where_res.json()["address"] == CHANDLER_ADDR
        assert where_res.json()["storeName"] == "Circle K"

        # 3. Picking unnumbered Phoenix address resolves Phoenix EventMapPoint
        # and immediately blocks Chandler clock-in with 409 geofence_mismatch.
        ident = self._post(
            "events.public_checkin_identify",
            {
                "firstName": "Jamie",
                "lastName": "Ambassador",
                "phone": "4805550199",
                "eventDate": self.today.isoformat(),
                "storeName": "Circle k",
                "address": PHOENIX_PHOTON_ADDR,
                "shiftIsToday": True,
                "planEventId": "none",
            },
        )
        assert ident.status_code == 200, ident.content
        payload = ident.json()
        clock_res = self._post(
            "events.public_checkin_clock",
            {
                "session": payload["sessionToken"],
                "kind": "in",
                "latitude": CHANDLER_COORDS[0],
                "longitude": CHANDLER_COORDS[1],
            },
        )
        assert clock_res.status_code == 409, clock_res.content
        assert clock_res.json()["code"] == "geofence_mismatch"
        assert clock_res.json()["geofenceMismatchMiles"] > 15.0
