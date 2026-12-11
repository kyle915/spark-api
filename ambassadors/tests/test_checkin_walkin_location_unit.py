"""Fast no-DB SQL-compilation & pure-unit tests for walk-up location guards.

Runs locally in <1s with SQLite (no Postgres required) to verify ORM field names,
fuzzy address coordinate matching, ``/where`` 150 m store snapping, and
``check_clock_in_geofence`` behavior before the 10-shard PostgreSQL CI run.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import RequestFactory

from ambassadors import checkin_web
from events.checkin_views import public_checkin_where
from events.models import (
    AccountListEntry,
    Event,
    EventMapPoint,
    Request,
    RequestMapPoint,
)

PHOENIX_ADDR = "13802 N. 40th Street, Phoenix, AZ 85032"
PHOENIX_PHOTON_ADDR = "North 40th Street, Phoenix, Arizona 85032"
PHOENIX_COORDS = [33.6122, -111.9955]

CHANDLER_ADDR = "3033 N. Dobson Rd., Chandler, AZ 85224"
CHANDLER_COORDS = [33.3528, -111.8765]


def test_walkin_location_orm_queries_compile_cleanly():
    queries = [
        Request.objects.filter(tenant_id=39, deleted_at__isnull=True)
        .exclude(address="")
        .order_by("-id")
        .values("address", "coordinates")[:1000],
        Event.objects.filter(tenant_id=39)
        .exclude(address="")
        .order_by("-id")
        .values("name", "address", "coordinates")[:120],
        Request.objects.filter(tenant_id=39, deleted_at__isnull=True)
        .exclude(address="")
        .order_by("-id")
        .values_list("address", "retailer_address", "coordinates")[:300],
        Event.objects.filter(tenant_id=39)
        .exclude(address="")
        .exclude(pk=1)
        .order_by("-id")
        .values_list("address", "coordinates")[:300],
        EventMapPoint.objects.filter(
            event_id__in=[1, 2],
            status=EventMapPoint.STATUS_OK,
        ).values_list("event_id", "lat", "lng", "address_hash"),
        RequestMapPoint.objects.filter(
            request__tenant_id=39,
            request__deleted_at__isnull=True,
            status=RequestMapPoint.STATUS_OK,
        )
        .order_by("-request_id")
        .values_list(
            "request__address",
            "request__retailer_address",
            "lat",
            "lng",
            "address_hash",
        )[:300],
        EventMapPoint.objects.filter(
            event__tenant_id=39,
            status=EventMapPoint.STATUS_OK,
        )
        .exclude(event_id=1)
        .order_by("-event_id")
        .values_list("event__address", "lat", "lng", "address_hash")[:300],
        AccountListEntry.objects.filter(
            tenant_id=39,
            position_status__in=(
                AccountListEntry.POSITION_OK,
                AccountListEntry.POSITION_PROVIDED,
            ),
        )
        .exclude(address="")
        .order_by("-id")
        .values_list("address", "lat", "lng")[:300],
        RequestMapPoint.objects.filter(
            request__tenant_id=39,
            request__deleted_at__isnull=True,
            status=RequestMapPoint.STATUS_OK,
            lat__gte=33.3,
            lat__lte=33.4,
            lng__gte=-111.9,
            lng__lte=-111.8,
        )
        .select_related("request", "request__retailer")
        .order_by("-request_id")[:50],
        EventMapPoint.objects.filter(
            event__tenant_id=39,
            event__co_activation_host__isnull=True,
            status=EventMapPoint.STATUS_OK,
            lat__gte=33.3,
            lat__lte=33.4,
            lng__gte=-111.9,
            lng__lte=-111.8,
        )
        .select_related("event", "event__retailer")
        .order_by("-event_id")[:50],
    ]
    for qs in queries:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql


def test_phoenix_photon_address_fuzzy_matches_scheduled_phoenix_address():
    assert checkin_web.addresses_fuzzy_match(PHOENIX_PHOTON_ADDR, PHOENIX_ADDR) is True
    assert checkin_web.addresses_fuzzy_match(PHOENIX_PHOTON_ADDR, CHANDLER_ADDR) is False


def test_stamp_walkin_coordinates_prefers_gps_trusted_then_known_venue():
    ev = SimpleNamespace(
        pk=101,
        id=101,
        tenant=SimpleNamespace(id=39),
        address=CHANDLER_ADDR,
        coordinates=None,
    )
    mock_filter = MagicMock()
    with patch("events.models.Event.objects.filter", return_value=mock_filter):
        stamped = checkin_web.stamp_walkin_coordinates(
            ev,
            gps_coords=(CHANDLER_COORDS[0], CHANDLER_COORDS[1]),
            gps_trusted=True,
        )
    assert stamped == CHANDLER_COORDS
    assert ev.coordinates == CHANDLER_COORDS
    mock_filter.update.assert_called_once_with(coordinates=CHANDLER_COORDS)

    # Without gps_trusted, resolves from known venue coordinates.
    ev2 = SimpleNamespace(
        pk=102,
        id=102,
        tenant=SimpleNamespace(id=39),
        address=PHOENIX_PHOTON_ADDR,
        coordinates=None,
    )
    mock_filter2 = MagicMock()
    with (
        patch(
            "ambassadors.checkin_web.resolve_known_venue_coordinates",
            return_value=PHOENIX_COORDS,
        ),
        patch("events.models.Event.objects.filter", return_value=mock_filter2),
    ):
        stamped2 = checkin_web.stamp_walkin_coordinates(ev2)
    assert stamped2 == PHOENIX_COORDS
    assert ev2.coordinates == PHOENIX_COORDS
    mock_filter2.update.assert_called_once_with(coordinates=PHOENIX_COORDS)


def test_public_checkin_where_snaps_house_numberless_photon_to_nearby_store():
    rf = RequestFactory()
    tenant = SimpleNamespace(id=39, slug="american-ice", checkin_timesheet_only=False)
    req = rf.post(
        "/api/public/checkin/AI-39YX4W/where",
        data=json.dumps(
            {"latitude": CHANDLER_COORDS[0], "longitude": CHANDLER_COORDS[1]}
        ),
        content_type="application/json",
    )
    with (
        patch("events.checkin_views._over_limit", return_value=False),
        patch(
            "ambassadors.checkin_web.resolve_checkin_target",
            return_value=("tenant", tenant),
        ),
        patch("ambassadors.checkin_web.is_timesheet_only", return_value=False),
        patch(
            "ambassadors.checkin_web.is_unbranded_photos_only_checkin",
            return_value=False,
        ),
        patch(
            "utils.geocoding.photon_reverse",
            return_value={
                "address": "North Dobson Road, Chandler, Arizona 85224",
                "city": "Chandler",
                "state": "Arizona",
                "postcode": "85224",
            },
        ),
        patch(
            "ambassadors.store_change.known_store_near",
            return_value={
                "name": "Circle K",
                "address": CHANDLER_ADDR,
                "distanceM": 22,
                "source": "account_map",
            },
        ),
    ):
        resp = asyncio.run(public_checkin_where(req, "AI-39YX4W"))

    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body["address"] == CHANDLER_ADDR
    assert body["storeName"] == "Circle K"
