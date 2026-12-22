"""Tests for:
1. Cross-tenant BA double-booking & drive-time conflict guard (staffing/conflicts.py,
   Smart BA Matching, inviteAmbassadorToShift, public Job Board + icsDownloadUrl).
2. Clock-in GPS geofence verification (ambassadors/geofence.py, mobile clock-in
   mutation, public web check-in 409/confirmFar, Live Board, Payroll Timesheet,
   and Attendance GraphQL ops visibility).
3. Multi-event bulk reschedule (bulkRescheduleEvents + consolidated email) and
   recurring shift series generator (createRecurringRequestSeries with DST safety).

Fast unit, SQL-compilation, and GraphQL SDL tests run locally under
``DATABASE_URL=sqlite:///:memory:``; PostgreSQL-backed ``@pytest.mark.django_db``
integration tests run automatically in CI.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timedelta, timezone as dt_tz
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import strawberry
from django.conf import settings
from django.core.signing import Signer
from django.db.models import Q
from django.test import RequestFactory

from ambassadors.checkin_web import check_clock_in_geofence
from ambassadors.geofence import (
    GEOFENCE_THRESHOLD_MILES,
    event_venue_coords,
    extract_coords,
    geofence_distance_miles,
    geofence_mismatch_miles,
    haversine_miles,
)
from ambassadors.inputs import InviteAmbassadorToShiftInput
from ambassadors.models import Ambassador, AmbassadorEvent, Attendance
from ambassadors.mutations import (
    AmbassadorMutations,
    ClockInToShiftInput,
    _do_attendance,
)
from ambassadors.types import Attendance as AttendanceGraphQLType
from events.cancelled import active_event_q
from events.checkin_views import public_checkin_clock
from events.client_reschedule import (
    RescheduleError,
    RescheduleOutcome,
    bulk_reschedule_events_sync,
)
from events.inputs import (
    BulkRescheduleEventsInput,
    CreateRecurringRequestSeriesInput,
)
from events.live_board import LiveBoardQueries
from events.models import Event
from events.mutations import EventMutations, RequestMutations
from events.payroll import PayrollQueries, _shift_rows_for_bookings
from jobboard.models import JobBoardBooking
from jobboard.services import (
    Applicant,
    _conflicting_booking,
    event_ics_download_url,
)
from jobboard.views import public_job_board_apply
from staffing.conflicts import (
    ShiftConflict,
    _active_conflict_queryset,
    find_ba_shift_conflicts,
)
from staffing.matching import (
    SmartBaSignalInput,
    compute_smart_ba_matches,
    score_smart_ba_candidate,
)
from staffing.schema import _match_type

_IS_SQLITE = "sqlite" in (
    settings.DATABASES.get("default", {}).get("ENGINE") or ""
).lower()

LA = ZoneInfo("America/Los_Angeles")


def _fake_qs(rows, *, first_val=None, exists_val=None):
    qs = MagicMock()
    qs.all.return_value = qs
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.select_related.return_value = qs
    qs.prefetch_related.return_value = qs
    qs.only.return_value = qs
    qs.order_by.return_value = qs
    qs.distinct.return_value = qs
    qs.values.return_value = qs
    qs.annotate.return_value = qs
    qs.values_list.return_value = qs
    qs.__iter__.side_effect = lambda: iter(rows)
    qs.__getitem__.side_effect = lambda s: rows[s]
    qs.first.return_value = (
        first_val if first_val is not None else (rows[0] if rows else None)
    )
    qs.exists.return_value = bool(rows) if exists_val is None else bool(exists_val)
    return qs


def _mock_atomic():
    cm = MagicMock()
    cm.__enter__.return_value = None
    cm.__exit__.return_value = False
    return cm


def _make_tz(iana: str = "America/Los_Angeles"):
    return SimpleNamespace(name="Pacific", code=iana, offset=-480)


# ===========================================================================
# 1. ORM SQL Compilation & GraphQL SDL Parity
# ===========================================================================


def test_all_new_and_edited_orm_queries_compile_cleanly():
    """Every new/edited Django ORM query compiles cleanly without FieldError."""
    now = datetime(2026, 10, 15, 18, 0, tzinfo=dt_tz.utc)

    # Cross-tenant BA conflict query
    qs_conflicts = _active_conflict_queryset(
        [10, 20],
        now - timedelta(hours=18),
        now + timedelta(hours=18),
        exclude_event_id=99,
    )
    sql_conflicts, params_conflicts = qs_conflicts.query.get_compiler("default").as_sql()
    assert "is_approved" in sql_conflicts
    assert "deleted_at" in sql_conflicts
    assert "events_eventstatus" in sql_conflicts
    assert any("cancelled" in str(p).lower() for p in params_conflicts)

    # Live Board / Payroll clock-in GPS query
    qs_ci_coords = (
        Attendance.objects.filter(
            event_id__in=[1, 2],
            source__name="clock_in",
            coordinates__isnull=False,
        )
        .values_list("event_id", "ambassador_id", "coordinates")
        .order_by("clock_time", "id")
    )
    sql_ci, _ = qs_ci_coords.query.get_compiler("default").as_sql()
    assert "coordinates" in sql_ci

    # Payroll select_related event__request
    qs_payroll_shifts = AmbassadorEvent.objects.filter(
        is_approved=True,
        event__date__date__gte=date(2026, 10, 1),
        event__date__date__lte=date(2026, 10, 15),
    ).select_related("event", "event__tenant", "event__timezone", "event__request")
    sql_ps, _ = qs_payroll_shifts.query.get_compiler("default").as_sql()
    assert "request_id" in sql_ps

    # Job board cross-tenant booking & Ambassador match queries
    qs_jb = (
        JobBoardBooking.objects.filter(active_event_q(), cancelled_at__isnull=True)
        .filter(Q(phone="5125550199") | Q(email__iexact="ba@example.com"))
        .exclude(event_id=5)
        .select_related("event")
    )
    sql_jb, _ = qs_jb.query.get_compiler("default").as_sql()
    assert "cancelled_at" in sql_jb

    qs_amb = Ambassador.objects.filter(
        Q(phone="5125550199") | Q(phone__icontains="0199")
    ).values_list("id", "phone")
    sql_amb, _ = qs_amb.query.get_compiler("default").as_sql()
    assert "phone" in sql_amb

    # Clock-in event__request preload
    qs_clock = AmbassadorEvent.objects.select_related(
        "ambassador", "ambassador__user", "event", "event__request"
    ).filter(event__uuid="00000000-0000-0000-0000-000000000001")
    sql_clock, _ = qs_clock.query.get_compiler("default").as_sql()
    assert "request_id" in sql_clock


def test_graphql_schemas_expose_all_new_types_inputs_and_mutations():
    """Clients and mobile schemas expose every new field and mutation."""
    from config.schema_client import schema_clients
    from config.schema_mobile import schema_mobile

    sdl_c = schema_clients.as_str()
    sdl_m = schema_mobile.as_str()

    # Feature 1
    for token in (
        "hasTimeConflict: Boolean!",
        "hasTravelWarning: Boolean!",
        "travelBufferMinutes: Int",
        "conflictSummary: String",
        "forceOverlap: Boolean",
    ):
        assert token in sdl_c, f"Missing {token!r} in schema_clients"

    # Feature 2
    assert "geofenceMismatchMiles: Float" in sdl_c
    assert "confirmFar: Boolean" in sdl_m
    assert "geofenceWarning: Boolean!" in sdl_m
    assert "geofenceMismatchMiles: Float" in sdl_m

    # Feature 3
    assert "bulkRescheduleEvents(" in sdl_c
    assert "input BulkRescheduleEventsInput" in sdl_c
    assert "type BulkRescheduleEventsResponse" in sdl_c
    assert "movedCount: Int!" in sdl_c
    assert "skippedCount: Int!" in sdl_c
    assert "movedEventIds: [ID!]!" in sdl_c
    assert "skippedReasons: [String!]!" in sdl_c

    assert "createRecurringRequestSeries(" in sdl_c
    assert "input CreateRecurringRequestSeriesInput" in sdl_c
    assert "type CreateRecurringRequestSeriesResponse" in sdl_c
    assert "createdRequestUuids: [String!]!" in sdl_c
    assert "createdDates: [String!]!" in sdl_c


# ===========================================================================
# 2. Feature 1: Cross-Tenant Double-Booking & Drive-Time Conflict Guard
# ===========================================================================


def _make_conflict_ae(
    *,
    amb_id: int,
    ev_id: int,
    name: str,
    brand: str,
    start: datetime,
    end: datetime | None,
    coords=None,
    address: str = "",
):
    ev = SimpleNamespace(
        id=ev_id,
        name=name,
        tenant=SimpleNamespace(id=ev_id + 100, name=brand),
        start_time=start,
        end_time=end,
        new_end_time=None,
        date=start,
        coordinates=coords,
        address=address,
        request_id=None,
        request=None,
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
    )
    return SimpleNamespace(ambassador_id=amb_id, event_id=ev_id, event=ev)


def test_find_ba_shift_conflicts_detects_cross_tenant_overlap_and_prioritizes_over_travel():
    target_start = datetime(2026, 10, 20, 18, 0, tzinfo=dt_tz.utc)  # 11 AM PDT
    target_end = datetime(2026, 10, 20, 22, 0, tzinfo=dt_tz.utc)    # 3 PM PDT

    # BA 1 has BOTH a tight turnaround AND a hard overlap on another brand -> overlap wins
    ae_tight = _make_conflict_ae(
        amb_id=1,
        ev_id=101,
        name="Morning Demo",
        brand="Brand A",
        start=datetime(2026, 10, 20, 14, 0, tzinfo=dt_tz.utc),
        end=datetime(2026, 10, 20, 17, 45, tzinfo=dt_tz.utc),  # 15m gap
        coords=[34.0522, -118.2437],
    )
    ae_overlap = _make_conflict_ae(
        amb_id=1,
        ev_id=102,
        name="Total Wine Tasting",
        brand="Brand B",
        start=datetime(2026, 10, 20, 20, 0, tzinfo=dt_tz.utc),  # 1 PM PDT
        end=datetime(2026, 10, 21, 0, 0, tzinfo=dt_tz.utc),     # 5 PM PDT
        coords=[34.0522, -118.2437],
    )
    # BA 2 has only a distant drive turnaround (20 mi apart -> needs ~55m; only 40m gap)
    ae_drive = _make_conflict_ae(
        amb_id=2,
        ev_id=103,
        name="Sprouts Pasadena",
        brand="Brand C",
        start=datetime(2026, 10, 20, 13, 20, tzinfo=dt_tz.utc),
        end=datetime(2026, 10, 20, 17, 20, tzinfo=dt_tz.utc),  # 40m gap
        coords=[34.1478, -118.1445],  # ~20 mi from Santa Monica [34.0195, -118.4912]
    )
    # BA 3 has plenty of drive time (90m gap for ~20 mi) -> no conflict
    ae_ok = _make_conflict_ae(
        amb_id=3,
        ev_id=104,
        name="Early Shift",
        brand="Brand D",
        start=datetime(2026, 10, 20, 12, 30, tzinfo=dt_tz.utc),
        end=datetime(2026, 10, 20, 16, 30, tzinfo=dt_tz.utc),  # 90m gap
        coords=[34.1478, -118.1445],
    )

    with patch(
        "staffing.conflicts._active_conflict_queryset",
        return_value=[ae_tight, ae_overlap, ae_drive, ae_ok],
    ):
        found = find_ba_shift_conflicts(
            [1, 2, 3],
            target_start,
            target_end,
            exclude_event_id=999,
            target_lat=34.0195,
            target_lng=-118.4912,
        )

    assert set(found.keys()) == {1, 2}
    c1 = found[1]
    assert c1.has_time_conflict is True
    assert c1.has_travel_warning is False
    assert c1.conflicting_event_id == 102
    assert c1.conflicting_brand_name == "Brand B"
    assert c1.conflict_summary is not None
    assert c1.conflict_summary.startswith("Overlap: Total Wine Tasting (Brand B)")

    c2 = found[2]
    assert c2.has_time_conflict is False
    assert c2.has_travel_warning is True
    assert c2.travel_buffer_minutes == 40
    assert c2.travel_distance_miles is not None and c2.travel_distance_miles > 15.0
    assert c2.conflict_summary is not None
    assert "Tight turnaround: 40m gap · Sprouts Pasadena" in c2.conflict_summary


def test_find_ba_shift_conflicts_address_fallback_when_coords_missing():
    target_start = datetime(2026, 10, 20, 19, 0, tzinfo=dt_tz.utc)
    target_end = datetime(2026, 10, 20, 23, 0, tzinfo=dt_tz.utc)

    # 20m gap at different address -> flags travel warning
    ae_diff_addr = _make_conflict_ae(
        amb_id=10,
        ev_id=201,
        name="Whole Foods West",
        brand="Brand X",
        start=datetime(2026, 10, 20, 14, 40, tzinfo=dt_tz.utc),
        end=datetime(2026, 10, 20, 18, 40, tzinfo=dt_tz.utc),
        coords=None,
        address="100 West St, Austin, TX",
    )
    # 20m gap at SAME address -> no travel warning
    ae_same_addr = _make_conflict_ae(
        amb_id=11,
        ev_id=202,
        name="Whole Foods East",
        brand="Brand Y",
        start=datetime(2026, 10, 20, 14, 40, tzinfo=dt_tz.utc),
        end=datetime(2026, 10, 20, 18, 40, tzinfo=dt_tz.utc),
        coords=None,
        address="200 East Ave, Austin, TX",
    )

    with patch(
        "staffing.conflicts._active_conflict_queryset",
        return_value=[ae_diff_addr, ae_same_addr],
    ):
        found = find_ba_shift_conflicts(
            [10, 11],
            target_start,
            target_end,
            target_address="200 East Ave, Austin, TX",
        )

    assert set(found.keys()) == {10}
    assert found[10].has_travel_warning is True
    assert found[10].travel_buffer_minutes == 20
    assert found[10].travel_distance_miles is None
    assert "Tight turnaround: 20m gap · Whole Foods West" == found[10].conflict_summary


def test_smart_ba_scoring_applies_conflict_and_travel_penalties_and_schema_mapping():
    base_kwargs = dict(
        ba_id=7,
        ba_uuid="00000000-0000-0000-0000-000000000007",
        name="Jordan BA",
        email="jordan@example.com",
        phone="5125550101",
        units_per_hour=15.0,
        reliability_rate=96.0,
        on_time_checkins=10,
        total_tracked_shifts=10,
        brand_gigs=4,
        brand_certified=True,
        has_active_cert_doc=True,
        is_favorited=True,
        distance_miles=3.0,
        same_state=True,
        is_available=True,
    )
    clean = score_smart_ba_candidate(SmartBaSignalInput(**base_kwargs))
    travel = score_smart_ba_candidate(
        SmartBaSignalInput(
            **base_kwargs,
            has_travel_warning=True,
            travel_buffer_minutes=20,
            conflict_summary="Tight turnaround: 20m gap · Other Store (8.5 mi)",
        )
    )
    overlap = score_smart_ba_candidate(
        SmartBaSignalInput(
            **base_kwargs,
            has_time_conflict=True,
            travel_buffer_minutes=0,
            conflict_summary="Overlap: Other Store (Other Brand) 11:00 AM–3:00 PM",
        )
    )

    assert clean["score"] - travel["score"] == 15
    assert clean["score"] - overlap["score"] == 45
    assert travel["has_travel_warning"] is True
    assert travel["travel_buffer_minutes"] == 20
    assert "Tight turnaround: 20m gap · Other Store (8.5 mi)" in travel["reasons"]
    assert overlap["has_time_conflict"] is True
    assert "Overlap: Other Store (Other Brand) 11:00 AM–3:00 PM" in overlap["reasons"]

    gql_match = _match_type(overlap)
    assert gql_match.has_time_conflict is True
    assert gql_match.has_travel_warning is False
    assert gql_match.travel_buffer_minutes == 0
    assert gql_match.conflict_summary == overlap["conflict_summary"]


def test_compute_smart_ba_matches_batches_conflict_lookup_once():
    ev = SimpleNamespace(
        id=55,
        tenant_id=1,
        coordinates=[30.2672, -97.7431],
        address="525 N Lamar, Austin, TX",
        state=SimpleNamespace(code="TX"),
        request=None,
        start_time=datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 10, 20, 21, 0, tzinfo=dt_tz.utc),
        new_end_time=None,
        date=datetime(2026, 10, 20, 0, 0, tzinfo=dt_tz.utc),
    )
    ba1 = SimpleNamespace(
        id=1,
        uuid="00000000-0000-0000-0000-000000000001",
        user=SimpleNamespace(first_name="Ava", last_name="One", email="a@test.io"),
        phone="5125550101",
        coordinates=[30.27, -97.74],
        address="Austin, TX",
        location=None,
        _recurring_availability=[],
    )
    ba2 = SimpleNamespace(
        id=2,
        uuid="00000000-0000-0000-0000-000000000002",
        user=SimpleNamespace(first_name="Ben", last_name="Two", email="b@test.io"),
        phone="5125550102",
        coordinates=[30.27, -97.74],
        address="Austin, TX",
        location=None,
        _recurring_availability=[],
    )
    conflict_for_ba1 = ShiftConflict(
        has_time_conflict=True,
        has_travel_warning=False,
        travel_buffer_minutes=0,
        travel_distance_miles=None,
        conflicting_event_id=888,
        conflicting_event_name="Cross-Brand Demo",
        conflicting_brand_name="Other Brand",
        conflict_summary="Overlap: Cross-Brand Demo (Other Brand) 12:00 PM–4:00 PM",
    )

    with (
        patch("staffing.matching.Event.objects", _fake_qs([ev])),
        patch("staffing.matching.AmbassadorEvent.objects", _fake_qs([])),
        patch("staffing.matching.Tenant.objects", _fake_qs(["Feel Free"])),
        patch("staffing.matching.Ambassador.objects", _fake_qs([ba1, ba2])),
        patch("staffing.matching.TenantFavoriteAmbassador.objects", _fake_qs([])),
        patch("staffing.matching.AmbassadorDocument.objects", _fake_qs([])),
        patch(
            "academy.readiness.certified_ambassador_ids_for_tenant",
            return_value=(set(), set(), False),
        ),
        patch(
            "inventory.service.active_kit_holders_for_tenant", return_value={}
        ),
        patch(
            "staffing.matching._units_per_hour_by_ambassador", return_value={}
        ),
        patch(
            "staffing.matching._checkin_reliability_by_ambassador",
            return_value={},
        ),
        patch("staffing.matching._ratings_by_ambassador", return_value={}),
        patch(
            "staffing.matching._photo_quality_by_ambassador", return_value={}
        ),
        patch(
            "staffing.matching.find_ba_shift_conflicts",
            return_value={1: conflict_for_ba1},
        ) as mock_conflicts,
        patch("documents.readiness.compute_ba_shift_readiness", return_value={}),
    ):
        rows = compute_smart_ba_matches(tenant_id=1, event_id=55, limit=10)

    assert mock_conflicts.call_count == 1
    assert mock_conflicts.call_args[0][0] == [1, 2]
    assert len(rows) == 2
    # BA 2 (no conflict) outranks BA 1 (-45 overlap penalty)
    assert rows[0]["ba_numeric_id"] == 2
    assert rows[0]["has_time_conflict"] is False
    assert rows[1]["ba_numeric_id"] == 1
    assert rows[1]["has_time_conflict"] is True
    assert rows[1]["conflict_summary"] == conflict_for_ba1.conflict_summary


def test_invite_ambassador_to_shift_blocks_overlap_unless_force_overlap():
    amb = SimpleNamespace(id=11, uuid="amb-uuid-11", user_id=111)
    ev = SimpleNamespace(
        id=22,
        uuid="ev-uuid-22",
        tenant_id=5,
        tenant=SimpleNamespace(id=5, name="Brand A"),
        name="Target Shift",
        start_time=datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 10, 20, 21, 0, tzinfo=dt_tz.utc),
        new_end_time=None,
        date=datetime(2026, 10, 20, 0, 0, tzinfo=dt_tz.utc),
        coordinates=[30.26, -97.74],
        address="100 Main St",
        request_id=None,
        request=None,
    )
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=99)))
    )
    conflict = ShiftConflict(
        has_time_conflict=True,
        has_travel_warning=False,
        travel_buffer_minutes=0,
        travel_distance_miles=None,
        conflicting_event_id=77,
        conflicting_event_name="Rival Brand Demo",
        conflicting_brand_name="Rival Brand",
        conflict_summary="Overlap: Rival Brand Demo (Rival Brand) 12:00 PM–4:00 PM",
    )

    amb_mgr = MagicMock()
    amb_mgr.aget = AsyncMock(return_value=amb)
    ev_qs = MagicMock()
    ev_qs.aget = AsyncMock(return_value=ev)
    ev_mgr = MagicMock()
    ev_mgr.select_related.return_value = ev_qs

    ae_created = SimpleNamespace(uuid="ae-uuid-999")
    ae_mgr = MagicMock()
    ae_mgr.filter.return_value.aexists = AsyncMock(return_value=False)
    ae_mgr.acreate = AsyncMock(return_value=ae_created)

    mutations = AmbassadorMutations()

    with (
        patch("ambassadors.mutations.Ambassador.objects", amb_mgr),
        patch("ambassadors.mutations.Event.objects", ev_mgr),
        patch(
            "ambassadors.mutations._caller_can_manage_tenant",
            AsyncMock(return_value=True),
        ),
        patch(
            "ambassadors.mutations._caller_can_pick_ambassador",
            AsyncMock(return_value=True),
        ),
        patch(
            "staffing.conflicts.find_ba_shift_conflicts",
            return_value={11: conflict},
        ) as mock_conflicts,
        patch("ambassadors.mutations.AmbassadorEvent.objects", ae_mgr),
        patch("ambassadors.push.send_push_to_user", AsyncMock()),
    ):
        blocked = asyncio.run(
            mutations.invite_ambassador_to_shift(
                info,
                InviteAmbassadorToShiftInput(
                    ambassador_id=strawberry.ID("11"),
                    event_id=strawberry.ID("22"),
                    approved=False,
                    force_overlap=False,
                ),
            )
        )
        assert blocked.success is False
        assert "Double-booking conflict:" in blocked.message
        assert "forceOverlap" in blocked.message
        assert ae_mgr.acreate.await_count == 0

        forced = asyncio.run(
            mutations.invite_ambassador_to_shift(
                info,
                InviteAmbassadorToShiftInput(
                    ambassador_id=strawberry.ID("11"),
                    event_id=strawberry.ID("22"),
                    approved=False,
                    force_overlap=True,
                ),
            )
        )
        assert forced.success is True
        assert mock_conflicts.call_count == 1
        assert ae_mgr.acreate.await_count == 1


def test_jobboard_conflicting_booking_checks_cross_tenant_ambassador_events_and_ics_url():
    applicant = Applicant(
        first_name="Sam",
        last_name="BA",
        phone="5125550199",
        email="sam@example.com",
        note="",
    )
    gig = SimpleNamespace(
        event=SimpleNamespace(id=50, uuid="ev-50"),
        starts_at=datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
        ends_at=datetime(2026, 10, 20, 21, 0, tzinfo=dt_tz.utc),
    )
    conflicting_ae = SimpleNamespace(
        event=SimpleNamespace(id=88, name="Other Brand Shift")
    )
    conflict = ShiftConflict(
        has_time_conflict=True,
        has_travel_warning=False,
        travel_buffer_minutes=0,
        travel_distance_miles=None,
        conflicting_event_id=88,
        conflicting_event_name="Other Brand Shift",
        conflicting_brand_name="Other Brand",
        conflict_summary="Overlap: Other Brand Shift (Other Brand) 12:00 PM–4:00 PM",
    )

    amb_email_qs = _fake_qs([])
    amb_phone_qs = _fake_qs([(77, "(512) 555-0199"), (78, "512-555-9999")])
    amb_mgr = MagicMock()
    amb_mgr.filter.side_effect = [amb_email_qs, amb_phone_qs]

    with (
        patch("jobboard.services.JobBoardBooking.objects", _fake_qs([])),
        patch("jobboard.services.Ambassador.objects", amb_mgr),
        patch(
            "staffing.conflicts.find_ba_shift_conflicts",
            return_value={77: conflict},
        ) as mock_conflicts,
        patch(
            "jobboard.services.AmbassadorEvent.objects",
            _fake_qs([conflicting_ae]),
        ),
    ):
        clash = _conflicting_booking(applicant, gig)

    assert clash is conflicting_ae
    assert clash.event.name == "Other Brand Shift"
    assert mock_conflicts.call_args[0][0] == [77]

    # Verify ICS URL signing interoperates cleanly with tenants.calendar.ical
    ics_url = event_ics_download_url(gig.event)
    assert ics_url.endswith(".ics")
    from tenants.calendar.ical import verify_event_ics_token

    extracted_token = ics_url.rsplit("/", 1)[-1].removesuffix(".ics")
    assert verify_event_ics_token(extracted_token) == gig.event.id
    # The link carries its date; one without a date does not open.
    undated = Signer(salt="spark.ical.event.v1").sign(str(gig.event.id))
    assert undated not in ics_url
    assert verify_event_ics_token(undated) is None

    rf = RequestFactory()
    req = rf.post(
        "/api/public/jobs/tok123/apply",
        data=json.dumps(
            {
                "name": "Sam BA",
                "phone": "512-555-0199",
                "email": "sam@example.com",
                "gigIds": ["ev-50"],
            }
        ),
        content_type="application/json",
    )
    fake_board = SimpleNamespace(id=1, token="tok123")
    with (
        patch("jobboard.views._over_limit", return_value=False),
        patch(
            "jobboard.views.board_for_token",
            return_value=(fake_board, SimpleNamespace(brand_label="Torch")),
        ),
        patch(
            "jobboard.views.apply_to_gigs",
            return_value=[
                {
                    "id": "ev-50",
                    "status": "booked",
                    "message": "You're booked.",
                    "shift": {"title": "Torch · Demo"},
                }
            ],
        ),
    ):
        resp = public_job_board_apply(req, "tok123")
    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body["results"][0]["icsDownloadUrl"].endswith(".ics")
    assert (
        body["results"][0]["shift"]["icsDownloadUrl"]
        == body["results"][0]["icsDownloadUrl"]
    )


# ===========================================================================
# 3. Feature 2: Clock-In GPS Geofence Verification & Ops Visibility
# ===========================================================================


def test_geofence_coord_parsing_and_distance_math():
    assert extract_coords([30.2672, -97.7431]) == (30.2672, -97.7431)
    assert extract_coords((30.2672, -97.7431)) == (30.2672, -97.7431)
    assert extract_coords({"lat": 30.2672, "lng": -97.7431}) == (30.2672, -97.7431)
    assert extract_coords("30.2672, -97.7431") == (30.2672, -97.7431)
    assert extract_coords([0, 0]) is None
    assert extract_coords("0,0") is None
    assert extract_coords([91.0, -97.0]) is None
    assert extract_coords([30.0, 181.0]) is None
    assert extract_coords([float("nan"), -97.0]) is None
    assert extract_coords(None) is None

    ev_direct = SimpleNamespace(coordinates=[30.2672, -97.7431], request=None)
    ev_from_req = SimpleNamespace(
        coordinates=None,
        request=SimpleNamespace(coordinates=[30.2672, -97.7431]),
    )
    assert event_venue_coords(ev_direct) == (30.2672, -97.7431)
    assert event_venue_coords(ev_from_req) == (30.2672, -97.7431)

    # Near point (~0.14 mi north) -> within 0.5 mi threshold
    near = [30.2692, -97.7431]
    assert geofence_distance_miles(near, ev_direct) < GEOFENCE_THRESHOLD_MILES
    assert geofence_mismatch_miles(near, ev_direct) is None

    # Far point (~2.07 mi north) -> flags mismatch
    far = [30.2972, -97.7431]
    dist = geofence_distance_miles(far, ev_from_req)
    assert dist is not None and 1.9 <= dist <= 2.2
    assert geofence_mismatch_miles(far, ev_from_req) == dist
    assert haversine_miles([30.2672, -97.7431], far) == dist


def test_mobile_clock_in_geofence_warning_and_confirm_far_override():
    ev = SimpleNamespace(
        id=30,
        name="Whole Foods Lamar",
        coordinates=[30.2672, -97.7431],
        request_id=None,
        request=None,
    )
    amb_ev = SimpleNamespace(
        id=300,
        uuid="ae-300",
        ambassador=SimpleNamespace(id=3, user_id=33),
        event=ev,
        confirmed_at=None,
    )
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=33)))
    )
    fake_att = SimpleNamespace(
        id=900,
        uuid="att-900",
        clock_time=datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
    )

    with (
        patch(
            "ambassadors.mutations._resolve_amb_event_by_uuid",
            return_value=amb_ev,
        ),
        patch(
            "ambassadors.checkin_web.clock_in_is_for_a_past_day",
            return_value=False,
        ),
        patch(
            "ambassadors.mutations._record_attendance", return_value=fake_att
        ) as mock_rec,
        patch("ambassadors.mutations._auto_confirm_on_attendance"),
    ):
        # Far GPS without confirm_far -> warning, NO attendance recorded
        warn = asyncio.run(
            _do_attendance(
                info,
                ClockInToShiftInput(
                    ambassador_event_uuid=strawberry.ID("ae-300"),
                    latitude=30.3100,
                    longitude=-97.7431,
                    confirm_far=False,
                ),
                kind="clock_in",
            )
        )
        assert warn.success is False
        assert warn.geofence_warning is True
        assert warn.geofence_mismatch_miles is not None and warn.geofence_mismatch_miles > 2.0
        assert "Whole Foods Lamar" in warn.message
        assert mock_rec.call_count == 0

        # Far GPS WITH confirm_far=True -> records attendance + still returns mismatch miles
        ok = asyncio.run(
            _do_attendance(
                info,
                ClockInToShiftInput(
                    ambassador_event_uuid=strawberry.ID("ae-300"),
                    latitude=30.3100,
                    longitude=-97.7431,
                    confirm_far=True,
                ),
                kind="clock_in",
            )
        )
        assert ok.success is True
        assert ok.geofence_warning is False
        assert ok.geofence_mismatch_miles == warn.geofence_mismatch_miles
        assert mock_rec.call_count == 1


def test_web_checkin_clock_returns_409_on_geofence_mismatch_and_allows_confirm_far():
    ev = SimpleNamespace(
        id=44,
        name="HEB Mueller",
        coordinates=[30.2980, -97.7050],
        request_id=None,
        request=None,
    )
    mismatch, err_payload = check_clock_in_geofence(
        ev, [30.3400, -97.7050], confirm_far=False
    )
    assert mismatch is not None and mismatch > 2.5
    assert err_payload is not None
    assert err_payload["code"] == "geofence_mismatch"
    assert err_payload["geofenceMismatchMiles"] == mismatch

    rf = RequestFactory()
    amb = SimpleNamespace(id=7, user=SimpleNamespace(id=77))

    # 1) Without confirmFar -> HTTP 409
    req_block = rf.post(
        "/api/public/checkin/CODE1/clock",
        data=json.dumps(
            {
                "session": "sess-tok",
                "kind": "clock_in",
                "latitude": 30.3400,
                "longitude": -97.7050,
            }
        ),
        content_type="application/json",
    )
    with (
        patch("events.checkin_views._over_limit", return_value=False),
        patch("events.checkin_views._reject_clock_on_recap_link", return_value=None),
        patch("events.checkin_views._load_session", return_value=((ev, amb), None)),
        patch(
            "ambassadors.checkin_web.clock_in_is_for_a_past_day",
            return_value=False,
        ),
        patch(
            "ambassadors.checkin_web.clock_state",
            return_value={"state": "not_clocked_in"},
        ),
        patch("ambassadors.checkin_web.record_attendance") as mock_rec,
    ):
        resp_409 = asyncio.run(public_checkin_clock(req_block, "CODE1"))

    assert resp_409.status_code == 409
    body_409 = json.loads(resp_409.content)
    assert body_409["code"] == "geofence_mismatch"
    assert body_409["geofenceMismatchMiles"] == mismatch
    assert mock_rec.call_count == 0

    # 2) With confirmFar=True -> HTTP 200 and records attendance
    req_ok = rf.post(
        "/api/public/checkin/CODE1/clock",
        data=json.dumps(
            {
                "session": "sess-tok",
                "kind": "clock_in",
                "latitude": 30.3400,
                "longitude": -97.7050,
                "confirmFar": True,
            }
        ),
        content_type="application/json",
    )
    with (
        patch("events.checkin_views._over_limit", return_value=False),
        patch("events.checkin_views._reject_clock_on_recap_link", return_value=None),
        patch("events.checkin_views._load_session", return_value=((ev, amb), None)),
        patch(
            "ambassadors.checkin_web.clock_in_is_for_a_past_day",
            return_value=False,
        ),
        patch(
            "ambassadors.checkin_web.clock_state",
            side_effect=[{"state": "not_clocked_in"}, {"state": "clocked_in"}],
        ),
        patch(
            "ambassadors.checkin_web.ensure_walkup_booking",
            return_value=(SimpleNamespace(ambassador=amb, event=ev), False),
        ),
        patch("ambassadors.checkin_web.record_attendance") as mock_rec2,
        patch("ambassadors.checkin_web.record_location_ping"),
        patch("ambassadors.checkin_web.notify_checkin_landed_if_first"),
    ):
        resp_200 = asyncio.run(public_checkin_clock(req_ok, "CODE1"))

    assert resp_200.status_code == 200
    body_200 = json.loads(resp_200.content)
    assert body_200["clock"]["state"] == "clocked_in"
    assert body_200["geofenceMismatchMiles"] == mismatch
    assert mock_rec2.call_count == 1


def test_ops_visibility_live_board_payroll_and_attendance_surface_geofence_mismatch():
    # 1) PayrollShiftRow via _shift_rows_for_bookings
    ev = SimpleNamespace(
        id=61,
        uuid="ev-61",
        name="Sprouts Austin",
        tenant=SimpleNamespace(id=1, name="Brand A", default_mileage_rate=None),
        address="100 Main St",
        coordinates=[30.2672, -97.7431],
        request_id=None,
        request=None,
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
        start_time=datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 10, 20, 21, 0, tzinfo=dt_tz.utc),
        date=datetime(2026, 10, 20, 0, 0, tzinfo=dt_tz.utc),
        mileage_rate=None,
    )
    booking = SimpleNamespace(
        event_id=61,
        event=ev,
        ambassador_id=5,
        ambassador=SimpleNamespace(
            id=5,
            uuid="amb-5",
            phone="5125550105",
            user=SimpleNamespace(first_name="Kai", last_name="BA", email="kai@test.io"),
        ),
    )
    far_coords = [30.3100, -97.7431]
    expected_mismatch = geofence_mismatch_miles(far_coords, ev)
    assert expected_mismatch is not None and expected_mismatch > 2.0

    with (
        patch(
            "ambassadors.attendance_hours.clock_facts",
            return_value={
                (61, 5): {
                    "first_in": datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
                    "last_out": datetime(2026, 10, 20, 21, 0, tzinfo=dt_tz.utc),
                    "latest_kind": "clock_out",
                }
            },
        ),
        patch("ambassadors.attendance_hours.rate_map", return_value={(61, 5): 25.0}),
        patch("ambassadors.models.ShiftExtensionRequest.objects", _fake_qs([])),
        patch("ambassadors.models.PayableMileageClaim.objects", _fake_qs([])),
        patch("ambassadors.models.MileageSession.objects", _fake_qs([])),
        patch(
            "ambassadors.models.Attendance.objects",
            _fake_qs([(61, 5, "clock_in", "att-in-1", far_coords)]),
        ),
    ):
        shift_rows = _shift_rows_for_bookings([booking], with_ambassador=True)

    assert len(shift_rows) == 1
    assert shift_rows[0].geofence_mismatch_miles == expected_mismatch

    # 2) LiveBoardShift & LiveBoardBA
    ae_live = SimpleNamespace(
        ambassador_id=5,
        ambassador=booking.ambassador,
        is_approved=True,
        created_at=datetime(2026, 10, 19, 12, 0, tzinfo=dt_tz.utc),
        source="admin",
    )
    ev.ambassadors_events = SimpleNamespace(all=lambda: [ae_live])
    ev.retailer_id = None
    ev.retailer = None
    ev.tenant_id = 1
    ev.walkup_code = "WALK1"

    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=1)))
    )
    with (
        patch(
            "events.live_board._accessible_tenants",
            AsyncMock(return_value=(True, None)),
        ),
        patch("events.live_board._open_shift_event_ids", return_value=set()),
        patch("events.venue_day.event_ids_on_venue_day", return_value={61}),
        patch("events.live_board.Event.objects", _fake_qs([ev])),
        patch(
            "ambassadors.attendance_hours.clock_facts",
            return_value={
                (61, 5): {
                    "first_in": datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
                    "last_out": None,
                    "latest_kind": "clock_in",
                }
            },
        ),
        patch(
            "events.live_board._latest_locations",
            return_value={(61, 5): {"lat": far_coords[0], "lng": far_coords[1]}},
        ),
        patch(
            "events.live_board._first_clock_in_coords",
            return_value={(61, 5): far_coords},
        ),
        patch("events.live_board._last_clock_in_taps", return_value={}),
        patch("events.map_points.event_map_points", return_value={}),
        patch(
            "academy.readiness.certified_ambassador_ids_for_tenant",
            return_value=(set(), set(), False),
        ),
        patch("documents.readiness.compute_ba_shift_readiness", return_value={}),
    ):
        board = asyncio.run(
            LiveBoardQueries().live_shift_board(info, date="2026-10-20")
        )
    assert len(board) == 1
    assert board[0].geofence_mismatch_miles == expected_mismatch
    assert board[0].assigned[0].geofence_mismatch_miles == expected_mismatch

    # 3) Attendance GraphQL field resolver
    fake_att_obj = SimpleNamespace(coordinates=far_coords, event_id=61, event=ev)
    assert (
        asyncio.run(AttendanceGraphQLType.geofence_mismatch_miles(fake_att_obj))
        == expected_mismatch
    )

    # 4) PayrollTimesheetRow flags geofence_mismatch
    with (
        patch(
            "events.payroll._accessible_tenants",
            AsyncMock(return_value=(True, None)),
        ),
        patch("events.payroll.Event.objects", _fake_qs([ev])),
        patch(
            "ambassadors.attendance_hours.clock_facts",
            return_value={
                (61, 5): {
                    "first_in": datetime(2026, 10, 20, 17, 0, tzinfo=dt_tz.utc),
                    "last_out": datetime(2026, 10, 20, 21, 0, tzinfo=dt_tz.utc),
                    "latest_kind": "clock_out",
                }
            },
        ),
        patch("ambassadors.attendance_hours.rate_map", return_value={(61, 5): 25.0}),
        patch(
            "ambassadors.models.Attendance.objects",
            _fake_qs([(61, 5, far_coords)]),
        ),
        patch("events.payroll.compute_payroll_extras", return_value={}),
        patch("events.models.PayrollApproval.objects", _fake_qs([])),
    ):
        sheet = asyncio.run(
            PayrollQueries().payroll_timesheet(
                info, start_date="2026-10-01", end_date="2026-10-31"
            )
        )
    assert len(sheet.rows) == 1
    assert sheet.rows[0].geofence_mismatch_miles == expected_mismatch
    assert "geofence_mismatch" in sheet.rows[0].flags


# ===========================================================================
# 4. Feature 3: Bulk Reschedule & Recurring Shift Series
# ===========================================================================


def test_bulk_reschedule_validation_guards():
    user = SimpleNamespace(id=1)

    with pytest.raises(RescheduleError, match="at least one"):
        bulk_reschedule_events_sync([], delta_days=7, user=user, is_admin=True)

    with pytest.raises(RescheduleError, match="50 events"):
        bulk_reschedule_events_sync(
            [str(i) for i in range(51)], delta_days=7, user=user, is_admin=True
        )

    with pytest.raises(RescheduleError, match="not both"):
        bulk_reschedule_events_sync(
            ["ev-1"], delta_days=7, target_date="2026-12-01", user=user, is_admin=True
        )

    with pytest.raises(RescheduleError, match="non-zero"):
        bulk_reschedule_events_sync(["ev-1"], delta_days=0, user=user, is_admin=True)

    with pytest.raises(RescheduleError, match="between -180 and 365"):
        bulk_reschedule_events_sync(["ev-1"], delta_days=400, user=user, is_admin=True)

    with pytest.raises(RescheduleError, match="between -180 and 365"):
        bulk_reschedule_events_sync(["ev-1"], delta_days=-200, user=user, is_admin=True)

    with pytest.raises(RescheduleError, match="either deltaDays or targetDate"):
        bulk_reschedule_events_sync(["ev-1"], user=user, is_admin=True)


def test_bulk_reschedule_mixed_batch_sends_one_consolidated_email_for_client():
    brand = SimpleNamespace(id=10, name="Feel Free")
    other_brand = SimpleNamespace(id=20, name="Secret Other Brand")
    client_user = SimpleNamespace(
        id=5, email="lee@brand.test", get_full_name=lambda: "Lee K"
    )

    ev1 = SimpleNamespace(
        id=1,
        uuid="ev-uuid-1",
        name="Whole Foods #1",
        tenant_id=10,
        tenant=brand,
        start_time=datetime(2026, 10, 20, 10, 0, tzinfo=LA),
        end_time=datetime(2026, 10, 20, 14, 0, tzinfo=LA),
        date=datetime(2026, 10, 20, 0, 0, tzinfo=LA),
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
    )
    ev2 = SimpleNamespace(
        id=2,
        uuid="ev-uuid-2",
        name="Whole Foods #2",
        tenant_id=10,
        tenant=brand,
        start_time=datetime(2026, 10, 21, 12, 0, tzinfo=LA),
        end_time=datetime(2026, 10, 21, 16, 0, tzinfo=LA),
        date=datetime(2026, 10, 21, 0, 0, tzinfo=LA),
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
    )
    ev_locked = SimpleNamespace(
        id=3,
        uuid="ev-uuid-3",
        name="Already Clocked In",
        tenant_id=10,
        tenant=brand,
        start_time=datetime(2026, 10, 22, 10, 0, tzinfo=LA),
        end_time=datetime(2026, 10, 22, 14, 0, tzinfo=LA),
        date=datetime(2026, 10, 22, 0, 0, tzinfo=LA),
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
    )
    ev_other_tenant = SimpleNamespace(
        id=4,
        uuid="ev-uuid-4",
        name="Top Secret Competitor Demo",
        tenant_id=20,
        tenant=other_brand,
        start_time=datetime(2026, 10, 22, 10, 0, tzinfo=LA),
        end_time=datetime(2026, 10, 22, 14, 0, tzinfo=LA),
        date=datetime(2026, 10, 22, 0, 0, tzinfo=LA),
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
    )

    by_id = {
        "ev-uuid-1": ev1,
        "ev-uuid-2": ev2,
        "ev-uuid-3": ev_locked,
        "ev-uuid-4": ev_other_tenant,
    }
    reschedule_calls: list[dict] = []

    def _fake_reschedule(**kwargs):
        reschedule_calls.append(kwargs)
        assert kwargs["send_email"] is False
        if kwargs["event_id"] == 3:
            raise RescheduleError("An ambassador has already clocked in.")
        ev = ev1 if kwargs["event_id"] == 1 else ev2
        day = date.fromisoformat(kwargs["date"])
        return RescheduleOutcome(
            event=ev,
            request=None,
            zone=LA,
            old_start=ev.start_time,
            old_end=ev.end_time,
            new_start=datetime.combine(day, ev.start_time.time(), tzinfo=LA),
            new_end=datetime.combine(day, ev.end_time.time(), tzinfo=LA),
            booked_count=1,
            request_moved=True,
        )

    with (
        patch("events.client_reschedule.load_event", side_effect=lambda x: by_id.get(x)),
        patch("events.client_reschedule._is_ambassador", return_value=False),
        patch(
            "events.client_reschedule._is_member",
            side_effect=lambda _u, tid: tid == 10,
        ),
        patch("events.client_reschedule.zone_for", return_value=LA),
        patch(
            "events.client_reschedule.reschedule_event_sync",
            side_effect=_fake_reschedule,
        ),
        patch(
            "events.client_reschedule.notify_admins_of_bulk_client_reschedule",
            return_value=True,
        ) as mock_bulk_email,
    ):
        res = bulk_reschedule_events_sync(
            ["ev-uuid-1", "ev-uuid-2", "ev-uuid-3", "ev-uuid-4", "missing-id"],
            delta_days=7,
            reason="Store promo shifted a week",
            user=client_user,
            is_admin=False,
        )

    assert res.moved_count == 2
    assert res.moved_event_ids == ["ev-uuid-1", "ev-uuid-2"]
    assert res.skipped_count == 3
    assert res.notified_tenants == 1
    assert mock_bulk_email.call_count == 1
    assert len(mock_bulk_email.call_args.kwargs["outcomes"]) == 2
    assert mock_bulk_email.call_args.kwargs["reason"] == "Store promo shifted a week"

    # Cross-tenant event title MUST NOT leak into skipped_reasons
    joined_skips = " | ".join(res.skipped_reasons)
    assert "Top Secret Competitor Demo" not in joined_skips
    assert "ev-uuid-4: Event not found." in res.skipped_reasons
    assert "Already Clocked In: An ambassador has already clocked in." in res.skipped_reasons

    # Shifted dates preserved original venue-local days + 7
    assert reschedule_calls[0]["date"] == "2026-10-27"
    assert reschedule_calls[1]["date"] == "2026-10-28"

    # GraphQL wrapper returns clean response
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=client_user))
    )
    with (
        patch(
            "events.mutations.EventMutationService.get_user",
            AsyncMock(return_value=client_user),
        ),
        patch(
            "utils.graphql.permissions.resolve_request_user_access",
            AsyncMock(return_value=("client", False, False, "lee@brand.test")),
        ),
        patch(
            "events.client_reschedule.bulk_reschedule_events_sync",
            return_value=res,
        ),
    ):
        gql_res = asyncio.run(
            EventMutations().bulk_reschedule_events(
                info,
                BulkRescheduleEventsInput(
                    event_ids=[strawberry.ID("ev-uuid-1")],
                    delta_days=7,
                    reason="Store promo shifted a week",
                ),
            )
        )
    assert gql_res.success is True
    assert gql_res.moved_count == 2
    assert gql_res.skipped_count == 3
    assert "Ignite has been notified." in gql_res.message


def test_create_recurring_request_series_respects_dst_and_materializes_events():
    """Weekly series crossing Nov 1, 2026 DST fall-back keeps 10:00 AM–2:00 PM local wall-clock."""
    admin = SimpleNamespace(id=1, email="ops@igniteproductions.co")
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=admin))
    )

    # Sunday Oct 25, 2026 is PDT (UTC-7); Nov 1 & Nov 8 cross into PST (UTC-8).
    src_start = datetime(2026, 10, 25, 10, 0, tzinfo=LA)
    src_end = datetime(2026, 10, 25, 14, 0, tzinfo=LA)
    source = SimpleNamespace(
        id=500,
        pk=500,
        uuid="src-req-uuid-500",
        deleted_at=None,
        name="Feel Free Weekly Demo",
        date=datetime(2026, 10, 25, 0, 0, tzinfo=LA),
        start_time=src_start,
        end_time=src_end,
        address="525 N Lamar, Austin, TX",
        notes="Bring ice",
        store_number="104",
        ba_count=1,
        coordinates=[30.2672, -97.7431],
        client_name="FF",
        client_email="ff@brand.test",
        distributor_name="Dist",
        distributor_email="d@dist.test",
        retailer_name="Whole Foods",
        retailer_address="525 N Lamar",
        retailer_store_contact="Mgr",
        store_manager_name="Mgr",
        store_manager_phone="5125550100",
        timezone_id=1,
        timezone=_make_tz("America/Los_Angeles"),
        client=None,
        distributor=None,
        retailer=None,
        request_type=SimpleNamespace(id=2),
        tenant_id=10,
        tenant=SimpleNamespace(id=10, name="Feel Free"),
        billing_entity=None,
        rmm_asigned=None,
        location=None,
        state=None,
        status=SimpleNamespace(slug="approved"),
        created_by=admin,
        approved_by=admin,
        requestor_email="ff@brand.test",
    )

    saved_clones: list[SimpleNamespace] = []

    class _FakeRequest:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)
            self.id = 500 + len(saved_clones) + 1
            self.uuid = f"clone-uuid-{len(saved_clones) + 1}"

        def save(self):
            saved_clones.append(self)

    fake_req_mgr = _fake_qs([source])
    _FakeRequest.objects = fake_req_mgr

    materialize_mock = AsyncMock(return_value=SimpleNamespace(id=999))
    rm = RequestMutations()

    # Validation checks first
    bad_cadence = asyncio.run(
        rm.create_recurring_request_series(
            info,
            CreateRecurringRequestSeriesInput(
                source_request_id=strawberry.ID("500"),
                cadence="daily",
                occurrences=4,
            ),
        )
    )
    assert bad_cadence.success is False
    assert "weekly" in bad_cadence.message.lower()

    bad_occ = asyncio.run(
        rm.create_recurring_request_series(
            info,
            CreateRecurringRequestSeriesInput(
                source_request_id=strawberry.ID("500"),
                cadence="weekly",
                occurrences=13,
            ),
        )
    )
    assert bad_occ.success is False
    assert "2 and 12" in bad_occ.message

    with (
        patch(
            "events.mutations.EventMutationService.get_user",
            AsyncMock(return_value=admin),
        ),
        patch("events.client_reschedule.load_request", return_value=source),
        patch(
            "events.mutations._bulk_clone_refusal",
            AsyncMock(return_value=None),
        ),
        patch(
            "events.distributor_scope.is_distributor_scoped_user",
            return_value=False,
        ),
        patch("events.client_reschedule.zone_for", return_value=LA),
        patch("events.mutations.transaction.atomic", side_effect=_mock_atomic),
        patch("events.mutations._localize_model_times_to_own_tz"),
        patch("events.models.Request", _FakeRequest),
        patch("events.models.RequestActivityLog.objects", MagicMock()),
        patch(
            "events.mutations._materialize_approved_event_for_request",
            materialize_mock,
        ),
    ):
        res = asyncio.run(
            rm.create_recurring_request_series(
                info,
                CreateRecurringRequestSeriesInput(
                    source_request_id=strawberry.ID("src-req-uuid-500"),
                    cadence="weekly",
                    occurrences=4,
                ),
            )
        )

    assert res.success is True, res.message
    assert res.created_count == 3
    assert res.created_dates == ["2026-11-01", "2026-11-08", "2026-11-15"]
    assert len(res.created_request_uuids) == 3
    assert materialize_mock.await_count == 3

    # DST check: every occurrence stays at 10:00 AM - 2:00 PM America/Los_Angeles
    for clone in saved_clones:
        loc_s = clone.start_time.astimezone(LA)
        loc_e = clone.end_time.astimezone(LA)
        assert (loc_s.hour, loc_s.minute) == (10, 0)
        assert (loc_e.hour, loc_e.minute) == (14, 0)
    # Nov 8 is PST (UTC-8 -> 18:00 UTC), whereas Oct 25 was PDT (UTC-7 -> 17:00 UTC)
    assert saved_clones[1].start_time.astimezone(dt_tz.utc).hour == 18


# ===========================================================================
# 5. PostgreSQL CI Integration Tests (skipped under local SQLite-in-memory)
# ===========================================================================

if not _IS_SQLITE:
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase
    from events import models as em
    from events.live_board import _ops_today

    @pytest.mark.django_db(transaction=True)
    class TestPostgresConflictsGeofenceBulkReschedule(AmbassadorsGraphQLTestCase):
        """Real-ORM PostgreSQL integration tests for CI."""

        def test_postgres_cross_tenant_conflict_and_bulk_reschedule_and_recurring(
            self, monkeypatch
        ):
            roles = self.setup_default_roles()
            sys_user = self.get_system_user()
            sent_emails = []
            monkeypatch.setattr(
                "utils.mailer.Mailer.send_now",
                lambda mailer: sent_emails.append(mailer.envelope()),
            )
            monkeypatch.setattr(
                "events.mutations._get_request_cc_emails",
                lambda exclude_email=None, tenant=None: ["ops@igniteproductions.co"],
            )

            brand_a = self.create_tenant(name="Brand Alpha")
            brand_b = self.create_tenant(name="Brand Beta")
            pacific = em.TimeZone.objects.create(
                name="Pacific", code="PST", offset=-480
            )
            ev_status_a = self.create_event_status("Approved", brand_a, slug="approved")
            req_status_a = self.create_request_status("Approved", brand_a, slug="approved")
            req_type_a = self.create_request_type(name="Demo", tenant=brand_a)

            ba_user = self.create_user(
                username="conflict-ba",
                email="conflict-ba@real.io",
                role=roles["ambassador"],
            )
            ba = self.create_ambassador(user=ba_user, phone="(512) 555-0188")
            self.create_tenanted_user(ba_user, brand_a)
            self.create_tenanted_user(ba_user, brand_b)

            client_a = self.create_user(
                username="client-a",
                email="client-a@brand.io",
                role=roles["client"],
            )
            self.create_tenanted_user(client_a, brand_a)

            base_day = _ops_today() + timedelta(days=10)
            s1 = datetime.combine(base_day, time(10, 0), tzinfo=LA)
            e1 = datetime.combine(base_day, time(14, 0), tzinfo=LA)

            ev_a = self.create_event(
                name="Alpha Store",
                tenant=brand_a,
                address="100 Main St",
                status=ev_status_a,
                timezone=pacific,
                coordinates=[30.2672, -97.7431],
                date=datetime.combine(base_day, time(0, 0), tzinfo=LA),
                start_time=s1,
                end_time=e1,
            )
            ev_b = self.create_event(
                name="Beta Overlapping Store",
                tenant=brand_b,
                address="200 Elm St",
                timezone=pacific,
                coordinates=[30.2672, -97.7431],
                date=datetime.combine(base_day, time(0, 0), tzinfo=LA),
                start_time=datetime.combine(base_day, time(12, 0), tzinfo=LA),
                end_time=datetime.combine(base_day, time(16, 0), tzinfo=LA),
            )
            AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev_b,
                tenant=brand_b,
                is_approved=True,
                created_by=sys_user,
            )

            # 1) Cross-tenant conflict detected
            conflicts = find_ba_shift_conflicts(
                [ba.id], s1, e1, exclude_event_id=ev_a.id
            )
            assert ba.id in conflicts
            assert conflicts[ba.id].has_time_conflict is True
            assert conflicts[ba.id].conflicting_event_id == ev_b.id

            # 2) Bulk reschedule moves 2 Brand Alpha events and sends ONE consolidated email
            ev_a2 = self.create_event(
                name="Alpha Store 2",
                tenant=brand_a,
                address="300 Oak St",
                status=ev_status_a,
                timezone=pacific,
                date=datetime.combine(base_day + timedelta(days=1), time(0, 0), tzinfo=LA),
                start_time=datetime.combine(base_day + timedelta(days=1), time(11, 0), tzinfo=LA),
                end_time=datetime.combine(base_day + timedelta(days=1), time(15, 0), tzinfo=LA),
            )
            bulk_res = bulk_reschedule_events_sync(
                [str(ev_a.uuid), str(ev_a2.uuid)],
                delta_days=7,
                reason="Distributor truck delayed",
                user=client_a,
                is_admin=False,
            )
            assert bulk_res.moved_count == 2
            assert bulk_res.skipped_count == 0
            assert len(sent_emails) == 1
            assert "Alpha Store" in sent_emails[0].html
            assert "Alpha Store 2" in sent_emails[0].html

            # 3) Recurring shift series creates Request + Event occurrences
            location = em.Location.objects.create(
                name="Austin", code="AUS", zip="78701", created_by=sys_user,
            )
            retailer_a = self.create_retailer(
                name="Whole Foods Lamar",
                address="100 Main St",
                store_contact="Mgr",
                location=location,
                tenant=brand_a,
            )
            client_row_a = self.create_client(
                name="Alpha Brand", email="alpha@client.test", tenant=brand_a,
            )
            distributor_a = self.create_distributor(
                name="Alpha Dist",
                email="dist@client.test",
                location=location,
                tenant=brand_a,
            )
            self.create_event_type("Demo", brand_a)
            src_req = self.create_request(
                name="Recurring Demo",
                date=datetime.combine(base_day, time(0, 0), tzinfo=LA),
                start_time=s1,
                end_time=e1,
                address="100 Main St",
                client=client_row_a,
                distributor=distributor_a,
                retailer=retailer_a,
                request_type=req_type_a,
                tenant=brand_a,
                status=req_status_a,
                timezone=pacific,
            )
            admin_user = self.create_user(
                username="ops-admin",
                email="ops-admin@igniteproductions.co",
                role=roles["spark_admin"],
            )
            info = SimpleNamespace(
                context=SimpleNamespace(request=SimpleNamespace(user=admin_user))
            )
            series_res = asyncio.run(
                RequestMutations().create_recurring_request_series(
                    info,
                    CreateRecurringRequestSeriesInput(
                        source_request_id=strawberry.ID(str(src_req.uuid)),
                        cadence="biweekly",
                        occurrences=3,
                    ),
                )
            )
            assert series_res.success is True
            assert series_res.created_count == 2
            assert (
                Event.objects.filter(
                    request__uuid__in=series_res.created_request_uuids
                ).count()
                == 2
            )
