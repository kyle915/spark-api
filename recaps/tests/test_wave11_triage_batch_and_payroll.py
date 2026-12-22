"""Wave 11 unit + SQL compilation tests for clock_punches, O(1) triage/check
batching, ops_clean_queue monkeypatch fallback, and 0-punch payroll/hours_check."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid as uuid_lib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from django.db.models import Prefetch, Sum

from ambassadors.models import AmbassadorEvent, Attendance
from events.models import Product
from events.payroll import PayrollQueries, _shift_rows_for_bookings
from hours_check import facts as hc_facts
from hours_check import rules as hc_rules
from hours_check.thresholds import DEFAULTS as HC_DEFAULTS
from recaps import models as recap_models
from recaps.ops_clean_queue import build_ops_clean_recap_queue
from recaps.recap_review_checks import (
    CHECK_CODES,
    MAX_REVIEW_FLAG_BATCH,
    STAFF_ONLY_CODES,
    _all_na,
    _check_clock_punches,
    _evaluate_checks,
    _Facts,
    flagged_review_checks_for_ids,
)
from recaps.review_triage import (
    LABEL_CLEAN,
    LABEL_NEEDS_EYES,
    recap_review_triage_for_ids,
)


def _punch(kind: str, when: dt.datetime):
    return SimpleNamespace(clock_time=when, source=SimpleNamespace(name=kind))


def _base_facts(**overrides) -> _Facts:
    f = _Facts()
    f.exists = True
    f.ambassador_id = 42
    f.event = SimpleNamespace(
        id=99,
        start_time=dt.datetime(2026, 12, 11, 11, 0, tzinfo=dt.timezone.utc),
        end_time=dt.datetime(2026, 12, 11, 15, 0, tzinfo=dt.timezone.utc),
        new_end_time=None,
        coordinates=None,
        event_type=None,
    )
    f.tenant = SimpleNamespace(
        id=7,
        checkin_photo_buckets=[],
        checkin_timesheet_only=False,
    )
    f.has_booking = True
    f.is_third_party = False
    f.source_label = ""
    f.submit_checks = None
    f.tenant_has_receipt_category = False
    f.receipt_readings = (0, [])
    for k, v in overrides.items():
        setattr(f, k, v)
    return f


# ── Item 1: _check_clock_punches & STAFF_ONLY_CODES ─────────────────────────


def test_clock_punches_registered_and_staff_only():
    assert "clock_punches" in CHECK_CODES
    assert "clock_punches" in STAFF_ONLY_CODES
    assert any(c["code"] == "clock_punches" for c in _all_na())


def test_clock_punches_na_for_unbooked_third_party_source_recap_only_and_timesheet():
    # Missing ambassador or event
    assert _check_clock_punches(_base_facts(ambassador_id=None), [])["status"] == "na"
    assert _check_clock_punches(_base_facts(event=None), [])["status"] == "na"

    # Unbooked test fixture (no attendance, no booking, no reportedStart)
    unbooked = _base_facts(has_booking=False, submit_checks=None)
    assert _check_clock_punches(unbooked, [])["status"] == "na"

    # Third-party agency filing
    third_party = _base_facts(is_third_party=True)
    assert _check_clock_punches(third_party, [])["status"] == "na"

    # Team-link / source_label filing
    team_link = _base_facts(source_label="Submitted by Torch team")
    assert _check_clock_punches(team_link, [])["status"] == "na"

    # Recap-only check-in mode
    recap_only = _base_facts(submit_checks={"clockAtSubmit": {"recapOnly": True}})
    assert _check_clock_punches(recap_only, [])["status"] == "na"

    # Timesheet-only tenant
    ts_tenant = SimpleNamespace(
        id=8, checkin_photo_buckets=[], checkin_timesheet_only=True
    )
    assert _check_clock_punches(_base_facts(tenant=ts_tenant), [])["status"] == "na"


def test_clock_punches_flags_zero_punches_with_and_without_ba_reported_times():
    booked_zero = _base_facts(has_booking=True)
    res = _check_clock_punches(booked_zero, [])
    assert res["code"] == "clock_punches"
    assert res["label"] == "Clock punches"
    assert res["status"] == "flag"
    assert res["detail"] == "No check-in or check-out recorded (0h on timesheet)"

    reported = _base_facts(
        has_booking=False,
        submit_checks={
            "clockAtSubmit": {
                "reportedStart": "11:00",
                "reportedEnd": "15:00",
                "note": "phone died",
            }
        },
    )
    res_rep = _check_clock_punches(reported, [])
    assert res_rep["status"] == "flag"
    assert res_rep["detail"] == (
        "No check-in or check-out recorded (0h on timesheet) "
        "· BA reported 11:00–15:00 (phone died)"
    )


def test_clock_punches_flags_open_clock_in_and_passes_complete_pair():
    t0 = dt.datetime(2026, 12, 11, 11, 0, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 12, 11, 15, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 11, 16, 0, tzinfo=dt.timezone.utc)

    facts = _base_facts()
    open_shift = _check_clock_punches(facts, [_punch("clock_in", t0)])
    assert open_shift["status"] == "flag"
    assert open_shift["detail"] == "Checked in with no check-out recorded yet"

    reopened = _check_clock_punches(
        facts,
        [_punch("clock_in", t0), _punch("clock_out", t1), _punch("clock_in", t2)],
    )
    assert reopened["status"] == "flag"
    assert reopened["detail"] == "Checked in with no check-out recorded yet"

    complete = _check_clock_punches(
        facts,
        [_punch("clock_in", t0), _punch("clock_out", t1)],
    )
    assert complete["status"] == "pass"
    assert complete["detail"] == "Check-in and check-out recorded"


def test_evaluate_checks_hides_clock_punches_from_client_views():
    facts = _base_facts(has_booking=True)
    client_checks = _evaluate_checks(1, True, facts, [], include_staff_only=False)
    staff_checks = _evaluate_checks(1, True, facts, [], include_staff_only=True)

    assert all(c["code"] != "clock_punches" for c in client_checks)
    staff_by_code = {c["code"]: c for c in staff_checks}
    assert staff_by_code["clock_punches"]["status"] == "flag"


# ── Item 4: Batching, max_batch, and ops_clean_queue monkeypatch guard ──────


def test_flagged_review_checks_for_ids_honors_max_batch_and_staff_flag():
    ids = list(range(1, 65))
    fake_facts = {rid: _base_facts(has_booking=True) for rid in ids}
    fake_att = {rid: [] for rid in ids}

    with patch(
        "recaps.recap_review_checks._gather_many",
        return_value=(fake_facts, fake_att),
    ) as gather_mock:
        default_res = flagged_review_checks_for_ids(
            ids, is_custom=True, include_staff_only=True
        )
        assert len(default_res) == MAX_REVIEW_FLAG_BATCH
        assert gather_mock.call_count == 1

        big_res = flagged_review_checks_for_ids(
            ids, is_custom=True, include_staff_only=True, max_batch=64
        )
        assert len(big_res) == 64
        assert all(
            any(item["code"] == "clock_punches" for item in big_res[rid])
            for rid in ids
        )

        client_res = flagged_review_checks_for_ids(
            ids[:5], is_custom=True, include_staff_only=False, max_batch=5
        )
        assert all(
            all(item["code"] != "clock_punches" for item in client_res[rid])
            for rid in ids[:5]
        )


def test_recap_review_triage_for_ids_honors_max_batch_in_single_pass():
    ids = list(range(1, 61))
    fake_facts = {rid: _base_facts(has_booking=(rid % 2 == 0)) for rid in ids}
    fake_att = {rid: [] for rid in ids}

    with patch(
        "recaps.review_triage._gather_many",
        return_value=(fake_facts, fake_att),
    ) as gather_mock, patch(
        "recaps.review_triage._staff_flag_reasons_for_ids",
        return_value={1: [{"code": "staff_flag:dup", "label": "Dup", "source": "staff_flag"}]},
    ), patch(
        "recaps.review_triage._photo_score_reasons_for_ids",
        return_value={},
    ), patch(
        "recaps.review_triage._shelf_reasons_for_ids",
        return_value={},
    ):
        result = recap_review_triage_for_ids(ids, is_custom=True, max_batch=60)

    assert len(result) == 60
    assert gather_mock.call_count == 1
    assert result[1]["label"] == LABEL_NEEDS_EYES
    assert result[2]["label"] == LABEL_NEEDS_EYES
    assert result[3]["label"] == LABEL_CLEAN


def test_ops_clean_queue_uses_batch_by_default_and_respects_monkeypatch():
    now = dt.datetime(2026, 12, 11, 18, 0, tzinfo=dt.timezone.utc)
    u1, u2 = uuid_lib.uuid4(), uuid_lib.uuid4()

    class _SliceableRows:
        def __init__(self, rows):
            self._rows = rows

        def values_list(self, *_args):
            return self._rows

    fake_tenants = MagicMock()
    fake_tenants.values_list.return_value = [(10, "Torch THC")]
    fake_active = MagicMock()
    fake_active.filter.return_value = fake_tenants

    # 1) Default path calls recap_review_triage_for_ids in one batch with max_batch=len(pks)
    batch_calls: list[tuple[list[int], bool, int]] = []

    def _fake_batch(pks, is_custom=False, *, max_batch=50):
        batch_calls.append((list(pks), bool(is_custom), int(max_batch)))
        return {
            101: {"label": LABEL_CLEAN, "reasons": []},
            102: {"label": LABEL_NEEDS_EYES, "reasons": [{"code": "clock_punches"}]},
        }

    with patch(
        "recaps.ops_clean_queue.pending_custom_tenant_rollup_qs",
        return_value=[{"tenant_id": 10, "total": 2, "oldest": now - dt.timedelta(days=2)}],
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_tenant_rollup_qs",
        return_value=[],
    ), patch(
        "recaps.ops_clean_queue.Tenant.active",
        return_value=fake_active,
    ), patch(
        "recaps.ops_clean_queue.pending_custom_recaps_for_tenant_qs",
        return_value=_SliceableRows([(101, u1), (102, u2)]),
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_recaps_for_tenant_qs",
        return_value=_SliceableRows([]),
    ), patch(
        "recaps.ops_clean_queue.recap_review_triage_for_ids",
        side_effect=_fake_batch,
    ):
        groups = build_ops_clean_recap_queue(now=now)

    assert len(groups) == 1
    assert groups[0].clean_count == 1
    assert groups[0].needs_eyes_count == 1
    assert batch_calls == [([101, 102], True, 2)]

    # 2) Monkeypatch path: patching recaps.ops_clean_queue.recap_review_triage still works
    single_calls: list[tuple[int, bool]] = []

    def _fake_single(rid, is_custom=False):
        single_calls.append((int(rid), bool(is_custom)))
        return {"label": LABEL_CLEAN, "reasons": []}

    with patch(
        "recaps.ops_clean_queue.pending_custom_tenant_rollup_qs",
        return_value=[{"tenant_id": 10, "total": 2, "oldest": now - dt.timedelta(days=2)}],
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_tenant_rollup_qs",
        return_value=[],
    ), patch(
        "recaps.ops_clean_queue.Tenant.active",
        return_value=fake_active,
    ), patch(
        "recaps.ops_clean_queue.pending_custom_recaps_for_tenant_qs",
        return_value=_SliceableRows([(101, u1), (102, u2)]),
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_recaps_for_tenant_qs",
        return_value=_SliceableRows([]),
    ), patch(
        "recaps.ops_clean_queue.recap_review_triage",
        side_effect=_fake_single,
    ):
        patched_groups = build_ops_clean_recap_queue(now=now)

    assert patched_groups[0].clean_count == 2
    assert single_calls == [(101, True), (102, True)]


def test_bulk_approve_clean_recaps_uses_batched_triage_max_batch_100():
    import strawberry

    from recaps import inputs as recap_inputs
    from recaps.mutations import RecapMutationService

    svc = RecapMutationService.with_input(
        recap_inputs.BulkApproveCleanRecapsInput(
            tenant_id=strawberry.ID("10"), limit=75
        )
    )
    svc.user = SimpleNamespace(id=1, is_authenticated=True)

    custom_qs = MagicMock()
    custom_qs.order_by.return_value.values_list.return_value = [101, 102]
    legacy_qs = MagicMock()
    legacy_qs.order_by.return_value.values_list.return_value = [201]

    triage_calls: list[tuple[list[int], bool, int]] = []

    def _fake_batch_triage(pks, is_custom=False, *, max_batch=50):
        triage_calls.append((list(pks), bool(is_custom), int(max_batch)))
        if is_custom:
            return {
                101: {"label": LABEL_CLEAN, "reasons": []},
                102: {"label": LABEL_NEEDS_EYES, "reasons": [{"code": "clock_punches"}]},
            }
        return {201: {"label": LABEL_CLEAN, "reasons": []}}

    approved_custom: list[str] = []
    approved_legacy: list[str] = []

    async def _ok_auth(*_a, **_kw):
        return None

    async def _approve_custom(self_svc):
        approved_custom.append(str(self_svc.input.id))

    async def _approve_legacy(self_svc):
        approved_legacy.append(str(self_svc.input.id))

    with patch.object(
        RecapMutationService, "_caller_is_admin", new=AsyncMock(return_value=True)
    ), patch.object(
        RecapMutationService,
        "_assert_caller_authorized_for_recap_tenant",
        side_effect=_ok_auth,
    ), patch(
        "recaps.mutations.models.CustomRecap.objects.filter",
        return_value=custom_qs,
    ), patch(
        "recaps.mutations.models.Recap.objects.filter",
        return_value=legacy_qs,
    ), patch(
        "recaps.review_triage.recap_review_triage_for_ids",
        side_effect=_fake_batch_triage,
    ), patch.object(
        RecapMutationService, "approve_custom_recap", _approve_custom
    ), patch.object(
        RecapMutationService, "approve_recap", _approve_legacy
    ):
        approved_n, skipped_n, errors = asyncio.run(svc.bulk_approve_clean_recaps())

    assert approved_n == 2
    assert skipped_n == 1
    assert errors == []
    assert approved_custom == ["101"]
    assert approved_legacy == ["201"]
    assert triage_calls == [([101, 102], True, 100), ([201], False, 100)]


# ── Item 1: events/payroll.py 0-punch unverified_hours & hours_check/facts ─


def test_payroll_zero_punch_shift_sets_estimated_and_unverified_hours_flag():
    amb_uuid = uuid_lib.uuid4()
    ev_uuid = uuid_lib.uuid4()
    ba_user = SimpleNamespace(
        id=501, first_name="Alex", last_name="Rivera", email="alex@test.com", phone=""
    )
    amb = SimpleNamespace(
        id=77, uuid=amb_uuid, user_id=501, user=ba_user, phone="555-0100"
    )
    tenant = SimpleNamespace(id=12, name="Brand Co", default_mileage_rate=None)
    ev = SimpleNamespace(
        id=88,
        uuid=ev_uuid,
        name="Walkup Demo",
        tenant_id=12,
        tenant=tenant,
        date=dt.datetime(2026, 12, 11, 18, 0, tzinfo=dt.timezone.utc),
        start_time=None,
        end_time=None,
        address="123 Main St",
        timezone=None,
        coordinates=None,
        mileage_rate=None,
        ambassadors_events=SimpleNamespace(
            all=lambda: [SimpleNamespace(is_approved=True, ambassador=amb)]
        ),
    )
    booking = SimpleNamespace(event_id=88, event=ev, ambassador_id=77, ambassador=amb)

    # 1) _shift_rows_for_bookings marks 0-punch unscheduled shift as estimated=True
    empty_qs = MagicMock()
    empty_qs.values.return_value.annotate.return_value = []
    empty_att_qs = MagicMock()
    empty_att_qs.order_by.return_value.values_list.return_value = []
    with patch("ambassadors.attendance_hours.clock_facts", return_value={}), patch(
        "ambassadors.attendance_hours.rate_map", return_value={(88, 77): 25.0}
    ), patch(
        "ambassadors.models.ShiftExtensionRequest.objects.filter",
        return_value=empty_qs,
    ), patch(
        "ambassadors.models.PayableMileageClaim.objects.filter",
        return_value=empty_qs,
    ), patch(
        "ambassadors.models.MileageSession.objects.filter",
        return_value=empty_qs,
    ), patch(
        "ambassadors.models.Attendance.objects.filter",
        return_value=empty_att_qs,
    ):
        shift_rows = _shift_rows_for_bookings([booking])

    assert len(shift_rows) == 1
    assert shift_rows[0].hours is None
    assert shift_rows[0].estimated is True

    # 2) payroll_timesheet increments estimated_shifts & adds "unverified_hours" flag
    fake_ev_qs = MagicMock()
    fake_ev_qs.select_related.return_value.prefetch_related.return_value.order_by.return_value = [
        ev
    ]
    fake_info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=1)))
    )

    async def _fake_access(_user):
        return (True, None)

    with patch("events.payroll._accessible_tenants", side_effect=_fake_access), patch(
        "events.payroll.Event.objects.filter", return_value=fake_ev_qs
    ), patch("ambassadors.attendance_hours.clock_facts", return_value={}), patch(
        "ambassadors.attendance_hours.rate_map", return_value={(88, 77): 25.0}
    ), patch(
        "ambassadors.models.Attendance.objects.filter", return_value=empty_att_qs
    ), patch(
        "events.payroll.compute_payroll_extras", return_value={}
    ), patch(
        "events.models.PayrollApproval.objects.filter", return_value=[]
    ):
        sheet = asyncio.run(
            PayrollQueries().payroll_timesheet(
                fake_info, start_date="2026-12-11", end_date="2026-12-11"
            )
        )

    assert len(sheet.rows) == 1
    row = sheet.rows[0]
    assert row.hours == 0.0
    assert row.estimated_shifts == 1
    assert "unverified_hours" in row.flags
    assert row.needs_review is True


def test_hours_check_facts_marks_shift_over_when_recap_filed_and_not_on_clock():
    now = dt.datetime(2026, 12, 11, 18, 0, tzinfo=dt.timezone.utc)
    today = now.date()

    def _make_booking(ev_id: int, amb_id: int):
        u = SimpleNamespace(
            id=1000 + amb_id, first_name="Sam", last_name="BA", email="sam@test.com"
        )
        amb = SimpleNamespace(id=amb_id, uuid=uuid_lib.uuid4(), user=u)
        ev = SimpleNamespace(
            id=ev_id,
            uuid=uuid_lib.uuid4(),
            name=f"Event {ev_id}",
            tenant_id=5,
            date=now,
            start_time=None,
            end_time=None,
            new_end_time=None,
            coordinates=None,
            timezone=None,
        )
        return SimpleNamespace(
            id=ev_id, event=ev, ambassador=amb, source="walkup"
        )

    # Shift 1: same-day, 0 punches, recap filed -> shift_over=True -> unverified_hours fires!
    # Shift 2: same-day, 0 punches, NO recap -> shift_over=False -> stays quiet!
    # Shift 3: same-day, clocked in (still on clock), recap filed -> shift_over=False!
    b1 = _make_booking(1, 11)
    b2 = _make_booking(2, 12)
    b3 = _make_booking(3, 13)

    booking_qs = MagicMock()
    booking_qs.select_related.return_value.order_by.return_value = [b1, b2, b3]

    empty_vl = MagicMock()
    empty_vl.values_list.return_value = []
    empty_vl.values.return_value.annotate.return_value.values_list.return_value = []
    empty_vl.order_by.return_value = []

    empty_ping_qs = MagicMock()
    empty_ping_qs.values_list.return_value.distinct.return_value = []

    custom_recap_qs = MagicMock()
    custom_recap_qs.values_list.return_value = [
        (1, 11, now - dt.timedelta(minutes=5)),
        (3, 13, now - dt.timedelta(minutes=2)),
    ]

    punches = [
        (3, 13, "clock_in", now - dt.timedelta(hours=1), None, None, None, None, None)
    ]

    with patch(
        "ambassadors.models.AmbassadorEvent.objects.filter", return_value=booking_qs
    ), patch("hours_check.facts._punch_rows", return_value=punches), patch(
        "hours_check.facts._venue_positions", return_value={}
    ), patch(
        "ambassadors.models.ShiftExtensionRequest.objects.filter",
        return_value=empty_vl,
    ), patch(
        "recaps.models.CustomRecap.objects.filter", return_value=custom_recap_qs
    ), patch(
        "recaps.models.Recap.objects.filter", return_value=empty_vl
    ), patch(
        "ambassadors.models.LocationPing.objects.filter", return_value=empty_ping_qs
    ), patch(
        "ambassadors.models.MileageSession.objects.filter", return_value=empty_vl
    ), patch(
        "ambassadors.models.PayableMileageClaim.objects.filter", return_value=empty_vl
    ), patch(
        "ambassadors.models.CheckinStoreChange.objects.filter", return_value=empty_vl
    ), patch("hours_check.facts._attach_other_shifts"):
        by_tenant = hc_facts.gather_many([5], today, today, now=now)

    shifts = {sf.event_id: sf for sf in by_tenant[5]}
    assert shifts[1].has_recap is True
    assert shifts[1].on_the_clock is False
    assert shifts[1].shift_over is True
    flag_1 = hc_rules.unverified_hours(shifts[1], HC_DEFAULTS)
    assert flag_1 is not None and flag_1.code == "unverified_hours"

    assert shifts[2].has_recap is False
    assert shifts[2].shift_over is False
    assert hc_rules.no_recap(shifts[2], HC_DEFAULTS) is None
    assert hc_rules.unverified_hours(shifts[2], HC_DEFAULTS) is None

    assert shifts[3].has_recap is True
    assert shifts[3].on_the_clock is True
    assert shifts[3].shift_over is False


# ── ORM SQL Compilation Sanity Check (catches FieldErrors before deploy) ───


def test_wave11_bulk_orm_queries_compile_cleanly():
    queries = [
        recap_models.CustomRecap.objects.filter(id__in=[1, 2])
        .select_related(
            "event",
            "tenant",
            "custom_recap_template",
            "event__event_type",
            "event__tenant",
            "ambassador",
        )
        .prefetch_related(
            Prefetch(
                "custom_recap_files",
                queryset=recap_models.CustomRecapFile.objects.select_related(
                    "file_recap_category",
                    "receipt_reading",
                ),
            )
        ),
        recap_models.CustomRecapFile.objects.filter(custom_recap_id__in=[1, 2]).select_related(
            "file_recap_category", "receipt_reading"
        ),
        recap_models.CustomFieldValue.objects.filter(custom_recap_id__in=[1, 2]).select_related(
            "custom_field", "custom_field__custom_field_type"
        ),
        recap_models.CustomRecapProductSample.objects.filter(
            custom_recap_id__in=[1, 2]
        ).select_related("product", "product__product_type"),
        Product.objects.filter(tenant_id__in=[1])
        .select_related("product_type")
        .order_by("product_type__name", "name"),
        recap_models.FileRecapCategory.objects.filter(
            tenant_id__in=[1], name__iregex=r"receipt|product spend|expense"
        ).values_list("tenant_id", flat=True),
        Attendance.objects.filter(event_id__in=[1], ambassador_id__in=[2])
        .select_related("source")
        .order_by("clock_time"),
        AmbassadorEvent.objects.filter(event_id__in=[1], ambassador_id__in=[2]).values_list(
            "event_id", "ambassador_id"
        ),
        recap_models.Recap.objects.filter(id__in=[1, 2])
        .select_related("event", "event__event_type", "event__tenant", "ambassador")
        .prefetch_related(
            Prefetch(
                "recap_files",
                queryset=recap_models.RecapFile.objects.select_related(
                    "file_recap_category"
                ),
            ),
            "consumer_feedback",
            "account_feedback",
        ),
        recap_models.ConsumerEngagements.objects.filter(recap_id__in=[1, 2])
        .values("recap_id")
        .annotate(total=Sum("total_consumer")),
        recap_models.ProductSamples.objects.filter(recap_id__in=[1, 2])
        .values("recap_id")
        .annotate(total=Sum("quantity")),
        recap_models.RecapFlag.objects.filter(
            custom_recap_id__in=[1, 2], resolved_at__isnull=True
        )
        .order_by("id")
        .values_list("custom_recap_id", "kind", "explanation"),
        recap_models.RecapPhotoScore.objects.filter(
            custom_recap_file__custom_recap_id__in=[1, 2]
        ).values_list(
            "custom_recap_file__custom_recap_id",
            "status",
            "skip_reason",
            "score",
            "kind",
        ),
        recap_models.CustomRecapFile.objects.filter(
            custom_recap_id__in=[1, 2]
        ).select_related("shelf_reading", "shelf_correction"),
    ]
    for qs in queries:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert sql.startswith("SELECT ")
