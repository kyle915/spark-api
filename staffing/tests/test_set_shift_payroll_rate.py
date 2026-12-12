"""
Coverage for the setShiftPayrollRate mutation (clients schema).

Ignite staff/admins can set or override the hourly rate for an individual
``(event, ambassador)`` shift directly from the payroll timesheet:
  * Updates existing ``AmbassadorJob`` rows for ``(event, ambassador)`` without
    mutating any shared ``Rate`` row in-place.
  * Creates a minimal linked ``Job`` + ``AmbassadorJob`` + tenant-scoped
    ``Rate`` for walk-up shifts that previously had no booking/rate.
  * Immediately reflects in ``ambassadors.attendance_hours.rate_map``,
    ``payrollTimesheet`` (clearing ``no_rate`` and computing ``estimatedPay``),
    and ``payrollTimesheetShifts``.
  * Enforces Ignite staff/admin-only permissions (rejects brand clients and
    ambassadors).
  * Validates finite rates strictly in ``(0, 500]`` and rejects bad UUIDs or
    missing records cleanly.

Fast unit, schema-surface, and ORM SQL-compilation tests run locally in <2s
with ``DATABASE_URL=sqlite:///:memory:``; PostgreSQL-backed
``@pytest.mark.django_db(transaction=True)`` integration tests run in CI.
"""

from __future__ import annotations

import asyncio
import math
import uuid
from datetime import datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone
from graphql import GraphQLError

from ambassadors.attendance_hours import rate_map
from ambassadors.models import Ambassador, AmbassadorEvent, Attendance, Source
from events import models as event_models
from events.payroll import (
    PayrollMutations,
    PayrollQueries,
    _validate_shift_hourly_rate,
)
from jobs.models import AmbassadorJob, Job, JobTitle, Rate, RateType, Status
from utils.graphql.permissions import IsSparkAdminAccess


_IS_SQLITE = "sqlite" in (
    settings.DATABASES.get("default", {}).get("ENGINE") or ""
).lower()


SET_SHIFT_PAYROLL_RATE_MUTATION = """
mutation SetShiftPayrollRate(
  $eventUuid: String!
  $ambassadorUuid: String!
  $hourlyRate: Float!
) {
  setShiftPayrollRate(
    eventUuid: $eventUuid
    ambassadorUuid: $ambassadorUuid
    hourlyRate: $hourlyRate
  ) {
    ok
    eventUuid
    ambassadorUuid
    hourlyRate
    message
  }
}
"""

PAYROLL_TIMESHEET_QUERY = """
query PayrollTimesheet($s: String!, $e: String!, $tid: ID) {
  payrollTimesheet(startDate: $s, endDate: $e, tenantId: $tid) {
    totalHours
    totalEstimatedPay
    flaggedRows
    rows {
      ambassadorUuid
      shifts
      hours
      estimatedPay
      shiftsMissingRate
      flags
      needsReview
    }
  }
}
"""

PAYROLL_SHIFTS_QUERY = """
query PayrollShifts($s: String!, $e: String!, $amb: String!, $tid: ID) {
  payrollTimesheetShifts(
    startDate: $s
    endDate: $e
    ambassadorUuid: $amb
    tenantId: $tid
  ) {
    eventUuid
    hours
    rate
    pay
  }
}
"""


def _mock_atomic():
    cm = MagicMock()
    cm.__enter__.return_value = None
    cm.__exit__.return_value = False
    return cm


async def _run_inline(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _make_info(user):
    req = SimpleNamespace(user=user)
    return SimpleNamespace(context=SimpleNamespace(request=req))


def _fake_qs(rows, *, first_val=None):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.select_related.return_value = qs
    qs.prefetch_related.return_value = qs
    qs.select_for_update.return_value = qs
    qs.order_by.return_value = qs
    qs.values_list.return_value = qs
    qs.__iter__.side_effect = lambda: iter(rows)
    qs.__getitem__.side_effect = lambda s: rows[s]
    qs.first.return_value = (
        first_val if first_val is not None else (rows[0] if rows else None)
    )
    return qs


class _InMemoryPayrollDB:
    """In-memory ORM harness verifying real model field writes & rate_map reads."""

    def __init__(self, *, tenant, actor, event, ambassador, existing_ajs=None):
        self.tenant = tenant
        self.actor = actor
        self.event = event
        self.ambassador = ambassador
        self.rate_types = []
        self.rates = []
        self.job_titles = []
        self.statuses = []
        self.jobs = []
        self.ambassador_jobs = list(existing_ajs or [])
        self._seq = 100
        for aj in self.ambassador_jobs:
            if aj.job not in self.jobs:
                self.jobs.append(aj.job)
            if aj.rate and aj.rate not in self.rates:
                self.rates.append(aj.rate)

    def _next_id(self):
        self._seq += 1
        return self._seq

    def rate_type_mgr(self):
        db = self

        class _Mgr:
            def filter(self, **kw):
                rows = [
                    r
                    for r in db.rate_types
                    if r.tenant == kw.get("tenant")
                    and r.name.lower() == (kw.get("name__iexact") or "").lower()
                ]
                return _fake_qs(rows)

            def create(self, **kw):
                assert kw.get("tenant") is not None
                assert kw.get("created_by") is not None
                assert kw.get("name")
                obj = SimpleNamespace(id=db._next_id(), **kw)
                db.rate_types.append(obj)
                return obj

        return _Mgr()

    def rate_mgr(self):
        db = self

        class _Mgr:
            def filter(self, **kw):
                rows = [
                    r
                    for r in db.rates
                    if r.tenant == kw.get("tenant")
                    and r.rate_type == kw.get("rate_type")
                    and r.amount == kw.get("amount")
                ]
                return _fake_qs(rows)

            def create(self, **kw):
                assert kw.get("tenant") is not None
                assert kw.get("rate_type") is not None
                assert kw.get("created_by") is not None
                assert kw.get("amount") is not None
                obj = SimpleNamespace(id=db._next_id(), **kw)
                db.rates.append(obj)
                return obj

        return _Mgr()

    def job_title_mgr(self):
        db = self

        class _Mgr:
            def filter(self, **kw):
                rows = [r for r in db.job_titles if r.tenant == kw.get("tenant")]
                return _fake_qs(rows)

            def create(self, **kw):
                assert kw.get("tenant") is not None
                assert kw.get("created_by") is not None
                obj = SimpleNamespace(id=db._next_id(), **kw)
                db.job_titles.append(obj)
                return obj

        return _Mgr()

    def status_mgr(self):
        db = self

        class _Mgr:
            def filter(self, **kw):
                rows = [r for r in db.statuses if r.tenant == kw.get("tenant")]
                if "slug__in" in kw:
                    rows = [r for r in rows if r.slug in kw["slug__in"]]
                if "name__iexact" in kw:
                    rows = [
                        r
                        for r in rows
                        if r.name.lower() == kw["name__iexact"].lower()
                    ]
                return _fake_qs(rows)

            def create(self, **kw):
                assert kw.get("tenant") is not None
                assert kw.get("created_by") is not None
                assert kw.get("name")
                obj = SimpleNamespace(id=db._next_id(), **kw)
                db.statuses.append(obj)
                return obj

        return _Mgr()

    def job_mgr(self):
        db = self

        class _Mgr:
            def filter(self, **kw):
                rows = [
                    j
                    for j in db.jobs
                    if j.event == kw.get("event")
                    and (not kw.get("deleted_at__isnull") or j.deleted_at is None)
                ]
                return _fake_qs(rows)

            def create(self, **kw):
                # Verify every Postgres NOT NULL field on jobs.models.Job
                assert kw.get("event") is not None
                assert kw.get("tenant") is not None
                assert kw.get("job_title") is not None
                assert kw.get("created_by") is not None
                assert isinstance(kw.get("address"), str)
                assert len(kw["address"]) <= 255
                rate_obj = kw.get("rate")
                obj = SimpleNamespace(
                    id=db._next_id(),
                    event_id=kw["event"].id,
                    rate_id=getattr(rate_obj, "id", None),
                    deleted_at=None,
                    save=MagicMock(),
                    **kw,
                )
                db.jobs.append(obj)
                return obj

        return _Mgr()

    def ambassador_job_mgr(self):
        db = self

        class _Mgr:
            def select_related(self, *args):
                return self

            def filter(self, **kw):
                rows = list(db.ambassador_jobs)
                if "job__event_id" in kw:
                    rows = [
                        aj
                        for aj in rows
                        if aj.job.event_id == kw["job__event_id"]
                    ]
                if "job__event_id__in" in kw:
                    ev_ids = set(kw["job__event_id__in"])
                    rows = [aj for aj in rows if aj.job.event_id in ev_ids]
                if "ambassador_id" in kw:
                    rows = [
                        aj
                        for aj in rows
                        if aj.ambassador_id == kw["ambassador_id"]
                    ]
                return _SubQS(rows)

            def create(self, **kw):
                # Verify every Postgres NOT NULL field on jobs.models.AmbassadorJob
                assert kw.get("tenant") is not None
                assert kw.get("ambassador") is not None
                assert kw.get("job") is not None
                assert kw.get("status") is not None
                assert kw.get("rate") is not None
                assert kw.get("created_by") is not None
                obj = SimpleNamespace(
                    id=db._next_id(),
                    ambassador_id=kw["ambassador"].id,
                    rate_id=kw["rate"].id,
                    created_at=datetime.now(dt_tz.utc),
                    save=MagicMock(),
                    **kw,
                )
                db.ambassador_jobs.append(obj)
                return obj

        class _SubQS:
            def __init__(self, rows):
                self._rows = rows

            def exclude(self, **kw):
                if kw.get("rate__isnull"):
                    return _SubQS([r for r in self._rows if r.rate is not None])
                return self

            def order_by(self, *args):
                return self

            def __iter__(self):
                return iter(self._rows)

            def values_list(self, *fields):
                assert fields == ("job__event_id", "ambassador_id", "rate__amount")
                return [
                    (r.job.event_id, r.ambassador_id, r.rate.amount)
                    for r in self._rows
                ]

        return _Mgr()


# ===========================================================================
# 1. ORM SQL Compilation, Validation & GraphQL Schema Parity (SQLite-safe)
# ===========================================================================


def test_set_shift_payroll_rate_orm_queries_compile_cleanly():
    """Fast SQL compilation check for ORM queries used by setShiftPayrollRate."""
    sample_uuid = str(uuid.uuid4())
    qs_ev = event_models.Event.objects.select_related(
        "tenant", "created_by"
    ).filter(uuid=sample_uuid)
    sql_ev, _ = qs_ev.query.get_compiler("default").as_sql()
    assert "uuid" in sql_ev

    qs_amb = Ambassador.objects.select_related("user", "created_by").filter(
        uuid=sample_uuid
    )
    sql_amb, _ = qs_amb.query.get_compiler("default").as_sql()
    assert "uuid" in sql_amb

    qs_aj = (
        AmbassadorJob.objects.select_related("job", "rate")
        .filter(job__event_id=1, ambassador_id=2)
        .order_by("created_at", "id")
    )
    sql_aj, params_aj = qs_aj.query.get_compiler("default").as_sql()
    assert "ambassador_id" in sql_aj
    assert set(params_aj) == {1, 2}

    qs_job = Job.objects.filter(event_id=1, deleted_at__isnull=True).order_by("id")
    sql_job, params_job = qs_job.query.get_compiler("default").as_sql()
    assert "deleted_at" in sql_job
    assert params_job == (1,)

    qs_rate_map = (
        AmbassadorJob.objects.filter(job__event_id__in=[1])
        .exclude(rate__isnull=True)
        .order_by("created_at")
        .values_list("job__event_id", "ambassador_id", "rate__amount")
    )
    sql_rm, params_rm = qs_rate_map.query.get_compiler("default").as_sql()
    assert "amount" in sql_rm
    assert params_rm == (1,)


def test_clients_schema_exposes_set_shift_payroll_rate():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    assert (
        "setShiftPayrollRate(eventUuid: String!, ambassadorUuid: String!, "
        "hourlyRate: Float!): SetShiftPayrollRatePayload!"
    ) in sdl
    assert "type SetShiftPayrollRatePayload {" in sdl
    block = sdl.split("type SetShiftPayrollRatePayload {", 1)[1].split("}", 1)[0]
    assert "ok: Boolean!" in block
    assert "eventUuid: String!" in block
    assert "ambassadorUuid: String!" in block
    assert "hourlyRate: Float!" in block
    assert "message: String!" in block


def test_validate_shift_hourly_rate_bounds_and_non_finite():
    assert _validate_shift_hourly_rate(25) == Decimal("25.00")
    assert _validate_shift_hourly_rate(32.5) == Decimal("32.50")
    assert _validate_shift_hourly_rate(500.0) == Decimal("500.00")

    for bad in (
        0,
        0.0,
        -10.0,
        0.001,
        500.01,
        3000.0,
        math.nan,
        math.inf,
        -math.inf,
        True,
    ):
        with pytest.raises(GraphQLError):
            _validate_shift_hourly_rate(bad)


# ===========================================================================
# 2. Fast Unit Tests (run locally on SQLite in <1s)
# ===========================================================================


def test_unit_admin_updates_existing_ambassador_job_without_mutating_shared_rate():
    tenant = SimpleNamespace(id=7, name="Test Brand")
    admin_user = SimpleNamespace(
        id=1, pk=1, email="ops@igniteproductions.co", is_authenticated=True
    )
    ev = SimpleNamespace(
        id=10,
        uuid=uuid.uuid4(),
        name="Booked Store",
        tenant=tenant,
        tenant_id=tenant.id,
        address="100 Main St",
        notes="",
        date=datetime(2026, 12, 10, 17, 0, tzinfo=dt_tz.utc),
        start_time=datetime(2026, 12, 10, 17, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 10, 21, 0, tzinfo=dt_tz.utc),
        created_by=admin_user,
        created_by_id=admin_user.id,
    )
    ba1 = SimpleNamespace(
        id=20,
        uuid=uuid.uuid4(),
        user=SimpleNamespace(id=200, first_name="Alex", last_name="One", email="a@test.com"),
        user_id=200,
        created_by=admin_user,
        created_by_id=admin_user.id,
    )
    ba2 = SimpleNamespace(
        id=21,
        uuid=uuid.uuid4(),
        user=SimpleNamespace(id=201, first_name="Sam", last_name="Two", email="s@test.com"),
        user_id=201,
        created_by=admin_user,
        created_by_id=admin_user.id,
    )
    shared_rate_type = SimpleNamespace(id=1, tenant=tenant, name="Hourly")
    shared_rate = SimpleNamespace(
        id=2, tenant=tenant, rate_type=shared_rate_type, amount=Decimal("22.00")
    )
    existing_job = SimpleNamespace(
        id=30,
        event=ev,
        event_id=ev.id,
        tenant=tenant,
        rate=shared_rate,
        rate_id=shared_rate.id,
        deleted_at=None,
        save=MagicMock(),
    )
    aj1 = SimpleNamespace(
        id=40,
        ambassador=ba1,
        ambassador_id=ba1.id,
        job=existing_job,
        rate=shared_rate,
        rate_id=shared_rate.id,
        updated_by=None,
        save=MagicMock(),
    )
    aj2 = SimpleNamespace(
        id=41,
        ambassador=ba2,
        ambassador_id=ba2.id,
        job=existing_job,
        rate=shared_rate,
        rate_id=shared_rate.id,
        updated_by=None,
        save=MagicMock(),
    )

    mem_db = _InMemoryPayrollDB(
        tenant=tenant,
        actor=admin_user,
        event=ev,
        ambassador=ba1,
        existing_ajs=[aj1, aj2],
    )
    mem_db.rate_types.append(shared_rate_type)
    user_mgr = MagicMock()
    user_mgr.filter.return_value.first.return_value = admin_user

    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "events.payroll.resolve_request_user_access",
            new=AsyncMock(
                return_value=("spark-admin", True, False, "ops@igniteproductions.co")
            ),
        ),
        patch("events.payroll.transaction.atomic", return_value=_mock_atomic()),
        patch("events.payroll.Event.objects", _fake_qs([ev])),
        patch("ambassadors.models.Ambassador.objects", _fake_qs([ba1])),
        patch("django.contrib.auth.get_user_model", return_value=SimpleNamespace(objects=user_mgr)),
        patch.object(RateType, "objects", mem_db.rate_type_mgr()),
        patch.object(Rate, "objects", mem_db.rate_mgr()),
        patch.object(JobTitle, "objects", mem_db.job_title_mgr()),
        patch.object(Status, "objects", mem_db.status_mgr()),
        patch.object(Job, "objects", mem_db.job_mgr()),
        patch.object(AmbassadorJob, "objects", mem_db.ambassador_job_mgr()),
    ):
        payload = asyncio.run(
            PayrollMutations().set_shift_payroll_rate(
                _make_info(admin_user),
                event_uuid=str(ev.uuid),
                ambassador_uuid=str(ba1.uuid),
                hourly_rate=32.5,
            )
        )
        rates = rate_map([ev.id])

    assert payload.ok is True
    assert payload.event_uuid == str(ev.uuid)
    assert payload.ambassador_uuid == str(ba1.uuid)
    assert payload.hourly_rate == 32.5
    assert "32.50" in payload.message

    # Shared Rate was NOT mutated; ba1 has $32.50 while ba2 retains $22.00.
    assert shared_rate.amount == Decimal("22.00")
    assert aj1.rate is not shared_rate
    assert aj1.rate.amount == Decimal("32.50")
    assert aj2.rate is shared_rate
    assert rates[(ev.id, ba1.id)] == 32.5
    assert rates[(ev.id, ba2.id)] == 22.0


def test_unit_admin_sets_rate_on_walkup_shift_and_clears_no_rate_in_payroll_timesheet():
    tenant = SimpleNamespace(id=8, name="Walkup Brand", default_mileage_rate=None)
    admin_user = SimpleNamespace(
        id=1, pk=1, email="ops@igniteproductions.co", is_authenticated=True
    )
    ev_start = datetime(2026, 12, 10, 17, 0, tzinfo=dt_tz.utc)
    ev_end = datetime(2026, 12, 10, 21, 0, tzinfo=dt_tz.utc)
    ba = SimpleNamespace(
        id=25,
        uuid=uuid.uuid4(),
        phone="5125550101",
        user=SimpleNamespace(
            id=250, first_name="Jordan", last_name="Walkup", email="jordan@test.com"
        ),
        user_id=250,
        created_by=admin_user,
        created_by_id=admin_user.id,
    )
    ae = SimpleNamespace(ambassador=ba, ambassador_id=ba.id, is_approved=True)
    ev = SimpleNamespace(
        id=15,
        uuid=uuid.uuid4(),
        name="Walkup Whole Foods",
        tenant=tenant,
        tenant_id=tenant.id,
        address="500 Congress Ave, Austin, TX",
        notes="",
        date=ev_start,
        start_time=ev_start,
        end_time=ev_end,
        mileage_rate=None,
        created_by=admin_user,
        created_by_id=admin_user.id,
        ambassadors_events=SimpleNamespace(all=lambda: [ae]),
    )

    mem_db = _InMemoryPayrollDB(
        tenant=tenant,
        actor=admin_user,
        event=ev,
        ambassador=ba,
        existing_ajs=[],
    )
    user_mgr = MagicMock()
    user_mgr.filter.return_value.first.return_value = admin_user
    clock_rows = [
        (ev.id, ba.id, "clock_in", ev_start),
        (ev.id, ba.id, "clock_out", ev_end),
    ]

    class _AttendanceMgr:
        def filter(self, **kw):
            return self

        def order_by(self, *args):
            return self

        def values_list(self, *fields):
            if "coordinates" in fields:
                return _fake_qs([])
            return _fake_qs(list(clock_rows))

    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "events.payroll.resolve_request_user_access",
            new=AsyncMock(
                return_value=("spark-admin", True, False, "ops@igniteproductions.co")
            ),
        ),
        patch(
            "events.payroll._accessible_tenants",
            new=AsyncMock(return_value=(True, None)),
        ),
        patch("events.payroll.transaction.atomic", return_value=_mock_atomic()),
        patch("events.payroll.Event.objects", _fake_qs([ev])),
        patch("ambassadors.models.Ambassador.objects", _fake_qs([ba])),
        patch("ambassadors.models.Attendance.objects", _AttendanceMgr()),
        patch(
            "events.payroll.compute_payroll_extras",
            return_value={ba.id: {}},
        ),
        patch("events.models.PayrollApproval.objects", _fake_qs([])),
        patch("django.contrib.auth.get_user_model", return_value=SimpleNamespace(objects=user_mgr)),
        patch.object(RateType, "objects", mem_db.rate_type_mgr()),
        patch.object(Rate, "objects", mem_db.rate_mgr()),
        patch.object(JobTitle, "objects", mem_db.job_title_mgr()),
        patch.object(Status, "objects", mem_db.status_mgr()),
        patch.object(Job, "objects", mem_db.job_mgr()),
        patch.object(AmbassadorJob, "objects", mem_db.ambassador_job_mgr()),
    ):
        # 1) Before mutation: payroll_timesheet flags "no_rate" and has no pay.
        before = asyncio.run(
            PayrollQueries().payroll_timesheet(
                _make_info(admin_user),
                start_date="2026-12-01",
                end_date="2026-12-15",
            )
        )
        assert len(before.rows) == 1
        assert "no_rate" in before.rows[0].flags
        assert before.rows[0].shifts_missing_rate == 1
        assert before.rows[0].estimated_pay is None

        # 2) Admin sets rate on walk-up shift.
        payload = asyncio.run(
            PayrollMutations().set_shift_payroll_rate(
                _make_info(admin_user),
                event_uuid=str(ev.uuid),
                ambassador_uuid=str(ba.uuid),
                hourly_rate=28.5,
            )
        )
        assert payload.ok is True
        assert payload.hourly_rate == 28.5
        assert len(mem_db.jobs) == 1
        assert len(mem_db.ambassador_jobs) == 1
        assert rate_map([ev.id])[(ev.id, ba.id)] == 28.5

        # 3) Immediately after: payroll_timesheet clears "no_rate" and computes $114.00.
        after = asyncio.run(
            PayrollQueries().payroll_timesheet(
                _make_info(admin_user),
                start_date="2026-12-01",
                end_date="2026-12-15",
            )
        )
        assert len(after.rows) == 1
        assert "no_rate" not in after.rows[0].flags
        assert after.rows[0].shifts_missing_rate == 0
        assert after.rows[0].hours == 4.0
        assert after.rows[0].estimated_pay == 114.0


def test_unit_non_admin_and_invalid_inputs_rejected():
    ev_uuid = str(uuid.uuid4())
    amb_uuid = str(uuid.uuid4())

    # Brand client and ambassador rejected by both IsSparkAdminAccess and resolver
    for role_slug, email in (
        ("client", "client@brand.com"),
        ("ambassador", "ba@example.com"),
    ):
        user = SimpleNamespace(id=9, pk=9, email=email, is_authenticated=True)
        info = _make_info(user)
        with (
            patch(
                "utils.graphql.permissions.resolve_request_user_access",
                new=AsyncMock(return_value=(role_slug, False, False, email)),
            ),
            patch(
                "events.payroll.resolve_request_user_access",
                new=AsyncMock(return_value=(role_slug, False, False, email)),
            ),
        ):
            allowed = asyncio.run(IsSparkAdminAccess().has_permission(None, info))
            assert allowed is False
            with pytest.raises(GraphQLError, match="Ignite admins"):
                asyncio.run(
                    PayrollMutations().set_shift_payroll_rate(
                        info,
                        event_uuid=ev_uuid,
                        ambassador_uuid=amb_uuid,
                        hourly_rate=25.0,
                    )
                )

    # Admin gets clear GraphQLErrors for invalid rates and bad UUIDs
    admin_user = SimpleNamespace(
        id=1, pk=1, email="ops@igniteproductions.co", is_authenticated=True
    )
    info_admin = _make_info(admin_user)
    with patch(
        "events.payroll.resolve_request_user_access",
        new=AsyncMock(
            return_value=("spark-admin", True, False, "ops@igniteproductions.co")
        ),
    ):
        for bad_rate in (0.0, -5.0, 500.01, 3000.0, math.nan, math.inf):
            with pytest.raises(GraphQLError):
                asyncio.run(
                    PayrollMutations().set_shift_payroll_rate(
                        info_admin,
                        event_uuid=ev_uuid,
                        ambassador_uuid=amb_uuid,
                        hourly_rate=bad_rate,
                    )
                )

        with pytest.raises(GraphQLError, match="Invalid event UUID"):
            asyncio.run(
                PayrollMutations().set_shift_payroll_rate(
                    info_admin,
                    event_uuid="not-a-uuid",
                    ambassador_uuid=amb_uuid,
                    hourly_rate=25.0,
                )
            )


# ===========================================================================
# 3. PostgreSQL CI Integration Tests (skipped under local SQLite-in-memory)
# ===========================================================================

if not _IS_SQLITE:
    from events.tests.base import EventsGraphQLTestCase

    @pytest.mark.django_db(transaction=True)
    class TestSetShiftPayrollRate(EventsGraphQLTestCase):
        @pytest.fixture(autouse=True)
        def setup(self, db):
            from config.schema_client import schema_clients

            self.schema = schema_clients
            self.endpoint_path = "/api/v1/graphql/clients"
            self.roles = self.setup_default_roles()
            self.sys = self.get_system_user()
            self.tenant = self.create_tenant(name="Payroll Rate Brand")

            self.admin = self.create_user(
                username="payroll-rate-admin",
                email="payroll-rate-admin@igniteproductions.co",
                role=self.roles["spark_admin"],
                is_staff=True,
            )
            self.client_user = self.create_user(
                username="payroll-rate-client",
                email="payroll-rate-client@brand.com",
                role=self.roles["client"],
            )
            self.create_tenanted_user(self.client_user, self.tenant)

            self.ba_user = self.create_user(
                username="payroll-rate-ba",
                email="payroll-rate-ba@test.com",
                role=self.roles["ambassador"],
            )
            self.ba = Ambassador.objects.create(
                user=self.ba_user, created_by=self.sys
            )

            self.other_ba_user = self.create_user(
                username="payroll-rate-ba-2",
                email="payroll-rate-ba-2@test.com",
                role=self.roles["ambassador"],
            )
            self.other_ba = Ambassador.objects.create(
                user=self.other_ba_user, created_by=self.sys
            )

            self.day = timezone.now().replace(
                hour=12, minute=0, second=0, microsecond=0
            )

        def _create_shift(self, *, name="Store #1", ba=None, with_job_rate=None):
            ba = ba or self.ba
            when = self.day - timedelta(days=2)
            ev = event_models.Event.objects.create(
                name=name,
                tenant=self.tenant,
                date=when,
                start_time=when,
                end_time=when + timedelta(hours=4),
                address="123 Market St, Austin, TX",
                created_by=self.sys,
            )
            AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev,
                tenant=self.tenant,
                is_approved=True,
                created_by=self.sys,
            )
            src_in, _ = Source.objects.get_or_create(name="clock_in")
            src_out, _ = Source.objects.get_or_create(name="clock_out")
            Attendance.objects.create(
                ambassador=ba, event=ev, source=src_in, clock_time=when
            )
            Attendance.objects.create(
                ambassador=ba,
                event=ev,
                source=src_out,
                clock_time=when + timedelta(hours=4),
            )

            aj = None
            if with_job_rate is not None:
                rt, _ = RateType.objects.get_or_create(
                    name="Hourly",
                    tenant=self.tenant,
                    defaults={"created_by": self.sys, "updated_by": self.sys},
                )
                rate = Rate.objects.create(
                    amount=Decimal(str(with_job_rate)),
                    tenant=self.tenant,
                    rate_type=rt,
                    created_by=self.sys,
                )
                jt, _ = JobTitle.objects.get_or_create(
                    name="Brand Ambassador",
                    tenant=self.tenant,
                    defaults={"created_by": self.sys, "updated_by": self.sys},
                )
                st, _ = Status.objects.get_or_create(
                    slug="accepted",
                    tenant=self.tenant,
                    defaults={
                        "name": "Accepted",
                        "created_by": self.sys,
                        "updated_by": self.sys,
                    },
                )
                job = Job.objects.create(
                    event=ev,
                    tenant=self.tenant,
                    job_title=jt,
                    rate=rate,
                    name=ev.name,
                    address=ev.address or "",
                    start_date=ev.start_time,
                    end_date=ev.end_time,
                    created_by=self.sys,
                )
                aj = AmbassadorJob.objects.create(
                    tenant=self.tenant,
                    ambassador=ba,
                    job=job,
                    status=st,
                    rate=rate,
                    created_by=self.sys,
                )
            return ev, aj

        @pytest.mark.asyncio
        async def test_admin_updates_existing_ambassador_job_rate_without_mutating_shared_rate(
            self,
        ):
            ev, aj = await sync_to_async(self._create_shift)(
                name="Booked Shift", ba=self.ba, with_job_rate="22.00"
            )
            other_aj = await sync_to_async(AmbassadorJob.objects.create)(
                tenant=self.tenant,
                ambassador=self.other_ba,
                job=aj.job,
                status=aj.status,
                rate=aj.rate,
                created_by=self.sys,
            )
            old_rate_id = aj.rate_id

            res = await self._execute_mutation(
                SET_SHIFT_PAYROLL_RATE_MUTATION,
                {
                    "eventUuid": str(ev.uuid),
                    "ambassadorUuid": str(self.ba.uuid),
                    "hourlyRate": 32.5,
                },
                user=self.admin,
            )
            assert res.errors is None, res.errors
            payload = res.data["setShiftPayrollRate"]
            assert payload["ok"] is True
            assert payload["eventUuid"] == str(ev.uuid)
            assert payload["ambassadorUuid"] == str(self.ba.uuid)
            assert payload["hourlyRate"] == 32.5

            rates = await sync_to_async(rate_map)([ev.id])
            assert rates[(ev.id, self.ba.id)] == 32.5
            assert rates[(ev.id, self.other_ba.id)] == 22.0

            old_rate = await sync_to_async(Rate.objects.get)(id=old_rate_id)
            assert float(old_rate.amount) == 22.0
            refreshed_other = await sync_to_async(AmbassadorJob.objects.get)(
                id=other_aj.id
            )
            assert refreshed_other.rate_id == old_rate_id

        @pytest.mark.asyncio
        async def test_admin_sets_rate_on_walkup_shift_and_clears_no_rate_warning(
            self,
        ):
            ev, aj = await sync_to_async(self._create_shift)(
                name="Walk-up Demo", ba=self.ba, with_job_rate=None
            )
            assert aj is None

            s_date = (self.day - timedelta(days=5)).date().isoformat()
            e_date = self.day.date().isoformat()

            before_ts = await self._execute_mutation(
                PAYROLL_TIMESHEET_QUERY,
                {"s": s_date, "e": e_date, "tid": str(self.tenant.id)},
                user=self.admin,
            )
            assert before_ts.errors is None, before_ts.errors
            before_rows = before_ts.data["payrollTimesheet"]["rows"]
            assert len(before_rows) == 1
            assert "no_rate" in before_rows[0]["flags"]
            assert before_rows[0]["shiftsMissingRate"] == 1
            assert before_rows[0]["estimatedPay"] is None

            res = await self._execute_mutation(
                SET_SHIFT_PAYROLL_RATE_MUTATION,
                {
                    "eventUuid": str(ev.uuid),
                    "ambassadorUuid": str(self.ba.uuid),
                    "hourlyRate": 28.5,
                },
                user=self.admin,
            )
            assert res.errors is None, res.errors
            assert res.data["setShiftPayrollRate"]["ok"] is True

            rates = await sync_to_async(rate_map)([ev.id])
            assert rates[(ev.id, self.ba.id)] == 28.5

            after_ts = await self._execute_mutation(
                PAYROLL_TIMESHEET_QUERY,
                {"s": s_date, "e": e_date, "tid": str(self.tenant.id)},
                user=self.admin,
            )
            assert after_ts.errors is None, after_ts.errors
            after_rows = after_ts.data["payrollTimesheet"]["rows"]
            assert len(after_rows) == 1
            assert "no_rate" not in after_rows[0]["flags"]
            assert after_rows[0]["shiftsMissingRate"] == 0
            assert after_rows[0]["hours"] == 4.0
            assert after_rows[0]["estimatedPay"] == 114.0

            shifts_res = await self._execute_mutation(
                PAYROLL_SHIFTS_QUERY,
                {
                    "s": s_date,
                    "e": e_date,
                    "amb": str(self.ba.uuid),
                    "tid": str(self.tenant.id),
                },
                user=self.admin,
            )
            assert shifts_res.errors is None, shifts_res.errors
            shift_rows = shifts_res.data["payrollTimesheetShifts"]
            assert len(shift_rows) == 1
            assert shift_rows[0]["rate"] == 28.5
            assert shift_rows[0]["pay"] == 114.0

            # Second update reuses the existing AmbassadorJob (no duplicates).
            res2 = await self._execute_mutation(
                SET_SHIFT_PAYROLL_RATE_MUTATION,
                {
                    "eventUuid": str(ev.uuid),
                    "ambassadorUuid": str(self.ba.uuid),
                    "hourlyRate": 30.0,
                },
                user=self.admin,
            )
            assert res2.errors is None, res2.errors
            aj_count = await sync_to_async(
                AmbassadorJob.objects.filter(
                    job__event_id=ev.id, ambassador_id=self.ba.id
                ).count
            )()
            assert aj_count == 1
            rates2 = await sync_to_async(rate_map)([ev.id])
            assert rates2[(ev.id, self.ba.id)] == 30.0

        @pytest.mark.asyncio
        async def test_non_admin_and_invalid_rates_rejected(self):
            ev, _ = await sync_to_async(self._create_shift)(
                name="Protected Shift", ba=self.ba, with_job_rate=None
            )

            for non_admin in (self.client_user, self.ba_user):
                res = await self._execute_mutation(
                    SET_SHIFT_PAYROLL_RATE_MUTATION,
                    {
                        "eventUuid": str(ev.uuid),
                        "ambassadorUuid": str(self.ba.uuid),
                        "hourlyRate": 25.0,
                    },
                    user=non_admin,
                )
                assert res.errors is not None

            for bad_rate in (0.0, -15.0, 500.01, 3000.0):
                res = await self._execute_mutation(
                    SET_SHIFT_PAYROLL_RATE_MUTATION,
                    {
                        "eventUuid": str(ev.uuid),
                        "ambassadorUuid": str(self.ba.uuid),
                        "hourlyRate": bad_rate,
                    },
                    user=self.admin,
                )
                assert res.errors is not None

            rates = await sync_to_async(rate_map)([ev.id])
            assert (ev.id, self.ba.id) not in rates
