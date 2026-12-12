"""Tests for Wave 13 zero-migration backend features:

1. Feature #5 — BA "My Upcoming Shifts" + 1-tap ``.ics`` & personal live BA
   calendar feed on check-in (``ambassadors/checkin_history.py``,
   ``events/checkin_views.py::public_checkin_my_shifts``).
2. Feature #8 — Cross-brand BA schedule conflict detection & cross-brand weekly
   hours on ``CalendarStaffingWeek`` (``events/calendar_staffing.py``).

Includes:
- Fast SQL-compilation checks (``as_sql()``) for every new ORM query.
- Fast SQLite-safe unit, HTTP view, and GraphQL execution tests (no local Postgres).
- Full ``@pytest.mark.django_db(transaction=True)`` integration test for the
  PostgreSQL CI suite.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings as django_settings
from django.http import HttpRequest
from django.test import RequestFactory, override_settings
from django.urls import URLResolver
from django.urls.resolvers import RoutePattern
from strawberry.relay import to_base64

from ambassadors import checkin_history, checkin_web
from ambassadors.models import AmbassadorEvent, OpenShift
from config.schema_client import schema_clients
from config.schema_spark import schema_spark
from documents.readiness import BaShiftReadiness
from events import checkin_views
from events.calendar_staffing import (
    CROSS_BRAND_TIGHT_TURNAROUND_MIN,
    CalendarBaWeekRow,
    CalendarStaffingShift,
    build_calendar_staffing_week_sync,
    cross_brand_bookings_queryset,
)
from events.models import Event
from jobs.models import Job
from recaps.models import CustomRecap, Recap
from tenants.calendar import urls as calendar_urls
from tenants.calendar.ical import (
    SCOPE_BA,
    verify_calendar_feed_token,
    verify_event_ics_token,
)

_IS_SQLITE = "sqlite3" in str(
    (django_settings.DATABASES.get("default") or {}).get("ENGINE", "")
)
_REQUIRES_POSTGRES = pytest.mark.skipif(
    _IS_SQLITE,
    reason="Full migration DB tests require PostgreSQL (ArrayField default=list).",
)


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests(request):
    """Avoid forcing full migrations on SQLite for fast unit & SQL-compilation tests."""
    if not _IS_SQLITE and request.node.get_closest_marker("django_db"):
        request.getfixturevalue("db")


@pytest.fixture(scope="session", autouse=True)
def _apply_migrations_for_reused_db(request):
    if _IS_SQLITE:
        return
    request.getfixturevalue("django_db_setup")
    blocker = request.getfixturevalue("django_db_blocker")
    from django.core.management import call_command

    with blocker.unblock():
        call_command("migrate", interactive=False, verbosity=0)


class _FakeQS:
    """Minimal chainable fake QuerySet for SQLite-safe unit tests."""

    def __init__(self, rows: list):
        self._rows = list(rows)

    def filter(self, *args, **kwargs):
        return self

    def exclude(self, *args, **kwargs):
        return self

    def select_related(self, *args, **kwargs):
        return self

    def prefetch_related(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def distinct(self, *args, **kwargs):
        return self

    def only(self, *args, **kwargs):
        return self

    def values_list(self, *fields, flat: bool = False):
        if flat and len(fields) == 1:
            fname = fields[0]
            out = [
                getattr(r, fname) if hasattr(r, fname) else r for r in self._rows
            ]
            return _FakeQS(out)
        if fields and self._rows and not isinstance(self._rows[0], tuple):
            out = [tuple(getattr(r, f) for f in fields) for r in self._rows]
            return _FakeQS(out)
        return _FakeQS(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def __getitem__(self, item):
        return self._rows[item]

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)


def _make_graphql_context(user):
    from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError

    req = HttpRequest()
    req.user = user
    setattr(req, USER_OR_ERROR_KEY, UserOrError(user=user, error=None))
    return SimpleNamespace(request=req)


def _admin_user():
    return SimpleNamespace(
        pk=1,
        id=1,
        is_authenticated=True,
        is_staff=True,
        is_superuser=False,
        email="kyle@igniteproductions.co",
    )


def _client_user():
    return SimpleNamespace(
        pk=2,
        id=2,
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
        email="viewer@brand.co",
    )


async def _fake_resolve_access(user, *, request=None):
    if getattr(user, "is_staff", False):
        return ("spark-admin", True, False, user.email)
    return ("client", False, False, getattr(user, "email", ""))


# ---------------------------------------------------------------------------
# 1. SQL compilation checks (catch FieldError / bad ORM paths locally)
# ---------------------------------------------------------------------------


def test_wave13_orm_queries_compile_cleanly():
    today = dt.date(2026, 12, 10)
    querysets = [
        checkin_history.upcoming_bookings_queryset(
            ambassador=1,
            tenant=2,
            today=today,
            upcoming_days=60,
        ),
        cross_brand_bookings_queryset(
            ambassador_ids=[10, 20],
            tenant_pk=5,
            buf_lo=dt.date(2026, 12, 6),
            buf_hi=dt.date(2026, 12, 14),
        ),
    ]
    for qs in querysets:
        sql, params = qs.query.get_compiler("default").as_sql()
        assert isinstance(sql, str) and "SELECT" in sql.upper()
        assert isinstance(params, tuple)


# ---------------------------------------------------------------------------
# 2. Feature #5: BA "My Upcoming Shifts" + 1-tap .ics & personal BA feed
# ---------------------------------------------------------------------------


def _make_event(
    *,
    eid: int,
    tenant_id: int = 10,
    name: str = "Whole Foods Austin",
    address: str = "525 N Lamar Blvd, Austin, TX 78703",
    start_time: dt.datetime | None = None,
    end_time: dt.datetime | None = None,
    date_val: dt.datetime | None = None,
    walkup_code: str | None = None,
    walkup_code_expires_at: dt.datetime | None = None,
    status_slug: str = "approved",
    request_obj=None,
    retailer_name: str | None = None,
    tz_row=None,
    co_activation_host_id: int | None = None,
):
    return SimpleNamespace(
        id=eid,
        uuid=uuid.UUID(f"00000000-0000-0000-0000-{eid:012d}"),
        tenant_id=tenant_id,
        name=name,
        address=address,
        start_time=start_time,
        end_time=end_time,
        new_end_time=None,
        date=date_val or start_time,
        walkup_code=walkup_code,
        walkup_code_expires_at=walkup_code_expires_at,
        status=SimpleNamespace(slug=status_slug) if status_slug else None,
        request_id=getattr(request_obj, "id", None) if request_obj else None,
        request=request_obj,
        retailer_id=1 if retailer_name else None,
        retailer=SimpleNamespace(name=retailer_name) if retailer_name else None,
        location=None,
        state=None,
        timezone_id=getattr(tz_row, "id", None) if tz_row else None,
        timezone=tz_row,
        co_activation_host_id=co_activation_host_id,
    )


@override_settings(PUBLIC_API_BASE_URL="https://api.igniteproductions.co")
def test_shift_history_returns_upcoming_shifts_ics_and_personal_ba_feed():
    utc = dt.timezone.utc
    now_dt = dt.datetime(2026, 12, 10, 15, 0, tzinfo=utc)  # Thu 9:00 AM CST
    today = dt.date(2026, 12, 10)
    chi_tz = SimpleNamespace(id=2, name="America/Chicago", code="CST", offset=-6)

    tenant = SimpleNamespace(id=10, slug="liquid-death", name="Liquid Death")
    amb = SimpleNamespace(
        id=42,
        user_id=777,
        user=SimpleNamespace(pk=777, is_active=True),
    )

    # 1) Valid upcoming shift in 5 days (confirmed, active walkup_code)
    ev_future_later = _make_event(
        eid=201,
        name="Total Wine Dallas",
        address="9350 N Central Expy, Dallas, TX 75231",
        start_time=dt.datetime(2026, 12, 15, 18, 0, tzinfo=utc),  # 12:00 CST
        end_time=dt.datetime(2026, 12, 15, 22, 0, tzinfo=utc),  # 16:00 CST
        walkup_code="TW201",
        walkup_code_expires_at=now_dt + dt.timedelta(days=10),
        tz_row=chi_tz,
    )
    # 2) Valid upcoming shift TODAY (assigned, expired walkup_code -> None)
    ev_today = _make_event(
        eid=202,
        name="",
        retailer_name="H-E-B Mueller",
        address="1801 E 51st St, Austin, TX 78723",
        start_time=dt.datetime(2026, 12, 10, 20, 0, tzinfo=utc),  # 14:00 CST
        end_time=dt.datetime(2026, 12, 10, 23, 0, tzinfo=utc),  # 17:00 CST
        walkup_code="OLD202",
        walkup_code_expires_at=now_dt - dt.timedelta(hours=1),
        tz_row=chi_tz,
    )
    # 3) Excluded: past shift (yesterday)
    ev_past = _make_event(
        eid=203,
        name="Yesterday Store",
        start_time=dt.datetime(2026, 12, 9, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 9, 21, 0, tzinfo=utc),
        tz_row=chi_tz,
    )
    # 4) Excluded: cancelled event
    ev_cancelled = _make_event(
        eid=204,
        name="Cancelled Store",
        start_time=dt.datetime(2026, 12, 12, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 12, 21, 0, tzinfo=utc),
        status_slug="cancelled",
        tz_row=chi_tz,
    )
    # 5) Excluded: declined request
    ev_declined_req = _make_event(
        eid=205,
        name="Declined Req Store",
        start_time=dt.datetime(2026, 12, 12, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 12, 21, 0, tzinfo=utc),
        request_obj=SimpleNamespace(
            id=55,
            deleted_at=None,
            status=SimpleNamespace(slug="declined"),
            retailer=None,
            retailer_name=None,
            start_time=None,
            end_time=None,
        ),
        tz_row=chi_tz,
    )
    # 6) Excluded: archived event
    ev_archived = _make_event(
        eid=206,
        name="Archived Store",
        start_time=dt.datetime(2026, 12, 13, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 13, 21, 0, tzinfo=utc),
        status_slug="archived",
        tz_row=chi_tz,
    )
    # 7) Excluded: unapproved assignment
    ev_unapproved = _make_event(
        eid=207,
        name="Pending Assignment Store",
        start_time=dt.datetime(2026, 12, 13, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 13, 21, 0, tzinfo=utc),
        tz_row=chi_tz,
    )
    # 8) Excluded: today's shift already has a filed recap
    ev_recap_filed = _make_event(
        eid=208,
        name="Already Filed Today",
        start_time=dt.datetime(2026, 12, 10, 16, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 10, 19, 0, tzinfo=utc),
        tz_row=chi_tz,
    )
    # 9) Excluded: today's shift already clocked out
    ev_clocked_out = _make_event(
        eid=209,
        name="Already Clocked Out",
        start_time=dt.datetime(2026, 12, 10, 14, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 10, 17, 0, tzinfo=utc),
        tz_row=chi_tz,
    )
    # 10) Excluded: beyond 60-day window
    ev_too_far = _make_event(
        eid=210,
        name="Way Future Store",
        start_time=dt.datetime(2027, 3, 1, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2027, 3, 1, 21, 0, tzinfo=utc),
        tz_row=chi_tz,
    )
    # 11) Excluded: another tenant
    ev_other_brand = _make_event(
        eid=211,
        tenant_id=99,
        name="Other Brand Store",
        start_time=dt.datetime(2026, 12, 11, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 11, 21, 0, tzinfo=utc),
        tz_row=chi_tz,
    )

    upcoming_rows = [
        # Intentionally out of order to verify soonest-first sorting!
        SimpleNamespace(
            event_id=201,
            event=ev_future_later,
            is_approved=True,
            confirmed_at=now_dt - dt.timedelta(days=1),
        ),
        SimpleNamespace(
            event_id=202,
            event=ev_today,
            is_approved=True,
            confirmed_at=None,
        ),
        SimpleNamespace(event_id=203, event=ev_past, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=204, event=ev_cancelled, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=205, event=ev_declined_req, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=206, event=ev_archived, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=207, event=ev_unapproved, is_approved=False, confirmed_at=None),
        SimpleNamespace(event_id=208, event=ev_recap_filed, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=209, event=ev_clocked_out, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=210, event=ev_too_far, is_approved=True, confirmed_at=None),
        SimpleNamespace(event_id=211, event=ev_other_brand, is_approved=True, confirmed_at=None),
    ]

    mock_dismissed = MagicMock()
    mock_dismissed.covers.return_value = False
    fake_facts = {
        (209, 42): {
            "first_in": now_dt - dt.timedelta(hours=3),
            "last_out": now_dt - dt.timedelta(minutes=30),
            "latest_kind": "clock_out",
        }
    }

    with (
        patch("ambassadors.checkin_history.dj_tz.now", return_value=now_dt),
        patch("ambassadors.checkin_history.dj_tz.localdate", return_value=today),
        patch("ambassadors.models.AmbassadorEvent.objects.filter", return_value=_FakeQS([])),
        patch(
            "ambassadors.checkin_history.upcoming_bookings_queryset",
            return_value=_FakeQS(upcoming_rows),
        ),
        patch("recaps.dismissals.DismissedLookup", return_value=mock_dismissed),
        patch("ambassadors.attendance_hours.clock_facts", return_value=fake_facts),
        patch.object(CustomRecap.objects, "filter", return_value=_FakeQS([208])),
        patch.object(Recap.objects, "filter", return_value=_FakeQS([])),
        patch("events.models.PayrollApproval.objects.filter", return_value=[]),
        patch.object(checkin_web, "is_unbranded_photos_only_checkin", return_value=False),
        patch("tenants.calendar.ical.get_user_ical_token_version", return_value=3),
    ):
        out = checkin_history.shift_history_for(ambassador=amb, tenant=tenant)

    # Backwards-compatible keys remain intact (even when shifts is empty!).
    assert out["shifts"] == []
    assert out["totalHours"] == 0.0
    assert out["windowDays"] == 60

    # Strictly 2 valid upcoming shifts, ordered soonest-first: today (202), then Dec 15 (201).
    upcoming = out["upcomingShifts"]
    assert len(upcoming) == 2

    first, second = upcoming
    assert first["eventUuid"] == str(ev_today.uuid)
    assert first["eventCode"] is None  # expired walkup_code dropped
    assert first["date"] == "2026-12-10"
    assert first["startTime"] == "2026-12-10T14:00:00-06:00"
    assert first["endTime"] == "2026-12-10T17:00:00-06:00"
    assert first["venueName"] == "H-E-B Mueller"  # retailer fallback when ev.name blank
    assert first["address"] == "1801 E 51st St, Austin, TX 78723"
    assert first["city"] == "Austin"
    assert first["state"] == "TX"
    assert first["status"] == "assigned"
    assert first["icsDownloadUrl"].startswith(
        "https://api.igniteproductions.co/api/public/calendar/event/"
    )
    assert first["icsDownloadUrl"].endswith(".ics")
    tok1 = first["icsDownloadUrl"].rsplit("/", 1)[-1].removesuffix(".ics")
    assert verify_event_ics_token(tok1) == 202

    assert second["eventUuid"] == str(ev_future_later.uuid)
    assert second["eventCode"] == "TW201"
    assert second["date"] == "2026-12-15"
    assert second["startTime"] == "2026-12-15T12:00:00-06:00"
    assert second["endTime"] == "2026-12-15T16:00:00-06:00"
    assert second["venueName"] == "Total Wine Dallas"
    assert second["city"] == "Dallas"
    assert second["state"] == "TX"
    assert second["status"] == "confirmed"
    tok2 = second["icsDownloadUrl"].rsplit("/", 1)[-1].removesuffix(".ics")
    assert verify_event_ics_token(tok2) == 201

    # Personal live BA calendar feed URLs match mounted Django route & token payload.
    feed = out["calendarFeed"]
    assert feed is not None
    assert set(feed.keys()) == {"icsUrl", "webcalUrl", "googleCalendarUrl"}
    assert feed["icsUrl"].startswith(
        "https://api.igniteproductions.co/api/public/calendar/feed/"
    )
    assert feed["icsUrl"].endswith(".ics")
    assert feed["webcalUrl"] == "webcal://" + feed["icsUrl"].removeprefix("https://")
    assert feed["googleCalendarUrl"].startswith(
        "https://calendar.google.com/calendar/r?cid=webcal%3A%2F%2F"
    )

    # Token verifies cleanly as SCOPE_BA with the user's rotated version=3!
    feed_tok = feed["icsUrl"].rsplit("/", 1)[-1].removesuffix(".ics")
    assert verify_calendar_feed_token(feed_tok) == {
        "user_id": 777,
        "scope": SCOPE_BA,
        "tenant_id": None,
        "version": 3,
    }
    # And the path resolves on Django's mounted calendar URL table!
    resolver = URLResolver(RoutePattern("api/public/"), calendar_urls.urlpatterns)
    feed_path = feed["icsUrl"].removeprefix("https://api.igniteproductions.co/")
    match = resolver.resolve(feed_path)
    assert match.url_name == "public-calendar-feed-ics"

    # Privacy invariant: strictly rate-free / no dollar amounts or PII leaked.
    flat = repr(out).lower()
    for banned in ("rate", "pay'", "estimated", "amount", "email", "phone"):
        assert banned not in flat


def test_shift_history_calendar_feed_none_when_user_id_missing_or_signing_fails():
    tenant = SimpleNamespace(id=10, slug="acme")
    amb_no_user = SimpleNamespace(id=42, user_id=None)
    amb_with_user = SimpleNamespace(id=43, user_id=888)

    with (
        patch("ambassadors.models.AmbassadorEvent.objects.filter", return_value=_FakeQS([])),
        patch("ambassadors.checkin_history.upcoming_bookings_queryset", return_value=_FakeQS([])),
    ):
        out_missing = checkin_history.shift_history_for(
            ambassador=amb_no_user, tenant=tenant
        )
        assert out_missing["upcomingShifts"] == []
        assert out_missing["calendarFeed"] is None

        # When signing fails, gracefully returns calendarFeed=None instead of raising.
        with (
            patch("tenants.calendar.ical.get_user_ical_token_version", return_value=1),
            patch(
                "tenants.calendar.ical.make_calendar_feed_token",
                side_effect=RuntimeError("signer boom"),
            ),
        ):
            out_fail = checkin_history.shift_history_for(
                ambassador=amb_with_user, tenant=tenant
            )
            assert out_fail["calendarFeed"] is None


@override_settings(PUBLIC_API_BASE_URL="https://api.igniteproductions.co")
def test_public_checkin_my_shifts_view_offthread_and_returns_upcoming_and_feed():
    # Hypercorn safety: public_checkin_my_shifts must stay @_offthread_view wrapped.
    assert inspect.iscoroutinefunction(checkin_views.public_checkin_my_shifts)

    rf = RequestFactory()
    req = rf.post(
        "/api/public/checkin/LD-DEMO/my-shifts",
        data=json.dumps({"session": "valid-tok"}),
        content_type="application/json",
    )
    fake_tenant = SimpleNamespace(id=10, name="Liquid Death")
    fake_event = SimpleNamespace(id=50, tenant=fake_tenant)
    fake_amb = SimpleNamespace(id=42, user_id=777)
    fake_payload = {
        "shifts": [],
        "totalHours": 0.0,
        "windowDays": 60,
        "upcomingShifts": [
            {
                "eventUuid": "00000000-0000-0000-0000-000000000201",
                "eventCode": "TW201",
                "date": "2026-12-15",
                "startTime": "2026-12-15T12:00:00-06:00",
                "endTime": "2026-12-15T16:00:00-06:00",
                "venueName": "Total Wine Dallas",
                "address": "9350 N Central Expy, Dallas, TX 75231",
                "city": "Dallas",
                "state": "TX",
                "status": "confirmed",
                "icsDownloadUrl": "https://api.igniteproductions.co/api/public/calendar/event/tok.ics",
            }
        ],
        "calendarFeed": {
            "icsUrl": "https://api.igniteproductions.co/api/public/calendar/feed/ftok.ics",
            "webcalUrl": "webcal://api.igniteproductions.co/api/public/calendar/feed/ftok.ics",
            "googleCalendarUrl": "https://calendar.google.com/calendar/r?cid=webcal%3A%2F%2Fapi.igniteproductions.co%2Fapi%2Fpublic%2Fcalendar%2Ffeed%2Fftok.ics",
        },
    }

    with (
        patch("events.checkin_views._over_limit", return_value=False),
        patch(
            "events.checkin_views._load_session",
            return_value=((fake_event, fake_amb), None),
        ),
        patch(
            "ambassadors.checkin_history.shift_history_for",
            return_value=fake_payload,
        ) as hist_mock,
    ):
        resp = asyncio.run(checkin_views.public_checkin_my_shifts(req, "LD-DEMO"))

    assert resp.status_code == 200
    body = json.loads(resp.content.decode("utf-8"))
    assert len(body["upcomingShifts"]) == 1
    assert body["upcomingShifts"][0]["eventCode"] == "TW201"
    assert body["calendarFeed"]["icsUrl"].endswith(".ics")
    assert hist_mock.call_args.kwargs["request"] is req


# ---------------------------------------------------------------------------
# 3. Feature #8: Cross-Brand BA Schedule Conflict Detection on CalendarStaffingWeek
# ---------------------------------------------------------------------------


def test_calendar_staffing_dataclasses_default_cross_brand_fields_safely():
    # Existing callers constructing these dataclasses without the new fields must still work!
    shift = CalendarStaffingShift(
        event_id=to_base64("EventType", 1),
        event_uuid="00000000-0000-0000-0000-000000000001",
        event_name="Demo",
        brand_name="Brand A",
    )
    assert shift.cross_brand_conflict_count == 0
    assert shift.cross_brand_conflict_summary is None

    row = CalendarBaWeekRow(
        ambassador_id=to_base64("AmbassadorType", 1),
        ambassador_uuid="00000000-0000-0000-0000-000000000010",
        name="Alex Rivera",
    )
    assert row.cross_brand_conflict_count == 0
    assert row.cross_brand_conflict_summary is None
    assert row.cross_brand_weekly_hours == 0.0


def test_calendar_staffing_week_detects_cross_brand_overlap_tight_turnaround_and_hours():
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 10, 15, 0, tzinfo=utc)  # Thu 7:00 AM PT
    start_day = dt.date(2026, 12, 7)
    end_day = dt.date(2026, 12, 13)
    la_tz = SimpleNamespace(id=1, name="America/Los_Angeles", code="PST", offset=-8)
    tenant_a = SimpleNamespace(id=10, name="Liquid Death")
    tenant_b = SimpleNamespace(id=20, name="Torch")

    # Tenant A shifts in the week:
    # - Ev 1001 (Thu Dec 10, 10:00–14:00 PT = 18:00–22:00 UTC): BA 501 (will OVERLAP Brand B 12:00–16:00 PT)
    ev_overlap = SimpleNamespace(
        id=1001,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001001"),
        name="Whole Foods LA",
        tenant_id=10,
        tenant=tenant_a,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=None,
        retailer=None,
        request_id=None,
        request=None,
        start_time=dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 10, 22, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc),
    )
    # - Ev 1002 (Fri Dec 11, 10:00–13:00 PT = 18:00–21:00 UTC): BA 501 (15m TIGHT TURNAROUND before Brand B 13:15–17:15 PT)
    ev_tight = SimpleNamespace(
        id=1002,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001002"),
        name="Erewhon Venice",
        tenant_id=10,
        tenant=tenant_a,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=None,
        retailer=None,
        request_id=None,
        request=None,
        start_time=dt.datetime(2026, 12, 11, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 11, 21, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 11, 18, 0, tzinfo=utc),
    )
    # - Ev 1003 (Sat Dec 12, 10:00–13:00 PT = 18:00–21:00 UTC): BA 502 (Brand B shift starts at 13:30 PT -> EXACTLY 30m gap -> NOT tight!)
    ev_clean_gap = SimpleNamespace(
        id=1003,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001003"),
        name="Target Santa Monica",
        tenant_id=10,
        tenant=tenant_a,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=None,
        retailer=None,
        request_id=None,
        request=None,
        start_time=dt.datetime(2026, 12, 12, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 12, 21, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 12, 18, 0, tzinfo=utc),
    )

    ba_501 = SimpleNamespace(
        id=501,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000000501"),
        phone="5125551111",
        user=SimpleNamespace(first_name="Alice", last_name="Overlap", email="alice@ba.test"),
    )
    ba_502 = SimpleNamespace(
        id=502,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000000502"),
        phone="5125552222",
        user=SimpleNamespace(first_name="Ben", last_name="Clean", email="ben@ba.test"),
    )

    ae_rows = [
        SimpleNamespace(id=1, event_id=1001, ambassador_id=501, ambassador=ba_501, confirmed_at=now, confirmation_requested_at=None),
        SimpleNamespace(id=2, event_id=1002, ambassador_id=501, ambassador=ba_501, confirmed_at=now, confirmation_requested_at=None),
        SimpleNamespace(id=3, event_id=1003, ambassador_id=502, ambassador=ba_502, confirmed_at=now, confirmation_requested_at=None),
    ]

    # Cross-brand shifts (Tenant B) returned by the SINGLE batched query:
    # 1) BA 501 Thu Dec 10, 12:00–16:00 PT (4h) -> OVERLAPS ev_overlap (10:00–14:00 PT)!
    cb_overlap_ev = SimpleNamespace(
        id=2001,
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        status=SimpleNamespace(slug="approved"),
        request_id=None,
        request=None,
        co_activation_host_id=None,
        start_time=dt.datetime(2026, 12, 10, 20, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 11, 0, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 10, 20, 0, tzinfo=utc),
    )
    # 2) BA 501 Fri Dec 11, 13:15–17:15 PT (4h) -> 15m TIGHT TURNAROUND after ev_tight (10:00–13:00 PT)!
    cb_tight_ev = SimpleNamespace(
        id=2002,
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        status=SimpleNamespace(slug="approved"),
        request_id=None,
        request=None,
        co_activation_host_id=None,
        start_time=dt.datetime(2026, 12, 11, 21, 15, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 12, 1, 15, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 11, 21, 15, tzinfo=utc),
    )
    # 3) BA 501 Mon Dec 7..Wed Dec 9 long brand-B shift (26h simulated across Wed) so total+cross >= 40h!
    #    Wait: 7h on Brand A + (4h + 4h + 26h) = 41h total (34h cross-brand weekly hours)
    cb_ot_ev = SimpleNamespace(
        id=2003,
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        status=SimpleNamespace(slug="approved"),
        request_id=None,
        request=None,
        co_activation_host_id=None,
        start_time=dt.datetime(2026, 12, 8, 16, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 9, 18, 0, tzinfo=utc),  # 26h
        new_end_time=None,
        date=dt.datetime(2026, 12, 8, 16, 0, tzinfo=utc),
    )
    # 4) BA 501 buffer day BEFORE week (Sun Dec 6, 10:00–14:00 PT) -> MUST NOT count in weekly hours!
    cb_buffer_ev = SimpleNamespace(
        id=2004,
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        status=SimpleNamespace(slug="approved"),
        request_id=None,
        request=None,
        co_activation_host_id=None,
        start_time=dt.datetime(2026, 12, 6, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 6, 22, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 6, 18, 0, tzinfo=utc),
    )
    # 5) BA 501 cancelled other-brand shift -> MUST be ignored!
    cb_cancelled_ev = SimpleNamespace(
        id=2005,
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        status=SimpleNamespace(slug="cancelled"),
        request_id=None,
        request=None,
        co_activation_host_id=None,
        start_time=dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 10, 22, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc),
    )
    # 6) BA 502 Sat Dec 12, 13:30–17:30 PT (4h) -> EXACTLY 30m after ev_clean_gap (10:00–13:00 PT) -> 0 conflicts, 4.0h cross-brand!
    cb_ok_gap_ev = SimpleNamespace(
        id=2006,
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        status=SimpleNamespace(slug="approved"),
        request_id=None,
        request=None,
        co_activation_host_id=None,
        start_time=dt.datetime(2026, 12, 12, 21, 30, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 13, 1, 30, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 12, 21, 30, tzinfo=utc),
    )

    cross_brand_rows = [
        SimpleNamespace(id=50, ambassador_id=501, is_approved=True, event=cb_overlap_ev),
        SimpleNamespace(id=51, ambassador_id=501, is_approved=True, event=cb_tight_ev),
        SimpleNamespace(id=52, ambassador_id=501, is_approved=True, event=cb_ot_ev),
        SimpleNamespace(id=53, ambassador_id=501, is_approved=True, event=cb_buffer_ev),
        SimpleNamespace(id=54, ambassador_id=501, is_approved=True, event=cb_cancelled_ev),
        SimpleNamespace(id=55, ambassador_id=502, is_approved=True, event=cb_ok_gap_ev),
    ]

    event_mgr = MagicMock()
    event_mgr.filter.return_value = _FakeQS([ev_overlap, ev_tight, ev_clean_gap])
    ae_mgr = MagicMock()
    ae_mgr.filter.return_value = _FakeQS(ae_rows)
    ae_mgr.select_related.return_value = _FakeQS(cross_brand_rows)
    os_mgr = MagicMock()
    os_mgr.filter.return_value = _FakeQS([])
    job_mgr = MagicMock()
    job_mgr.filter.return_value = _FakeQS([])

    fake_readiness = {
        501: BaShiftReadiness(501, False, False, False, [], [], True),
        502: BaShiftReadiness(502, False, False, False, [], [], True),
    }

    with (
        patch.object(Event, "objects", event_mgr),
        patch.object(AmbassadorEvent, "objects", ae_mgr),
        patch.object(OpenShift, "objects", os_mgr),
        patch.object(Job, "objects", job_mgr),
        patch("events.calendar_staffing._open_shift_event_ids", return_value=set()),
        patch("events.calendar_staffing.clock_facts", return_value={}),
        patch("events.calendar_staffing.rate_map", return_value={}),
        patch(
            "events.calendar_staffing.compute_ba_shift_readiness",
            return_value=fake_readiness,
        ),
    ):
        payload = build_calendar_staffing_week_sync(
            start=start_day,
            end=end_day,
            tenant_pk=10,
            now=now,
        )

    # Constant O(1) batched SQL queries — cross-brand lookup runs ONCE total!
    assert ae_mgr.filter.call_count == 1
    assert ae_mgr.select_related.call_count == 1
    assert CROSS_BRAND_TIGHT_TURNAROUND_MIN == 30

    rows_by_uuid = {r.ambassador_uuid: r for r in payload.ba_rows}
    alice = rows_by_uuid[str(ba_501.uuid)]
    ben = rows_by_uuid[str(ba_502.uuid)]

    # Alice: 7h on Brand A + 34h on Brand B (4 + 4 + 26; buffer day & cancelled excluded) = 41h (>=40h OT!)
    assert alice.total_hours == 7.0
    assert alice.cross_brand_weekly_hours == 34.0
    assert alice.total_hours + alice.cross_brand_weekly_hours >= 40.0
    assert alice.cross_brand_conflict_count == 2
    assert alice.cross_brand_conflict_summary == "1 overlap, 1 tight turnaround across other brands"

    alice_shifts = {s.event_uuid: s for s in alice.shifts}
    s_ov = alice_shifts[str(ev_overlap.uuid)]
    assert s_ov.cross_brand_conflict_count == 1
    assert s_ov.cross_brand_conflict_summary == "Overlap: 1 other brand shift (12:00–16:00)"

    s_ti = alice_shifts[str(ev_tight.uuid)]
    assert s_ti.cross_brand_conflict_count == 1
    assert (
        s_ti.cross_brand_conflict_summary
        == "Tight turnaround: 15m from other brand shift (13:15–17:15)"
    )

    # Ben: 30m exact gap is NOT <30m -> 0 conflicts, None summary, 4.0 cross-brand weekly hours.
    assert ben.total_hours == 3.0
    assert ben.cross_brand_weekly_hours == 4.0
    assert ben.cross_brand_conflict_count == 0
    assert ben.cross_brand_conflict_summary is None
    assert ben.shifts[0].cross_brand_conflict_count == 0
    assert ben.shifts[0].cross_brand_conflict_summary is None


def test_calendar_staffing_week_defaults_cleanly_with_no_cross_brand_shifts_and_all_brands_mode():
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 10, 15, 0, tzinfo=utc)
    start_day = dt.date(2026, 12, 7)
    end_day = dt.date(2026, 12, 13)
    la_tz = SimpleNamespace(id=1, name="America/Los_Angeles", code="PST", offset=-8)
    tenant_a = SimpleNamespace(id=10, name="Liquid Death")
    tenant_b = SimpleNamespace(id=20, name="Torch")

    ev_a = SimpleNamespace(
        id=3001,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000003001"),
        name="Store A",
        tenant_id=10,
        tenant=tenant_a,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=None,
        retailer=None,
        request_id=None,
        request=None,
        start_time=dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc),
        end_time=dt.datetime(2026, 12, 10, 22, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 10, 18, 0, tzinfo=utc),
    )
    ev_b = SimpleNamespace(
        id=3002,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000003002"),
        name="Store B",
        tenant_id=20,
        tenant=tenant_b,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=None,
        retailer=None,
        request_id=None,
        request=None,
        start_time=dt.datetime(2026, 12, 10, 22, 0, tzinfo=utc),  # 0m back-to-back!
        end_time=dt.datetime(2026, 12, 11, 2, 0, tzinfo=utc),
        new_end_time=None,
        date=dt.datetime(2026, 12, 10, 22, 0, tzinfo=utc),
    )
    ba = SimpleNamespace(
        id=601,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000000601"),
        phone="5125559999",
        user=SimpleNamespace(first_name="Dana", last_name="Solo", email="dana@ba.test"),
    )

    # Case 1: Single brand with zero cross-brand shifts -> defaults cleanly to 0 / None / 0.0
    event_mgr = MagicMock()
    event_mgr.filter.return_value = _FakeQS([ev_a])
    ae_mgr = MagicMock()
    ae_mgr.filter.return_value = _FakeQS(
        [SimpleNamespace(id=1, event_id=3001, ambassador_id=601, ambassador=ba, confirmed_at=now, confirmation_requested_at=None)]
    )
    ae_mgr.select_related.return_value = _FakeQS([])
    os_mgr = MagicMock()
    os_mgr.filter.return_value = _FakeQS([])
    job_mgr = MagicMock()
    job_mgr.filter.return_value = _FakeQS([])

    with (
        patch.object(Event, "objects", event_mgr),
        patch.object(AmbassadorEvent, "objects", ae_mgr),
        patch.object(OpenShift, "objects", os_mgr),
        patch.object(Job, "objects", job_mgr),
        patch("events.calendar_staffing._open_shift_event_ids", return_value=set()),
        patch("events.calendar_staffing.clock_facts", return_value={}),
        patch("events.calendar_staffing.rate_map", return_value={}),
        patch("events.calendar_staffing.compute_ba_shift_readiness", return_value={}),
    ):
        clean_payload = build_calendar_staffing_week_sync(
            start=start_day, end=end_day, tenant_pk=10, now=now
        )

    assert len(clean_payload.ba_rows) == 1
    r0 = clean_payload.ba_rows[0]
    assert r0.cross_brand_conflict_count == 0
    assert r0.cross_brand_conflict_summary is None
    assert r0.cross_brand_weekly_hours == 0.0
    assert r0.shifts[0].cross_brand_conflict_count == 0
    assert r0.shifts[0].cross_brand_conflict_summary is None

    # Case 2: All-brands mode (tenant_pk=None) -> zero extra cross-brand SQL queries,
    # catches 0m back-to-back tight turnaround in-memory, keeps cross_brand_weekly_hours=0.0!
    event_mgr2 = MagicMock()
    event_mgr2.filter.return_value = _FakeQS([ev_a, ev_b])
    ae_mgr2 = MagicMock()
    ae_mgr2.filter.return_value = _FakeQS(
        [
            SimpleNamespace(id=1, event_id=3001, ambassador_id=601, ambassador=ba, confirmed_at=now, confirmation_requested_at=None),
            SimpleNamespace(id=2, event_id=3002, ambassador_id=601, ambassador=ba, confirmed_at=now, confirmation_requested_at=None),
        ]
    )

    with (
        patch.object(Event, "objects", event_mgr2),
        patch.object(AmbassadorEvent, "objects", ae_mgr2),
        patch.object(OpenShift, "objects", os_mgr),
        patch.object(Job, "objects", job_mgr),
        patch("events.calendar_staffing._open_shift_event_ids", return_value=set()),
        patch("events.calendar_staffing.clock_facts", return_value={}),
        patch("events.calendar_staffing.rate_map", return_value={}),
        patch("events.calendar_staffing.compute_ba_shift_readiness", return_value={}),
    ):
        all_payload = build_calendar_staffing_week_sync(
            start=start_day, end=end_day, tenant_pk=None, now=now
        )

    assert ae_mgr2.select_related.call_count == 0
    r_all = all_payload.ba_rows[0]
    assert r_all.total_hours == 8.0
    assert r_all.cross_brand_weekly_hours == 0.0
    assert r_all.cross_brand_conflict_count == 2
    assert r_all.shifts[0].cross_brand_conflict_count == 1
    assert "0m from other brand shift" in (r_all.shifts[0].cross_brand_conflict_summary or "")


def test_calendar_staffing_week_graphql_exposes_cross_brand_fields_admin_only():
    gql = """
    query($s: String!, $e: String!, $tid: ID) {
      calendarStaffingWeek(startDate: $s, endDate: $e, tenantId: $tid) {
        baRows {
          ambassadorUuid
          totalHours
          crossBrandConflictCount
          crossBrandConflictSummary
          crossBrandWeeklyHours
          shifts {
            eventUuid
            crossBrandConflictCount
            crossBrandConflictSummary
          }
        }
      }
    }
    """
    from events.calendar_staffing import CalendarStaffingWeekPayload

    stub_payload = CalendarStaffingWeekPayload(
        start_date="2026-12-07",
        end_date="2026-12-13",
        ba_rows=[
            CalendarBaWeekRow(
                ambassador_id=to_base64("AmbassadorType", 501),
                ambassador_uuid="00000000-0000-0000-0000-000000000501",
                name="Alice Overlap",
                total_hours=12.0,
                cross_brand_conflict_count=1,
                cross_brand_conflict_summary="Overlap: 1 other brand shift (12:00–16:00)",
                cross_brand_weekly_hours=30.0,
                shifts=[
                    CalendarStaffingShift(
                        event_id=to_base64("EventType", 1001),
                        event_uuid="00000000-0000-0000-0000-000000001001",
                        event_name="Whole Foods LA",
                        brand_name="Liquid Death",
                        date="2026-12-10",
                        cross_brand_conflict_count=1,
                        cross_brand_conflict_summary="Overlap: 1 other brand shift (12:00–16:00)",
                    )
                ],
            )
        ],
    )

    with (
        patch(
            "utils.graphql.permissions.resolve_request_user_access",
            side_effect=_fake_resolve_access,
        ),
        patch(
            "events.calendar_staffing.build_calendar_staffing_week_sync",
            return_value=stub_payload,
        ),
        override_settings(ABUSE_GUARDRAILS_ENABLED=False),
    ):
        for schema in (schema_clients, schema_spark):
            denied = asyncio.run(
                schema.execute(
                    gql,
                    variable_values={"s": "2026-12-07", "e": "2026-12-13", "tid": "10"},
                    context_value=_make_graphql_context(_client_user()),
                )
            )
            assert denied.errors is not None and len(denied.errors) >= 1

            ok = asyncio.run(
                schema.execute(
                    gql,
                    variable_values={"s": "2026-12-07", "e": "2026-12-13", "tid": "10"},
                    context_value=_make_graphql_context(_admin_user()),
                )
            )
            assert ok.errors is None, ok.errors
            row = ok.data["calendarStaffingWeek"]["baRows"][0]
            assert row["crossBrandConflictCount"] == 1
            assert row["crossBrandConflictSummary"] == "Overlap: 1 other brand shift (12:00–16:00)"
            assert row["crossBrandWeeklyHours"] == 30.0
            assert row["shifts"][0]["crossBrandConflictCount"] == 1
            assert (
                row["shifts"][0]["crossBrandConflictSummary"]
                == "Overlap: 1 other brand shift (12:00–16:00)"
            )


# ---------------------------------------------------------------------------
# 4. PostgreSQL CI DB integration test
# ---------------------------------------------------------------------------


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_wave13_postgres_integration_upcoming_shifts_and_cross_brand_conflicts():
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase
    from django.utils import timezone as dj_tz

    helper = AmbassadorsGraphQLTestCase()
    system_user = helper.get_system_user()
    roles = helper.setup_default_roles()
    uid = str(uuid.uuid4())[:8]

    brand_a = helper.create_tenant(name=f"Wave13A {uid}")
    brand_b = helper.create_tenant(name=f"Wave13B {uid}")
    ba_user = helper.create_user(
        username=f"w13-ba-{uid}@test.com",
        email=f"w13-ba-{uid}@test.com",
        role=roles["ambassador"],
        first_name="Jordan",
        last_name="Wave",
    )
    ba = helper.create_ambassador(ba_user)

    tomorrow = dj_tz.localdate() + dt.timedelta(days=2)
    utc = dt.timezone.utc
    start_a = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 18, 0, tzinfo=utc)
    end_a = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 22, 0, tzinfo=utc)
    start_b = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 20, 0, tzinfo=utc)
    end_b = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 23, 0, tzinfo=utc)

    ev_a = Event.objects.create(
        tenant=brand_a,
        name="Brand A Store",
        address="100 Main St, Austin, TX 78701",
        date=start_a,
        start_time=start_a,
        end_time=end_a,
        walkup_code=f"W13{uid[:5].upper()}",
        created_by=system_user,
    )
    ev_b = Event.objects.create(
        tenant=brand_b,
        name="Brand B Store",
        address="200 Congress Ave, Austin, TX 78701",
        date=start_b,
        start_time=start_b,
        end_time=end_b,
        created_by=system_user,
    )
    AmbassadorEvent.objects.create(
        ambassador=ba,
        event=ev_a,
        tenant=brand_a,
        is_approved=True,
        confirmed_at=dj_tz.now(),
        created_by=system_user,
    )
    AmbassadorEvent.objects.create(
        ambassador=ba,
        event=ev_b,
        tenant=brand_b,
        is_approved=True,
        created_by=system_user,
    )

    hist = checkin_history.shift_history_for(ambassador=ba, tenant=brand_a)
    assert len(hist["upcomingShifts"]) == 1
    assert hist["upcomingShifts"][0]["eventUuid"] == str(ev_a.uuid)
    assert hist["upcomingShifts"][0]["status"] == "confirmed"
    assert hist["upcomingShifts"][0]["city"] == "Austin"
    assert hist["upcomingShifts"][0]["state"] == "TX"
    assert hist["upcomingShifts"][0]["icsDownloadUrl"].endswith(".ics")
    assert hist["calendarFeed"] is not None
    assert hist["calendarFeed"]["icsUrl"].endswith(".ics")

    week = build_calendar_staffing_week_sync(
        start=tomorrow - dt.timedelta(days=1),
        end=tomorrow + dt.timedelta(days=5),
        tenant_pk=brand_a.id,
    )
    assert len(week.ba_rows) == 1
    row = week.ba_rows[0]
    assert row.cross_brand_conflict_count == 1
    assert row.cross_brand_weekly_hours == 3.0
    assert row.shifts[0].cross_brand_conflict_count == 1
    assert "Overlap:" in (row.shifts[0].cross_brand_conflict_summary or "")
