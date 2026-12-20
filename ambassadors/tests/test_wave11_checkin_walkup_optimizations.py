"""Fast no-DB unit & SQL-compilation tests for Wave 11 check-in / walk-up optimizations.

Runs locally in <1s against SQLite (`--noconftest`) with zero Postgres required:
verifies ORM query compilation, Photon reverse housenumber selection,
``recent_checkin_locations`` soft-key merging and key invariants,
``known_store_name`` / ``known_store_number`` SQL prefiltering,
``store_change_refusal`` pre-clock support, ``shift_history_for`` batch recap
lookup + no-clock filed shifts, ``notify_checkin_recap_submitted`` clock notes,
``public_checkin_realtime_token`` template section flattening,
``@_offthread_view`` wrapping, ``public_checkin_report_hours``, and
``WalkupShiftType.ambassador_uuid`` + batch ``_build_walkup_row``.
"""

from __future__ import annotations

import asyncio
import datetime
import inspect
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory, override_settings
from django.urls import reverse

from ambassadors import checkin_history, checkin_web, store_change, walkup
from ambassadors.models import Attendance, CheckinProgramChange, CheckinStoreChange
from events import checkin_views
from events.map_points import address_hash
from events.models import (
    AccountListEntry,
    Event,
    EventMapPoint,
    Request,
    RequestMapPoint,
    Retailer,
)
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import CheckinFieldIssue, CustomRecap, Recap
from utils import geocoding


# ---------------------------------------------------------------------------
# 1. SQL compilation checks (catch FieldError / bad lookups locally)
# ---------------------------------------------------------------------------
def test_wave11_orm_queries_compile_cleanly():
    queries = [
        EventMapPoint.objects.filter(
            event_id__in=[1, 2],
            status=EventMapPoint.STATUS_OK,
        ).values_list(
            "event_id",
            "lat",
            "lng",
            "address_hash",
            "resolved_address",
            "resolved_name",
        ),
        Request.objects.filter(tenant_id=1, deleted_at__isnull=True)
        .exclude(address="")
        .order_by("-id")
        .values("id", "name", "retailer_name", "retailer__name", "address", "coordinates")[
            :1000
        ],
        AccountListEntry.objects.filter(tenant_id=1)
        .exclude(address="")
        .order_by("name", "id")
        .values(
            "name",
            "address",
            "city",
            "state",
            "zip",
            "lat",
            "lng",
            "position_status",
        )[:1000],
        Request.objects.filter(
            tenant_id=1, deleted_at__isnull=True, address__istartswith="1234 "
        )
        .exclude(address="")
        .order_by("-id")
        .values_list("retailer_name", "name", "address")[:300],
        Event.objects.filter(tenant_id=1, address__istartswith="1234 ")
        .exclude(address="")
        .order_by("-id")
        .values_list("name", "address")[:300],
        Request.objects.filter(
            tenant_id=1, deleted_at__isnull=True, address__istartswith="1234 "
        )
        .exclude(address="")
        .exclude(store_number__isnull=True)
        .exclude(store_number="")
        .order_by("-id")
        .values_list("address", "store_number")[:300],
        CustomRecap.objects.filter(ambassador_id=1, event_id__in=[1, 2])
        .filter(custom_filed_q())
        .values_list("event_id", flat=True),
        Recap.objects.filter(ambassador_id=1, event_id__in=[1, 2])
        .filter(legacy_filed_q())
        .values_list("event_id", flat=True),
        Attendance.objects.filter(
            event_id__in=[1, 2], ambassador_id__in=[3, 4]
        ).select_related("source"),
        CustomRecap.objects.filter(event_id__in=[1, 2], ambassador_id__in=[3, 4])
        .filter(custom_filed_q())
        .order_by("-id")
        .values_list("event_id", "ambassador_id", "uuid"),
        Recap.objects.filter(event_id__in=[1, 2], ambassador_id__in=[3, 4])
        .filter(legacy_filed_q())
        .order_by("-id")
        .values_list("event_id", "ambassador_id", "uuid"),
        CheckinProgramChange.objects.filter(
            event_id__in=[1, 2], ambassador_id__in=[3, 4]
        ).order_by("-created_at", "-id"),
        CheckinStoreChange.objects.filter(
            event_id__in=[1, 2], ambassador_id__in=[3, 4]
        )
        .select_related("to_retailer")
        .order_by("-created_at", "-id"),
        CheckinFieldIssue.objects.filter(kind="hours_reported"),
        CheckinFieldIssue.objects.filter(kind="wrong_store_flagged"),
    ]
    for qs in queries:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql


# ---------------------------------------------------------------------------
# 2. Item 2: photon_reverse limit=5 housenumber selection
# ---------------------------------------------------------------------------
def _fake_photon_resp(features: list[dict]):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"features": features}
    return resp


def test_photon_reverse_requests_limit_5_and_prefers_nearby_housenumber():
    captured: dict = {}

    def fake_get(url, *, params=None, timeout=None, headers=None):
        captured["params"] = params
        return _fake_photon_resp(
            [
                {
                    "geometry": {"coordinates": [-111.9955, 33.6122]},
                    "properties": {
                        "street": "North 40th Street",
                        "city": "Phoenix",
                        "state": "Arizona",
                        "postcode": "85032",
                    },
                },
                {
                    "geometry": {"coordinates": [-111.9954, 33.6123]},
                    "properties": {
                        "housenumber": "13802",
                        "street": "North 40th Street",
                        "city": "Phoenix",
                        "state": "Arizona",
                        "postcode": "85032",
                    },
                },
            ]
        )

    with patch.object(geocoding.httpx, "get", side_effect=fake_get):
        hit = geocoding.photon_reverse(33.6122, -111.9955)

    assert captured["params"] == {"lat": 33.6122, "lon": -111.9955, "limit": 5}
    assert hit == {
        "address": "13802 North 40th Street, Phoenix, Arizona 85032",
        "city": "Phoenix",
        "state": "Arizona",
        "postcode": "85032",
    }


def test_photon_reverse_ignores_far_housenumber_and_falls_back_to_street_then_name():
    # Far housenumber (>150 m away) is skipped in favor of nearby street feature.
    far_resp = _fake_photon_resp(
        [
            {
                "geometry": {"coordinates": [-111.9955, 33.6122]},
                "properties": {
                    "street": "North 40th Street",
                    "city": "Phoenix",
                    "state": "AZ",
                    "postcode": "85032",
                },
            },
            {
                # ~550 m north of query point
                "geometry": {"coordinates": [-111.9955, 33.6172]},
                "properties": {
                    "housenumber": "14200",
                    "street": "North 40th Street",
                    "city": "Phoenix",
                    "state": "AZ",
                    "postcode": "85032",
                },
            },
        ]
    )
    with patch.object(geocoding.httpx, "get", return_value=far_resp):
        hit = geocoding.photon_reverse(33.6122, -111.9955)
    assert hit == {
        "address": "North 40th Street, Phoenix, AZ 85032",
        "city": "Phoenix",
        "state": "AZ",
        "postcode": "85032",
    }

    # Name-only first feature yields to street feature second.
    park_then_street = _fake_photon_resp(
        [
            {"properties": {"name": "City Park", "city": "Austin", "state": "TX"}},
            {"properties": {"street": "Congress Ave", "city": "Austin", "state": "TX"}},
        ]
    )
    with patch.object(geocoding.httpx, "get", return_value=park_then_street):
        hit2 = geocoding.photon_reverse(30.2672, -97.7431)
    assert hit2 == {
        "address": "Congress Ave, Austin, TX",
        "city": "Austin",
        "state": "TX",
        "postcode": "",
    }

    # Only name-only feature still works as final fallback.
    name_only = _fake_photon_resp(
        [{"properties": {"name": "Liberty State Park", "city": "Jersey City", "state": "NJ"}}]
    )
    with patch.object(geocoding.httpx, "get", return_value=name_only):
        hit3 = geocoding.photon_reverse(40.703, -74.052)
    assert hit3 == {
        "address": "Liberty State Park, Jersey City, NJ",
        "city": "Jersey City",
        "state": "NJ",
        "postcode": "",
    }


# ---------------------------------------------------------------------------
# 3. Item 2 & 4: recent_checkin_locations soft-merge, ordering, and key contract
# ---------------------------------------------------------------------------
class _FakeQS:
    def __init__(self, items):
        self._items = list(items)

    def filter(self, *a, **k):
        return self

    def exclude(self, *a, **k):
        return self

    def order_by(self, *a, **k):
        return self

    def select_related(self, *a, **k):
        return self

    def values(self, *a, **k):
        return self

    def values_list(self, *a, **k):
        return self

    def __getitem__(self, item):
        return self._items[item]

    def __iter__(self):
        return iter(self._items)


def test_recent_checkin_locations_soft_merge_ordering_and_key_contract():
    sig = inspect.signature(checkin_web.recent_checkin_locations)
    assert sig.parameters["limit"].default == 250

    tenant = SimpleNamespace(id=77, slug="brand-x", checkin_code="BX123")
    emp_unnumbered_addr = "Tamarack Road, Owensboro, Kentucky"
    events = [
        {
            "id": 10,
            "name": "Product Seeding",
            "address": "Product Seeding · BA Jane",
            "coordinates": None,
        },
        {
            "id": 11,
            "name": "8/2/2026 - North 40th Street, Phoenix, Arizona 85032",
            "address": "North 40th Street, Phoenix, Arizona 85032",
            "coordinates": None,
        },
        {
            "id": 12,
            "name": "8/1/2026 - Tamarack Road, Owensboro, Kentucky",
            "address": emp_unnumbered_addr,
            "coordinates": None,
        },
    ]
    event_mps = [
        (
            12,
            37.7565,
            -87.1292,
            address_hash(emp_unnumbered_addr),
            "1035 Tamarack Rd, Owensboro, KY 42301",
            "Liquor Barn",
        ),
    ]
    requests = [
        {
            "id": 20,
            "name": "American Ice - Circle K Phoenix",
            "retailer_name": "Circle K",
            "retailer__name": None,
            "address": "13802 N. 40th Street, Phoenix, AZ 85032",
            "coordinates": [33.6122, -111.9955],
        },
        {
            "id": 21,
            "name": "Scheduled Request Title",
            "retailer_name": "",
            "retailer__name": "Total Wine",
            "address": "500 Oak Blvd, Tempe, AZ 85281",
            "coordinates": None,
        },
    ]
    ale_rows = [
        {
            "name": "Pending Door",
            "address": "777 Elm Ave",
            "city": "Mesa",
            "state": "AZ",
            "zip": "85201",
            "lat": 33.415,
            "lng": -111.831,
            "position_status": AccountListEntry.POSITION_PENDING,
        },
        {
            "name": "Verified Door",
            "address": "888 Pine St, Scottsdale, AZ 85251",
            "city": "",
            "state": "",
            "zip": "",
            "lat": 33.4942,
            "lng": -111.9261,
            "position_status": AccountListEntry.POSITION_OK,
        },
    ]
    retailers = [
        {
            "name": "Circle K Roster Name",
            "address": "13802 N. 40th Street, Phoenix, AZ 85032",
        },
        {
            "name": "Alpha Market",
            "address": "100 First St, Mesa, AZ 85201",
        },
    ]

    with (
        patch.object(checkin_web, "is_unbranded_photos_only_checkin", return_value=False),
        patch.object(Event.objects, "filter", return_value=_FakeQS(events)),
        patch.object(EventMapPoint.objects, "filter", return_value=_FakeQS(event_mps)),
        patch.object(Request.objects, "filter", return_value=_FakeQS(requests)),
        patch.object(RequestMapPoint.objects, "filter", return_value=_FakeQS([])),
        patch.object(AccountListEntry.objects, "filter", return_value=_FakeQS(ale_rows)),
        patch.object(Retailer.objects, "filter", return_value=_FakeQS(retailers)),
    ):
        out = checkin_web.recent_checkin_locations(tenant)

    # Synthetic Product Seeding address skipped.
    assert all("Product Seeding" not in row["address"] for row in out)

    # Section ordering:
    # (a) Events: #11 upgraded to Request numbered addr + Retailer roster name + Request coords;
    #     #12 upgraded via hash-matched EventMapPoint.resolved_address + coords;
    # (b) Retailers: Alpha Market;
    # (c) AccountListEntry (Pending Door without coords, Verified Door with coords),
    #     then Request (Total Wine).
    assert [r["address"] for r in out] == [
        "13802 N. 40th Street, Phoenix, AZ 85032",
        "1035 Tamarack Rd, Owensboro, KY 42301",
        "100 First St, Mesa, AZ 85201",
        "777 Elm Ave, Mesa, AZ 85201",
        "888 Pine St, Scottsdale, AZ 85251",
        "500 Oak Blvd, Tempe, AZ 85281",
    ]
    assert out[0] == {
        "name": "Circle K Roster Name",
        "address": "13802 N. 40th Street, Phoenix, AZ 85032",
        "lat": 33.6122,
        "lng": -111.9955,
    }
    assert out[1]["lat"] == pytest.approx(37.7565)
    assert out[1]["lng"] == pytest.approx(-87.1292)
    # Retailer without coords keeps ONLY {"name", "address"}
    assert set(out[2].keys()) == {"name", "address"}
    # POSITION_PENDING AccountListEntry must NOT attach coords
    assert set(out[3].keys()) == {"name", "address"}
    assert out[3]["name"] == "Pending Door"
    # POSITION_OK AccountListEntry attaches coords
    assert set(out[4].keys()) == {"name", "address", "lat", "lng"}
    assert out[4]["name"] == "Verified Door"
    # Request door uses retailer__name fallback
    assert out[5] == {"name": "Total Wine", "address": "500 Oak Blvd, Tempe, AZ 85281"}


# ---------------------------------------------------------------------------
# 4. Item 4: known_store_name & known_store_number SQL house-number prefilter
# ---------------------------------------------------------------------------
def test_known_store_name_prefilters_by_house_number_and_short_circuits():
    seen_filters: list[dict] = []

    class _TrackingQS:
        def __init__(self, rows):
            self._rows = rows

        def exclude(self, *a, **k):
            return self

        def filter(self, *a, **k):
            seen_filters.append(k)
            return self

        def order_by(self, *a, **k):
            return self

        def values_list(self, *a, **k):
            return self

        def __getitem__(self, item):
            return self._rows[item]

    req_qs = _TrackingQS(
        [("Total Wine", "Demo", "1234 Main St, Austin, TX 78701")]
    )
    ev_qs = _TrackingQS([])

    with (
        patch.object(Request.objects, "filter", return_value=req_qs),
        patch.object(Event.objects, "filter", return_value=ev_qs),
    ):
        found = checkin_web.known_store_name(99, "1234 Main Street, Austin, TX")

    assert found == "Total Wine"
    assert {"address__istartswith": "1234 "} in seen_filters


# ---------------------------------------------------------------------------
# 5. Item 3: store_change_refusal allows not_started
# ---------------------------------------------------------------------------
def test_store_change_refusal_allows_not_started():
    tenant = SimpleNamespace(id=5)
    event = SimpleNamespace(
        id=100,
        tenant=tenant,
        request_id=None,
        co_activation_host_id=None,
        custom_recap_template_id=None,
        created_by_id=42,
        address="123 Main St, Austin, TX",
    )
    amb = SimpleNamespace(id=7, user_id=42)

    no_rows = MagicMock()
    no_rows.exclude.return_value.exists.return_value = False
    no_rows.exists.return_value = False

    with (
        patch.object(checkin_web, "has_recap", return_value=False),
        patch.object(checkin_web, "tenant_location_mode", return_value="store"),
        patch("events.models.Event.objects.filter", return_value=no_rows),
        patch("ambassadors.models.AmbassadorEvent.objects.filter", return_value=no_rows),
        patch("recaps.models.CustomRecap.objects.filter", return_value=no_rows),
        patch("recaps.models.Recap.objects.filter", return_value=no_rows),
        patch.object(checkin_web, "clock_state", return_value={"state": "not_started"}),
    ):
        assert store_change.store_change_refusal(event=event, ambassador=amb) is None


# ---------------------------------------------------------------------------
# 6. Item 1: CheckinFieldIssue constants, shift_history_for, mailer clock note
# ---------------------------------------------------------------------------
def test_checkin_field_issue_includes_new_non_issue_kinds_without_choices():
    assert "hours_reported" in CheckinFieldIssue.KINDS
    assert "wrong_store_flagged" in CheckinFieldIssue.KINDS
    assert "geofence_prompt" in CheckinFieldIssue.KINDS
    assert "hours_reported" in CheckinFieldIssue.NON_ISSUE_KINDS
    assert "wrong_store_flagged" in CheckinFieldIssue.NON_ISSUE_KINDS
    assert "geofence_prompt" not in CheckinFieldIssue.NON_ISSUE_KINDS
    kind_field = CheckinFieldIssue._meta.get_field("kind")
    from recaps.checkin_issue_schema import KIND_LABELS

    assert KIND_LABELS["geofence_prompt"] == "Distance warning (>0.5 mi)"
    assert not kind_field.choices


def test_shift_history_includes_unclocked_only_when_recap_filed_and_hides_money():
    tenant = SimpleNamespace(id=12, slug="acme")
    amb = SimpleNamespace(id=34)
    ev_filed_no_clock = SimpleNamespace(
        id=101,
        name="10/5/2026 - 10 Main St",
        address="10 Main St",
        date=datetime.datetime(2026, 10, 5, 16, 0, tzinfo=datetime.timezone.utc),
    )
    ev_unfiled_no_clock = SimpleNamespace(
        id=102,
        name="10/6/2026 - 20 Main St",
        address="20 Main St",
        date=datetime.datetime(2026, 10, 6, 16, 0, tzinfo=datetime.timezone.utc),
    )
    bookings = [
        SimpleNamespace(event_id=101, event=ev_filed_no_clock, is_approved=False),
        SimpleNamespace(event_id=102, event=ev_unfiled_no_clock, is_approved=False),
    ]

    mock_dismissed = MagicMock()
    mock_dismissed.covers.return_value = False

    with (
        patch(
            "ambassadors.models.AmbassadorEvent.objects.filter",
            return_value=_FakeQS(bookings),
        ),
        patch("recaps.dismissals.DismissedLookup", return_value=mock_dismissed),
        patch("ambassadors.attendance_hours.clock_facts", return_value={}),
        patch.object(CustomRecap.objects, "filter", return_value=_FakeQS([101])),
        patch.object(Recap.objects, "filter", return_value=_FakeQS([])),
        patch("events.models.PayrollApproval.objects.filter", return_value=[]),
        patch.object(checkin_web, "is_unbranded_photos_only_checkin", return_value=False),
    ):
        out = checkin_history.shift_history_for(ambassador=amb, tenant=tenant)

    assert len(out["shifts"]) == 1
    row = out["shifts"][0]
    assert row["clockInAt"] is None
    assert row["clockOutAt"] is None
    assert row["onTheClock"] is False
    assert row["hours"] is None
    assert row["recapFiled"] is True
    assert row["noClock"] is True
    assert out["totalHours"] == 0.0

    flat = repr(out).lower()
    for banned in ("rate", "pay'", "estimated", "amount", "email", "phone"):
        assert banned not in flat


@override_settings(
    CHECKIN_RECAP_NOTIFY_EMAILS=["ops@igniteproductions.co"],
    PUBLIC_CHECKIN_BASE_URL="https://client.igniteproductions.co",
)
def test_notify_checkin_recap_submitted_keeps_hours_sentence_and_adds_clock_note():
    tenant = SimpleNamespace(id=1, name="Torch", slug="torch")
    event = SimpleNamespace(id=50, name="Total Wine", address="123 Main St", tenant=tenant)
    user = SimpleNamespace(first_name="Alex", last_name="Rivera")
    amb = SimpleNamespace(id=70, user=user, phone="5551234567")
    recap = SimpleNamespace(
        uuid=uuid.uuid4(),
        event=event,
        event_id=50,
        ambassador=amb,
        ambassador_id=70,
        tenant=tenant,
        is_third_party=False,
        source_label="",
        submit_checks={
            "items": [],
            "clockAtSubmit": {
                "state": "not_started",
                "reportedStart": "11:00 AM",
                "reportedEnd": "3:00 PM",
                "note": "Phone died",
            },
        },
    )

    captured: dict = {}

    def capture(self):
        captured["envelope"] = self.envelope()

    ae_exists = MagicMock()
    ae_exists.exists.return_value = True

    with (
        patch("utils.mailer.Mailer.send_now", capture),
        patch("ambassadors.models.AmbassadorEvent.objects.filter", return_value=ae_exists),
        patch.object(checkin_web, "clock_state", return_value={"state": "not_started"}),
    ):
        checkin_web.notify_checkin_recap_submitted(recap)

    html = captured["envelope"].html
    assert "Approving it logs their hours." in html
    assert "Note: No clock-in punch was recorded for this shift" in html
    assert "11:00 AM" in html and "3:00 PM" in html

    # Also verify clocked_in note
    with (
        patch("utils.mailer.Mailer.send_now", capture),
        patch("ambassadors.models.AmbassadorEvent.objects.filter", return_value=ae_exists),
        patch.object(checkin_web, "clock_state", return_value={"state": "clocked_in"}),
    ):
        checkin_web.notify_checkin_recap_submitted(recap)

    html2 = captured["envelope"].html
    assert "Approving it logs their hours." in html2
    assert "Note: Ambassador is still clocked in (no clock-out punch yet)." in html2


# ---------------------------------------------------------------------------
# 7. Item 7: @_offthread_view & public_checkin_realtime_token sections flattening
# ---------------------------------------------------------------------------
def test_checkin_views_wrapped_with_offthread_view():
    assert inspect.iscoroutinefunction(checkin_views.public_checkin_clock)
    assert inspect.iscoroutinefunction(checkin_views.public_checkin_shift_status)
    assert inspect.iscoroutinefunction(checkin_views.public_checkin_report_hours)


def test_public_checkin_realtime_token_flattens_sections_fields_and_includes_products():
    rf = RequestFactory()
    req = rf.post(
        "/api/public/checkin/abc123/realtime-token",
        data=json.dumps({"session": "tok", "lang": "en"}),
        content_type="application/json",
    )
    fake_event = SimpleNamespace(
        id=10,
        tenant=SimpleNamespace(id=3, name="Feel Free"),
        name="Total Wine Austin",
    )
    fake_amb = SimpleNamespace(id=20)
    serialized_tpl = {
        "id": "1",
        "name": "Sampling",
        "sections": [
            {
                "id": "s1",
                "title": "Numbers",
                "fields": [
                    {"id": "f1", "label": "Samples Given"},
                    {"id": "f2", "label": "Units Sold"},
                ],
            },
            {
                "id": "s2",
                "title": "Notes",
                "fields": [
                    {"id": "f3", "label": "Shopper Feedback"},
                ],
            },
        ],
        "products": [
            {"id": "p1", "name": "Feel Free Classic 2oz"},
            {"id": "p2", "name": "Feel Free Berry 2oz"},
        ],
    }

    captured_kwargs: dict = {}

    def fake_secret(**kw):
        captured_kwargs.update(kw)
        return {"clientSecret": "ek_test", "expiresAt": 9999999999}

    with (
        patch.object(checkin_views, "_over_limit", return_value=False),
        patch.object(
            checkin_views, "_load_session", return_value=((fake_event, fake_amb), None)
        ),
        patch.object(checkin_web, "serialize_template", return_value=serialized_tpl),
        patch("utils.ai_text.create_realtime_client_secret", side_effect=fake_secret),
    ):
        resp = asyncio.run(checkin_views.public_checkin_realtime_token(req, "abc123"))

    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body["available"] is True
    assert body["templateFields"] == [
        "Samples Given",
        "Units Sold",
        "Shopper Feedback",
    ]
    assert "Samples Given" in captured_kwargs["instructions"]
    assert "Feel Free Classic 2oz" in captured_kwargs["instructions"]
    assert "Feel Free Berry 2oz" in captured_kwargs["instructions"]


# ---------------------------------------------------------------------------
# 8. Item 1: public_checkin_report_hours & _record_submit_checks
# ---------------------------------------------------------------------------
def test_public_checkin_report_hours_route_and_merge():
    assert reverse(
        "events.public_checkin_report_hours", kwargs={"code": "abc123"}
    ).endswith("/checkin/abc123/report-hours")

    rf = RequestFactory()
    fake_event = SimpleNamespace(id=10, tenant_id=3)
    fake_amb = SimpleNamespace(id=20)
    fake_recap = SimpleNamespace(
        pk=555,
        submit_checks={
            "version": 1,
            "checkedAt": "2026-10-01T12:00:00Z",
            "items": [{"code": "sold_exceeds_sampled"}],
        },
    )

    mock_update_qs = MagicMock()
    mock_first_qs = MagicMock()
    mock_first_qs.order_by.return_value.first.return_value = fake_recap

    def fake_filter(*a, **k):
        if "pk" in k:
            return mock_update_qs
        return mock_first_qs

    req = rf.post(
        "/api/public/checkin/abc123/report-hours",
        data=json.dumps(
            {
                "session": "tok",
                "startTime": "  11:00 AM  ",
                "endTime": " 3:00 PM ",
                "note": "  Missed clock in  ",
            }
        ),
        content_type="application/json",
    )

    with (
        patch.object(checkin_views, "_over_limit", return_value=False),
        patch.object(
            checkin_views, "_load_session", return_value=((fake_event, fake_amb), None)
        ),
        patch.object(checkin_web, "clock_state", return_value={"state": "not_started"}),
        patch.object(CustomRecap.objects, "filter", side_effect=fake_filter),
        patch.object(CheckinFieldIssue.objects, "create") as mock_issue_create,
    ):
        resp = asyncio.run(checkin_views.public_checkin_report_hours(req, "abc123"))

    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body == {
        "ok": True,
        "reportedStart": "11:00 AM",
        "reportedEnd": "3:00 PM",
        "note": "Missed clock in",
    }
    mock_update_qs.update.assert_called_once()
    merged = mock_update_qs.update.call_args.kwargs["submit_checks"]
    assert merged["version"] == 1
    assert merged["checkedAt"] == "2026-10-01T12:00:00Z"
    assert merged["items"] == [{"code": "sold_exceeds_sampled"}]
    assert merged["clockAtSubmit"] == {
        "state": "not_started",
        "reportedStart": "11:00 AM",
        "reportedEnd": "3:00 PM",
        "note": "Missed clock in",
    }
    mock_issue_create.assert_called_once()
    assert mock_issue_create.call_args.kwargs["kind"] == "hours_reported"


def test_record_submit_checks_merges_clock_without_mutating_items_or_broken_checks():
    recap = CustomRecap(id=777)
    event = SimpleNamespace(id=10)
    amb = SimpleNamespace(id=20)
    base_payload = {
        "version": 1,
        "checkedAt": "2026-10-01T12:00:00Z",
        "items": [{"code": "sold_exceeds_sampled"}],
    }

    mock_qs = MagicMock()
    with (
        patch.object(checkin_views, "_template_fields_for_check", return_value=[]),
        patch.object(checkin_views, "record_submit_checks", return_value=base_payload),
        patch.object(checkin_web, "clock_state", return_value={"state": "not_started"}),
        patch.object(CustomRecap.objects, "filter", return_value=mock_qs),
    ):
        checkin_views._record_submit_checks(
            recap,
            {"reportedStartTime": "10:00 AM", "reportedEndTime": "2:00 PM"},
            event,
            amb,
            field_values=[],
            files=[],
            total_engagements=None,
            recap_only=False,
        )

    mock_qs.update.assert_called_once()
    saved = mock_qs.update.call_args.kwargs["submit_checks"]
    assert saved["items"] == [{"code": "sold_exceeds_sampled"}]
    assert saved["clockAtSubmit"] == {
        "state": "not_started",
        "reportedStart": "10:00 AM",
        "reportedEnd": "2:00 PM",
        "note": "",
    }

    # When precheck failed (record_submit_checks returned None), never write clockAtSubmit.
    mock_qs_broken = MagicMock()
    with (
        patch.object(checkin_views, "_template_fields_for_check", return_value=[]),
        patch.object(checkin_views, "record_submit_checks", return_value=None),
        patch.object(CustomRecap.objects, "filter", return_value=mock_qs_broken),
    ):
        checkin_views._record_submit_checks(
            recap,
            {},
            event,
            amb,
            field_values=[],
            files=[],
            total_engagements=None,
            recap_only=False,
        )
    mock_qs_broken.update.assert_not_called()


# ---------------------------------------------------------------------------
# 9. Item 1 & 4: WalkupShiftType.ambassador_uuid + batch _build_walkup_row
# ---------------------------------------------------------------------------
def test_walkup_shift_type_and_batch_build_walkup_row():
    sig = inspect.signature(walkup._build_walkup_row)
    assert "preloaded" in sig.parameters
    assert sig.parameters["preloaded"].default is None

    amb_uuid = uuid.uuid4()
    ev_uuid = uuid.uuid4()
    ae_uuid = uuid.uuid4()
    ret_uuid = uuid.uuid4()
    recap_uuid = str(uuid.uuid4())
    now = datetime.datetime(2026, 10, 5, 16, 0, tzinfo=datetime.timezone.utc)

    event = SimpleNamespace(
        id=10,
        uuid=ev_uuid,
        name="Circle K Phoenix",
        tenant_id=3,
        tenant=SimpleNamespace(name="American Ice"),
        coordinates=[],  # empty -> should fall back to EventMapPoint
    )
    amb = SimpleNamespace(
        id=20,
        uuid=amb_uuid,
        phone="4805550199",
        is_active=True,
        user=SimpleNamespace(
            first_name="Jamie", last_name="Lee", email="jamie@example.com"
        ),
    )
    ae = SimpleNamespace(
        uuid=ae_uuid,
        event=event,
        event_id=10,
        ambassador=amb,
        ambassador_id=20,
        is_approved=False,
        created_at=now,
    )
    clock_in = SimpleNamespace(
        source=SimpleNamespace(name="clock_in"),
        clock_time=now,
        coordinates=[33.6122, -111.9955],
    )
    clock_out = SimpleNamespace(
        source=SimpleNamespace(name="clock_out"),
        clock_time=now + datetime.timedelta(hours=4),
        coordinates=[33.6122, -111.9955],
    )
    prog_change = SimpleNamespace(
        from_name="Retail Sampling",
        to_name="Event Activation",
        created_at=now,
    )
    store_mv = SimpleNamespace(
        from_address="1 Old Rd",
        from_store_name="Old Mart",
        to_address="2 New Rd",
        to_store_name="New Mart",
        created_at=now,
        distance_km=0.12,
        far_override=False,
        created_retailer=True,
        to_retailer_id=9,
        to_retailer=SimpleNamespace(uuid=ret_uuid),
    )

    preloaded = {
        "atts": {(10, 20): [clock_in, clock_out]},
        "recaps": {(10, 20): (recap_uuid, "custom")},
        "program_changes": {(10, 20): prog_change},
        "store_changes": {(10, 20): store_mv},
        # ~0.69 miles north of clock-in
        "map_points": {10: (33.6222, -111.9955, "geocoded")},
    }

    row = walkup._build_walkup_row(ae, preloaded=preloaded)
    assert row.ambassador_uuid == str(amb_uuid)
    assert row.ambassador_event_uuid == str(ae_uuid)
    assert row.event_uuid == str(ev_uuid)
    assert row.has_recap is True
    assert row.recap_uuid == recap_uuid
    assert row.recap_kind == "custom"
    assert row.distance_from_venue_mi is not None
    assert 0.5 < row.distance_from_venue_mi < 0.9
    assert row.has_clock_in_gps is True
    assert row.has_venue_pin is True
    assert row.program_changed_from == "Retail Sampling"
    assert row.program_changed_to == "Event Activation"
    assert row.store_changed_from == "Old Mart · 1 Old Rd"
    assert row.store_changed_to == "New Mart · 2 New Rd"
    assert row.store_change_retailer_uuid == str(ret_uuid)

    # Punch GPS captured, event has no venue pin → distinguishes "No venue pin" from "No GPS"
    no_pin = walkup._build_walkup_row(
        ae,
        preloaded={**preloaded, "map_points": {}},
    )
    assert no_pin.distance_from_venue_mi is None
    assert no_pin.has_clock_in_gps is True
    assert no_pin.has_venue_pin is False

    # Clock-in without coordinates → has_clock_in_gps is False
    no_gps_punch = SimpleNamespace(
        source=SimpleNamespace(name="clock_in"),
        clock_time=clock_in.clock_time,
        coordinates=None,
    )
    no_gps = walkup._build_walkup_row(
        ae,
        preloaded={**preloaded, "atts": {(10, 20): [no_gps_punch, clock_out]}},
    )
    assert no_gps.distance_from_venue_mi is None
    assert no_gps.has_clock_in_gps is False
    assert no_gps.has_venue_pin is True
