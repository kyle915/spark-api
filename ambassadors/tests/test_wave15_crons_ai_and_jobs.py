"""Wave 15 Track B2 unit, SQL-compilation, and PostgreSQL CI integration tests.

Covers:
1. Item #2B — `ambassadors/shift_sms.py` & `ambassadors/draft_reminders.py`:
   - O(1) batched ORM preloading (zero per-shift / per-draft N+1 queries).
   - Per-run Quo opt-out lookup memoization keyed by normalized E.164 phone.
   - PostgreSQL advisory locks (`shift_sms_dispatch`, `walkup_draft_reminders`).
   - Atomic conditional claim on `WalkupRecapDraft.reminder_sent_at` with rollback on failure.
2. Item #4B — `spark_mcp/tools.py`, `brand_chat/admin_ops_tools.py`, `brand_chat/tools.py`:
   - `get_activation_plan_pacing`: distributor/agency spend isolation + all 10 Wave 14 goal forecast fields.
   - `get_period_change_drivers`: Wave 14 `conversion_delta_pts` & structured ranked `drivers`.
   - `ops_ba_schedule_conflicts`: admin-only registration, cross-brand double-bookings,
     <30m tight turnarounds, >=40h weekly overtime.
   - `ops_recap_sla_breaches` & `ops_unstaffed_weekend_shifts`: `custom_filed_q`/`legacy_filed_q`
     accuracy and full-queryset totals (no cap at 40/30/25).
3. Item #5A — `jobs/inputs.py` & `jobs/mutations.py`:
   - Zero-migration `UpdateJobInput` `hourlyRate` & `totalHours` GraphQL SDL + validation bounds.
   - Non-mutating tenant-scoped Hourly `Rate` creation + matching `AmbassadorJob` rate sync.
   - `totalHours` persistence + `end_date` calculation when `end_date` is not explicitly changed.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from django.conf import settings as django_settings
from django.db.models import Q
from django.db.models.query import QuerySet
from django.test import override_settings
from django.utils import timezone
from graphql import GraphQLError

from ambassadors import draft_reminders, shift_sms
from ambassadors.models import AmbassadorEvent, ShiftSms, WalkupRecapDraft
from brand_chat import admin_ops_tools, tools as chat_tools
from config.schema_client import schema_clients
from config.schema_spark import schema_spark
from events.models import ActivationPlan, Event, Request
from jobs import inputs as job_inputs, models as job_models, mutations as job_mutations
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import CustomRecap, PlanRecapLink, Recap
from spark_mcp import tools as mcp_tools

_IS_SQLITE = "sqlite3" in str(
    (django_settings.DATABASES.get("default") or {}).get("ENGINE", "")
)
_REQUIRES_POSTGRES = pytest.mark.skipif(
    _IS_SQLITE,
    reason="Full migration DB tests require PostgreSQL (ArrayField default=list).",
)


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests(request):
    """Allow fast unit & SQL-compilation tests to run locally on SQLite without migrations."""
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
    """Minimal chainable QuerySet double for fast SQLite-safe unit tests."""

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

    def annotate(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def distinct(self, *args, **kwargs):
        return self

    def only(self, *args, **kwargs):
        return self

    def values(self, *args, **kwargs):
        return self

    def values_list(self, *args, **kwargs):
        return self

    def count(self):
        return len(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def exists(self):
        return bool(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __getitem__(self, item):
        return self._rows[item]


@contextmanager
def _locked_out(_name: str):
    yield False


@contextmanager
def _lock_acquired(_name: str):
    yield True


def _ctx(
    *,
    tenant_id: int = 42,
    tenant_name: str = "Wave 15 Brand",
    user_id: int = 9,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> mcp_tools.ToolContext:
    return mcp_tools.ToolContext(
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        user_id=user_id,
        connection=None,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )


# ─── 1. Fast ORM SQL-compilation check (<1s on SQLite) ──────────────────────


def test_wave15_orm_queries_compile_cleanly():
    """Compile every new/modified ORM query across crons, MCP, admin ops, and jobs."""
    compiled: list[str] = []

    def _compile(qs: QuerySet) -> str:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()
        compiled.append(sql)
        return sql

    def _fake_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            _compile(self)
            self._result_cache = []

    def _fake_count(self: QuerySet) -> int:
        _compile(self)
        return 0

    def _fake_first(self: QuerySet):
        _compile(self)
        return None

    # Direct query compilation checks for batched cron & job helpers.
    direct_querysets = [
        CustomRecap.objects.filter(event_id__in=[1, 2], ambassador_id__in=[10, 20])
        .filter(custom_filed_q())
        .values_list("ambassador_id", "event_id"),
        Recap.objects.filter(event_id__in=[1, 2], ambassador_id__in=[10, 20])
        .filter(legacy_filed_q())
        .values_list("ambassador_id", "event_id"),
        AmbassadorEvent.objects.filter(
            event_id__in=[1, 2], ambassador_id__in=[10, 20], is_approved=True
        ).values_list("ambassador_id", "event_id"),
        ShiftSms.objects.filter(
            kind__in=["pre_shift", "recap_due"],
            ambassador_id__in=[10, 20],
            event_id__in=[1, 2],
        ).order_by("id"),
        WalkupRecapDraft.objects.filter(id=1, reminder_sent_at__isnull=True),
        job_models.AmbassadorJob.objects.filter(job_id=1).filter(
            Q(rate__isnull=True) | Q(rate_id=5)
        ),
        job_models.RateType.objects.filter(tenant_id=1, name__iexact="hourly").order_by(
            "id"
        ),
        job_models.Rate.objects.filter(
            tenant_id=1, rate_type_id=2, amount=Decimal("32.50")
        ).order_by("id"),
    ]
    for qs in direct_querysets:
        _compile(qs)

    # Execute real admin ops tools and scoped MCP plan pacing with compiled SQL interception.
    ctx_plain = _ctx()
    ctx_scoped = _ctx(states=["TX"], chains=["Sprouts"], distributor_ids=[7])
    with (
        patch.object(QuerySet, "_fetch_all", _fake_fetch),
        patch.object(QuerySet, "count", _fake_count),
        patch.object(QuerySet, "first", _fake_first),
        patch(
            "recaps.report_types._build_tenant_goals",
            return_value=SimpleNamespace(year=2026, items=[]),
        ),
    ):
        for fn in (
            admin_ops_tools.ops_unstaffed_weekend_shifts,
            admin_ops_tools.ops_recap_sla_breaches,
            admin_ops_tools.ops_ba_schedule_conflicts,
        ):
            payload, cnt = fn(ctx_plain, {})
            assert isinstance(payload, dict)
            assert isinstance(cnt, int)

        pacing_payload, _ = mcp_tools.get_activation_plan_pacing(ctx_scoped, {})
        assert pacing_payload["consolidated_spend_hidden"] is True

    assert len(compiled) >= 18
    assert any("distributor_id" in sql for sql in compiled)
    assert any("submitted_at" in sql for sql in compiled)
    assert any("submited_at" in sql for sql in compiled)


# ─── 2. Item #2B: shift_sms O(1) batching, opt-out memoization & lock ───────


@override_settings(
    SHIFT_SMS_ENABLED=True,
    QUO_API_KEY="test-key",
    QUO_FROM_NUMBER="+17755550100",
    SHIFT_SMS_EVENTS_FROM="",
)
def test_shift_sms_o1_batching_memoizes_quo_opt_out_and_preloads_training():
    now = datetime(2026, 12, 12, 14, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(
        id=10,
        name="Apex Drink",
        checkin_code="APX-1",
        checkin_photos_only=False,
        checkin_timesheet_only=False,
    )
    ba1_a = SimpleNamespace(
        id=101,
        phone="(606) 448-9015",
        sms_opt_out=False,
        user=SimpleNamespace(first_name="Dana", email="dana@example.com"),
    )
    # Same phone number formatted differently — must share the same memo key!
    ba1_b = SimpleNamespace(
        id=101,
        phone="1-606-448-9015",
        sms_opt_out=False,
        user=SimpleNamespace(first_name="Dana", email="dana@example.com"),
    )
    ev1 = SimpleNamespace(
        id=501,
        tenant_id=10,
        tenant=tenant,
        name="12/12/2026 - Whole Foods Austin · Retail",
        start_time=now + timedelta(minutes=60),
        end_time=now + timedelta(hours=5),
        timezone=None,
    )
    ev2 = SimpleNamespace(
        id=502,
        tenant_id=10,
        tenant=tenant,
        name="12/12/2026 - Sprouts Austin · Retail",
        start_time=now + timedelta(minutes=90),
        end_time=now + timedelta(hours=6),
        timezone=None,
    )
    ev3 = SimpleNamespace(
        id=503,
        tenant_id=10,
        tenant=tenant,
        name="12/11/2026 - Central Market · Retail",
        start_time=now - timedelta(hours=5),
        end_time=now - timedelta(hours=1),
        timezone=None,
    )

    opt_out_calls: list[str] = []
    sent_messages: list[dict] = []

    def fake_opted_out(phone: str) -> bool:
        opt_out_calls.append(phone)
        return False

    def fake_send(*, to: str, body: str) -> str:
        sent_messages.append({"to": to, "body": body})
        return f"msg-{len(sent_messages)}"

    created_rows: list[SimpleNamespace] = []

    def fake_create(**kwargs):
        row = SimpleNamespace(
            id=len(created_rows) + 1,
            kind=kwargs["kind"],
            ambassador_id=kwargs["ambassador"].id,
            event_id=kwargs["event"].id,
            status=ShiftSms.STATUS_PENDING,
            attempts=1,
        )
        created_rows.append(row)
        return row

    shift_sms_filter_mock = MagicMock()
    shift_sms_filter_mock.return_value.order_by.return_value = []
    shift_sms_filter_mock.return_value.update.return_value = 1

    with (
        patch("digest.cron_views.cron_advisory_lock", _lock_acquired),
        patch(
            "ambassadors.shift_sms._pre_shift_candidates",
            return_value=[
                (ShiftSms.KIND_PRE_SHIFT, ba1_a, ev1),
                (ShiftSms.KIND_PRE_SHIFT, ba1_b, ev2),
            ],
        ),
        patch(
            "ambassadors.shift_sms._recap_candidates",
            return_value=[(ShiftSms.KIND_RECAP_DUE, ba1_a, ev3)],
        ),
        patch(
            "ambassadors.shift_sms._preload_training_urls_for_pre_shift",
            return_value={(10, 101): "https://client.igniteproductions.co/training/APX-QUIZ"},
        ) as preload_training_mock,
        patch("academy.readiness.cert_status_for_ba") as per_shift_cert_mock,
        patch.object(ShiftSms.objects, "filter", shift_sms_filter_mock),
        patch.object(ShiftSms.objects, "create", side_effect=fake_create),
    ):
        res = shift_sms.send_shift_sms(
            now=now, send=fake_send, opted_out=fake_opted_out
        )

    assert res["sent"] == 3
    assert len(sent_messages) == 3
    # Quo opt-out check was memoized across all 3 shifts sharing +16064489015!
    assert opt_out_calls == ["+16064489015"]
    # Training check was batch-preloaded; per-shift cert_status_for_ba was NEVER called.
    preload_training_mock.assert_called_once()
    per_shift_cert_mock.assert_not_called()
    assert "Brand check: https://client.igniteproductions.co/training/APX-QUIZ" in sent_messages[0]["body"]
    assert "Brand check:" not in sent_messages[2]["body"]


@override_settings(
    SHIFT_SMS_ENABLED=True,
    QUO_API_KEY="test-key",
    QUO_FROM_NUMBER="+17755550100",
    SHIFT_SMS_EVENTS_FROM="",
)
def test_shift_sms_memoizes_opt_out_true_and_error_across_multiple_shifts():
    now = datetime(2026, 12, 12, 14, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(id=10, name="Apex", checkin_code="APX-1", checkin_photos_only=False)
    ba = SimpleNamespace(
        id=201,
        phone="(512) 555-0199",
        sms_opt_out=False,
        user=SimpleNamespace(first_name="Alex", email="alex@example.com"),
    )
    ev1 = SimpleNamespace(id=601, tenant_id=10, tenant=tenant, name="Store A", start_time=now + timedelta(minutes=30), timezone=None)
    ev2 = SimpleNamespace(id=602, tenant_id=10, tenant=tenant, name="Store B", start_time=now + timedelta(minutes=45), timezone=None)

    # Case 1: opted_out returns True -> 1 lookup, 1 _record_opt_out, 2 skips.
    calls_true: list[str] = []
    with (
        patch("digest.cron_views.cron_advisory_lock", _lock_acquired),
        patch("ambassadors.shift_sms._pre_shift_candidates", return_value=[(ShiftSms.KIND_PRE_SHIFT, ba, ev1), (ShiftSms.KIND_PRE_SHIFT, ba, ev2)]),
        patch("ambassadors.shift_sms._recap_candidates", return_value=[]),
        patch("ambassadors.shift_sms._preload_training_urls_for_pre_shift", return_value={(10, 201): ""}),
        patch("ambassadors.shift_sms._record_opt_out") as rec_opt_mock,
        patch.object(ShiftSms.objects, "filter", return_value=_FakeQS([])),
    ):
        res = shift_sms.send_shift_sms(
            now=now,
            send=lambda **_: "x",
            opted_out=lambda p: (calls_true.append(p) or True),
        )
    assert res["skipped_opt_out"] == 2
    assert res["sent"] == 0
    assert calls_true == ["+15125550199"]
    rec_opt_mock.assert_called_once()

    # Case 2: opted_out raises -> 1 lookup, both shifts held.
    ba.sms_opt_out = False
    calls_err: list[str] = []

    def _boom(p: str) -> bool:
        calls_err.append(p)
        raise OSError("quo down")

    with (
        patch("digest.cron_views.cron_advisory_lock", _lock_acquired),
        patch("ambassadors.shift_sms._pre_shift_candidates", return_value=[(ShiftSms.KIND_PRE_SHIFT, ba, ev1), (ShiftSms.KIND_PRE_SHIFT, ba, ev2)]),
        patch("ambassadors.shift_sms._recap_candidates", return_value=[]),
        patch("ambassadors.shift_sms._preload_training_urls_for_pre_shift", return_value={(10, 201): ""}),
        patch.object(ShiftSms.objects, "filter", return_value=_FakeQS([])),
    ):
        res_err = shift_sms.send_shift_sms(now=now, send=lambda **_: "x", opted_out=_boom)
    assert res_err["held_opt_out_unknown"] == 2
    assert res_err["sent"] == 0
    assert calls_err == ["+15125550199"]


@override_settings(
    SHIFT_SMS_ENABLED=True,
    QUO_API_KEY="test-key",
    QUO_FROM_NUMBER="+17755550100",
    SHIFT_SMS_EVENTS_FROM="",
)
def test_shift_sms_advisory_lock_skips_when_held_and_pre_recap_candidates_use_batched_facts():
    now = datetime(2026, 12, 12, 14, 0, tzinfo=dt_tz.utc)
    lock_names: list[str] = []

    @contextmanager
    def _deny_lock(name: str):
        lock_names.append(name)
        yield False

    with (
        patch("digest.cron_views.cron_advisory_lock", _deny_lock),
        patch("ambassadors.shift_sms._pre_shift_candidates") as pre_mock,
        patch("ambassadors.shift_sms._recap_candidates") as rec_mock,
    ):
        res = shift_sms.send_shift_sms(now=now, dry_run=False, send=lambda **_: "x")

    assert lock_names == ["shift_sms_dispatch"]
    assert res["locked"] is True
    assert res["skipped_reason"] == "locked"
    assert res["sent"] == 0
    pre_mock.assert_not_called()
    rec_mock.assert_not_called()

    # Verify _pre_shift_candidates batches clock_facts once across multiple rosters.
    t = SimpleNamespace(id=1, name="B", checkin_photos_only=False)
    r1 = SimpleNamespace(
        event_id=11,
        ambassador_id=101,
        ambassador=SimpleNamespace(id=101),
        event=SimpleNamespace(id=11, tenant=t, start_time=now + timedelta(minutes=30)),
    )
    r2 = SimpleNamespace(
        event_id=12,
        ambassador_id=102,
        ambassador=SimpleNamespace(id=102),
        event=SimpleNamespace(id=12, tenant=t, start_time=now + timedelta(minutes=45)),
    )
    fake_facts = {
        (11, 101): {"first_in": now - timedelta(minutes=5), "last_out": None, "latest_kind": "clock_in"},
    }
    with (
        patch.object(AmbassadorEvent.objects, "select_related", return_value=_FakeQS([r1, r2])),
        patch("ambassadors.attendance_hours.clock_facts", return_value=fake_facts) as cf_mock,
        patch("ambassadors.checkin_web.clock_state") as cs_mock,
    ):
        due = list(shift_sms._pre_shift_candidates(now))

    assert len(due) == 1
    assert due[0][2].id == 12  # event 11 was already clocked_in
    cf_mock.assert_called_once_with({11, 12})
    cs_mock.assert_not_called()


@override_settings(SHIFT_SMS_EVENTS_FROM="", SHIFT_SMS_MIN_SHIFT_MINUTES=15)
def test_shift_sms_recap_candidates_uses_o1_batched_preloads():
    from ambassadors.models import Ambassador, Attendance

    now = datetime(2026, 12, 12, 16, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(
        id=10, name="Apex", checkin_code="APX-1", checkin_photos_only=False, checkin_timesheet_only=False
    )
    ts_tenant = SimpleNamespace(
        id=11, name="Timesheet Brand", checkin_code="TS-1", checkin_photos_only=False, checkin_timesheet_only=True
    )

    # 4 pairs:
    # (101, 1) -> eligible recap_due (worked 2h, finished 1h ago, not filed, not dismissed)
    # (102, 2) -> skipped: short walk-in (5m, no request_id, not in approved_pairs)
    # (103, 3) -> skipped: filed custom recap
    # (104, 4) -> skipped: dismissed (timesheet_only tenant)
    pairs = [(101, 1), (102, 2), (103, 3), (104, 4)]
    ev1 = SimpleNamespace(id=1, tenant=tenant, tenant_id=10, request_id=None, start_time=now - timedelta(hours=3), end_time=now - timedelta(hours=1), timezone=None)
    ev2 = SimpleNamespace(id=2, tenant=tenant, tenant_id=10, request_id=None, start_time=now - timedelta(hours=2), end_time=now - timedelta(hours=1), timezone=None)
    ev3 = SimpleNamespace(id=3, tenant=tenant, tenant_id=10, request_id=99, start_time=now - timedelta(hours=3), end_time=now - timedelta(hours=1), timezone=None)
    ev4 = SimpleNamespace(id=4, tenant=ts_tenant, tenant_id=11, request_id=99, start_time=now - timedelta(hours=3), end_time=now - timedelta(hours=1), timezone=None)

    ambs = [SimpleNamespace(id=aid, user=SimpleNamespace(first_name=f"BA{aid}")) for aid in (101, 102, 103, 104)]
    facts = {
        (1, 101): {"first_in": now - timedelta(hours=3), "last_out": now - timedelta(hours=1), "latest_kind": "clock_out"},
        (2, 102): {"first_in": now - timedelta(minutes=65), "last_out": now - timedelta(minutes=60), "latest_kind": "clock_out"},
        (3, 103): {"first_in": now - timedelta(hours=3), "last_out": now - timedelta(hours=1), "latest_kind": "clock_out"},
        (4, 104): {"first_in": now - timedelta(hours=3), "last_out": now - timedelta(hours=1), "latest_kind": "clock_out"},
    }

    with (
        patch.object(Attendance.objects, "filter", return_value=_FakeQS(pairs)),
        patch.object(Event.objects, "select_related", return_value=_FakeQS([ev1, ev2, ev3, ev4])),
        patch.object(Ambassador.objects, "select_related", return_value=_FakeQS(ambs)),
        patch("ambassadors.attendance_hours.clock_facts", return_value=facts) as cf_mock,
        patch.object(AmbassadorEvent.objects, "filter", return_value=_FakeQS([])) as ae_mock,
        patch.object(CustomRecap.objects, "filter", return_value=_FakeQS([(103, 3)])) as cr_mock,
        patch.object(Recap.objects, "filter", return_value=_FakeQS([])) as leg_mock,
        patch("recaps.dismissals.active_dismissals", return_value=_FakeQS([])) as dis_mock,
        patch("ambassadors.checkin_web.clock_state") as cs_mock,
        patch("recaps.filed.has_filed_recap") as hf_mock,
        patch("recaps.dismissals.is_recap_dismissed") as id_mock,
    ):
        found = list(shift_sms._recap_candidates(now))

    assert len(found) == 1
    assert found[0][0] == ShiftSms.KIND_RECAP_DUE
    assert found[0][1].id == 101
    assert found[0][2].id == 1
    # Each batch query executed ONCE, never per-shift.
    cf_mock.assert_called_once_with({1, 2, 3, 4})
    ae_mock.assert_called_once()
    cr_mock.assert_called_once()
    leg_mock.assert_called_once()
    dis_mock.assert_called_once()
    cs_mock.assert_not_called()
    hf_mock.assert_not_called()
    id_mock.assert_not_called()


# ─── 3. Item #2B: draft_reminders batching, atomic claim & advisory lock ────


@pytest.mark.django_db  # each try is written to the audit log first
def test_draft_reminders_o1_batching_atomic_claim_and_rollback_on_failure():
    now = datetime(2026, 12, 12, 16, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(id=5, name="Glow Co", checkin_code="GL-1", checkin_timesheet_only=False)
    ev1 = SimpleNamespace(id=701, tenant=tenant, tenant_id=5, name="Store 1", end_time=now - timedelta(hours=4), date=now - timedelta(hours=8), start_time=now - timedelta(hours=8))
    ev2 = SimpleNamespace(id=702, tenant=tenant, tenant_id=5, name="Store 2", end_time=now - timedelta(hours=4), date=now - timedelta(hours=8), start_time=now - timedelta(hours=8))
    ev3 = SimpleNamespace(id=703, tenant=tenant, tenant_id=5, name="Store 3", end_time=now - timedelta(hours=4), date=now - timedelta(hours=8), start_time=now - timedelta(hours=8))
    ev4 = SimpleNamespace(id=704, tenant=tenant, tenant_id=5, name="Store 4", end_time=now - timedelta(hours=4), date=now - timedelta(hours=8), start_time=now - timedelta(hours=8))

    def _amb(aid: int, email: str):
        return SimpleNamespace(id=aid, user=SimpleNamespace(first_name=f"BA{aid}", email=email))

    d_filed = SimpleNamespace(id=1, event_id=701, event=ev1, ambassador_id=11, ambassador=_amb(11, "a11@test.com"), scope="shift", payload={"values": {"notes": "hi"}})
    d_dismissed = SimpleNamespace(id=2, event_id=702, event=ev2, ambassador_id=12, ambassador=_amb(12, "a12@test.com"), scope="shift", payload={"values": {"notes": "hi"}})
    d_claimed_elsewhere = SimpleNamespace(id=3, event_id=703, event=ev3, ambassador_id=13, ambassador=_amb(13, "a13@test.com"), scope="shift", payload={"values": {"notes": "hi"}})
    d_send_fails = SimpleNamespace(id=4, event_id=704, event=ev4, ambassador_id=14, ambassador=_amb(14, "a14@test.com"), scope="shift", payload={"values": {"notes": "hi"}})

    update_calls: list[tuple[dict, dict]] = []

    def _draft_filter(**kwargs):
        mock_qs = MagicMock()

        def _update(**ukwargs):
            update_calls.append((kwargs, ukwargs))
            # Draft 3 lost the race (already claimed by another worker -> 0 rows updated).
            if kwargs.get("id") == 3 and kwargs.get("reminder_sent_at__isnull") is True:
                return 0
            return 1

        mock_qs.update.side_effect = _update
        return mock_qs

    emailed: list[str] = []

    def _send_email(*, to_email: str, subject: str, body_html: str) -> None:
        emailed.append(to_email)
        if to_email == "a14@test.com":
            raise RuntimeError("SMTP transient failure")

    with (
        patch("digest.cron_views.cron_advisory_lock", _lock_acquired),
        patch.object(
            WalkupRecapDraft.objects,
            "select_related",
            return_value=_FakeQS([d_filed, d_dismissed, d_claimed_elsewhere, d_send_fails]),
        ),
        patch.object(WalkupRecapDraft.objects, "filter", side_effect=_draft_filter),
        patch.object(CustomRecap.objects, "filter", return_value=_FakeQS([(11, 701)])),
        patch.object(Recap.objects, "filter", return_value=_FakeQS([])),
        patch("recaps.dismissals.active_dismissals", return_value=_FakeQS([(702, 12)])),
        patch("ambassadors.attendance_hours.clock_facts", return_value={}) as cf_mock,
        patch("ambassadors.checkin_web.clock_state") as cs_mock,
        patch("recaps.filed.has_filed_recap") as hf_mock,
        patch("recaps.dismissals.is_recap_dismissed") as id_mock,
    ):
        counts = draft_reminders.send_walkup_draft_reminders(
            now=now, send_email=_send_email
        )

    assert counts["candidates"] == 4
    assert counts["skipped_filed"] == 1
    assert counts["skipped_dismissed"] == 1
    assert counts["skipped_already_sent"] == 1
    assert counts["failed"] == 1
    assert counts["sent"] == 0
    # Draft 3 was never emailed because atomic claim returned 0.
    assert emailed == ["a14@test.com"]
    # Draft 4 claimed first, then cleared reminder_sent_at=None on failure.
    assert any(
        fk.get("id") == 4 and fk.get("reminder_sent_at__isnull") is True and uk.get("reminder_sent_at") is not None
        for fk, uk in update_calls
    )
    assert any(
        fk.get("id") == 4 and "reminder_sent_at" in fk and uk == {"reminder_sent_at": None}
        for fk, uk in update_calls
    )
    # Zero per-draft N+1 helpers were called.
    cf_mock.assert_called_once_with({701, 702, 703, 704})
    cs_mock.assert_not_called()
    hf_mock.assert_not_called()
    id_mock.assert_not_called()


def test_draft_reminders_advisory_lock_skips_when_held():
    lock_names: list[str] = []

    @contextmanager
    def _deny(name: str):
        lock_names.append(name)
        yield False

    with (
        patch("digest.cron_views.cron_advisory_lock", _deny),
        patch.object(WalkupRecapDraft.objects, "select_related") as sel_mock,
    ):
        counts = draft_reminders.send_walkup_draft_reminders(dry_run=False)

    assert lock_names == ["walkup_draft_reminders"]
    assert counts["locked"] is True
    assert counts["skipped_reason"] == "locked"
    assert counts["sent"] == 0
    assert counts["candidates"] == 0
    sel_mock.assert_not_called()


# ─── 4. Item #4B: Spark MCP Wave 14 parity & distributor/agency security ────


@pytest.mark.django_db
def test_mcp_activation_plan_pacing_wave14_forecasts_and_distributor_agency_security():
    fake_plan = SimpleNamespace(
        id=10,
        name="Q4 Texas Retail Push",
        stage="active",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 12, 31),
        markets=["TX"],
        activation_types=["retail"],
        target_count=40,
        target_samples=4000,
        target_units_sold=800,
        target_cases=100,
        budget_dollars=Decimal("12000.00"),
    )
    fake_pipe = SimpleNamespace(
        planned=30, approved=25, staffed=20, executed=12, verified=10
    )
    fake_out = SimpleNamespace(
        samples_distributed=1200,
        consumers_sampled=1000,
        units_sold=200,
        cases_committed=45,
        actual_spend=4200.0,
        conversion_pct=20.0,
    )
    fake_goals = SimpleNamespace(
        year=2026,
        items=[
            SimpleNamespace(
                metric="products_sold",
                label="Products sold",
                target=5000,
                current=2200,
                pace_pct=44.0,
                last_7=120,
                expected_pace_pct=91.8,
                pace_gap_pts=-47.8,
                pace_status="behind",
                projected_year_end=2450,
                projected_hit_date="2027-06-15",
                remaining_needed=2800,
                required_monthly_rate=2800,
                avg_per_demo=22.0,
                estimated_demos_needed=128,
                scheduled_demos_remaining=14,
            )
        ],
    )

    def _run_with_ctx(ctx_obj, *, access_side_effect=None):
        q_links = _FakeQS([{"plan__request__activation_plan_id": 10, "cnt": 3}])
        access_patch = (
            patch("spark_mcp.tools._brand_workspace_access", side_effect=access_side_effect)
            if access_side_effect is not None
            else patch(
                "spark_mcp.tools._brand_workspace_access",
                return_value=SimpleNamespace(sees_every_recap=False),
            )
        )
        with (
            patch("spark_mcp.tools._ops_today", return_value=date(2026, 12, 1)),
            access_patch,
            patch.object(ActivationPlan.objects, "filter", return_value=_FakeQS([fake_plan])),
            patch("events.activation_plans._outcomes_by_plan_ids", return_value={10: fake_out}),
            patch("events.activation_plans._pipeline_for_plan", return_value=fake_pipe),
            patch.object(PlanRecapLink.objects, "filter", return_value=q_links),
            patch("recaps.report_types._build_tenant_goals", return_value=fake_goals) as goals_mock,
            patch("events.field_marketing.build_board") as board_mock,
        ):
            payload, count = mcp_tools.get_activation_plan_pacing(ctx_obj, {"year": 2026})
            return payload, count, goals_mock, board_mock

    # 1) Full brand caller sees spend + all 10 Wave 14 forecast fields.
    brand_payload, _, goals_mock, _ = _run_with_ctx(_ctx())
    assert brand_payload["consolidated_spend_hidden"] is False
    plan0 = brand_payload["plans"][0]
    assert plan0["targets"]["budget_dollars"] == 12000.0
    assert plan0["actuals"]["actual_spend_usd"] == 4200.0
    assert plan0["completion_pct"]["budget_utilization_pct"] == 35.0
    goal0 = brand_payload["annual_goals"]["items"][0]
    expected_forecast = {
        "expected_pace_pct": 91.8,
        "pace_gap_pts": -47.8,
        "pace_status": "behind",
        "projected_year_end": 2450,
        "projected_hit_date": "2027-06-15",
        "remaining_needed": 2800,
        "required_monthly_rate": 2800,
        "avg_per_demo": 22.0,
        "estimated_demos_needed": 128,
        "scheduled_demos_remaining": 14,
    }
    for k, v in expected_forecast.items():
        assert goal0[k] == v
    goals_mock.assert_called_once_with(
        42, 2026, states=None, chains=None, distributor_ids=None
    )

    # 2) Distributor-scoped caller: no brand plans or spend + scoped goals.
    dist_payload, _, dist_goals_mock, dist_board_mock = _run_with_ctx(
        _ctx(states=["TX"], chains=["H-E-B"], distributor_ids=[7])
    )
    assert dist_payload["consolidated_spend_hidden"] is True
    assert dist_payload["plans"] == [] and dist_payload["plan_count"] == 0
    dist_goals_mock.assert_called_once_with(
        42, 2026, states=["TX"], chains=["H-E-B"], distributor_ids=[7]
    )
    dist_board_mock.assert_not_called()

    # 3) Restricted outside agency caller: consolidated brand spend omitted.
    agency_payload, _, _, agency_board_mock = _run_with_ctx(
        _ctx(),
        access_side_effect=mcp_tools.ToolInputError("Outside field agencies cannot see consolidated brand cost"),
    )
    assert agency_payload["consolidated_spend_hidden"] is True
    a_plan = agency_payload["plans"][0]
    assert "budget_dollars" not in a_plan["targets"]
    assert "actual_spend_usd" not in a_plan["actuals"]
    assert "budget_utilization_pct" not in a_plan["completion_pct"]
    agency_board_mock.assert_not_called()


def test_mcp_period_change_drivers_exposes_wave14_drivers_and_conversion_delta():
    fake_facts = {
        "days": 30,
        "previous_start": date(2026, 10, 1),
        "previous_end": date(2026, 10, 30),
        "consumers": 1800,
        "consumers_before": 1200,
        "pct": 50,
        "level": False,
        "recaps": 24,
        "recaps_before": 18,
        "driver": {"kind": "state", "state": "TX", "amount": 420},
        "conversion": {"now": 28.4, "before": 23.1, "up": True, "store": None},
        "conversion_delta_pts": 5.3,
        "product": {"label": "Yuzu Ginger", "now": 540, "before": 300, "pct": 80},
        "drivers": [
            {
                "dimension": "state",
                "key": "TX",
                "label": "Texas",
                "metric": "sampled",
                "delta": 420.0,
                "prior_value": 500.0,
                "current_value": 920.0,
                "direction": "up",
                "share_of_change_pct": 70.0,
            },
            {
                "dimension": "chain",
                "key": "Sprouts",
                "label": "Sprouts",
                "metric": "conversion",
                "delta": 6.2,
                "prior_value": 22.0,
                "current_value": 28.2,
                "direction": "up",
                "share_of_change_pct": 64.5,
            },
        ],
    }

    with (
        patch("recaps.what_changed.compute_what_changed", return_value=fake_facts),
        patch(
            "recaps.what_changed.draft_what_changed",
            return_value=SimpleNamespace(fallback="Consumers sampled is up 50%."),
        ),
    ):
        payload, count = mcp_tools.get_period_change_drivers(
            _ctx(), {"start_date": "2026-10-31", "end_date": "2026-11-29"}
        )

    assert payload["available"] is True
    assert payload["conversion_delta_pts"] == 5.3
    assert count == 2
    assert len(payload["drivers"]) == 2
    assert payload["drivers"][0] == {
        "dimension": "state",
        "key": "TX",
        "label": "Texas",
        "metric": "sampled",
        "delta": 420.0,
        "prior_value": 500.0,
        "current_value": 920.0,
        "direction": "up",
        "share_of_change_pct": 70.0,
    }
    assert payload["drivers"][1]["metric"] == "conversion"

    # Unavailable fallback keeps stable shape.
    with patch("recaps.what_changed.compute_what_changed", return_value=None):
        empty_payload, empty_cnt = mcp_tools.get_period_change_drivers(
            _ctx(), {"start_date": "2026-10-31", "end_date": "2026-11-29"}
        )
    assert empty_cnt == 0
    assert empty_payload["available"] is False
    assert empty_payload["conversion_delta_pts"] is None
    assert empty_payload["drivers"] == []


# ─── 5. Item #4B: Admin Ops BA schedule conflicts + count accuracy ──────────


def test_admin_ops_ba_schedule_conflicts_registration_and_detection():
    # Admin-only registration & isolation
    assert "ops_ba_schedule_conflicts" in chat_tools.ADMIN_OPS_TOOLS
    assert "ops_ba_schedule_conflicts" not in chat_tools.CHAT_TOOLS
    assert "ops_ba_schedule_conflicts" not in mcp_tools.TOOLS
    assert chat_tools.is_admin_ops_tool("ops_ba_schedule_conflicts") is True
    assert chat_tools.get_tool("ops_ba_schedule_conflicts", is_admin=False) is None
    assert chat_tools.get_tool("ops_ba_schedule_conflicts", is_admin=True) is not None

    client_tool_names = {t["function"]["name"] for t in chat_tools.openai_tools(is_admin=False)}
    admin_tool_names = {t["function"]["name"] for t in chat_tools.openai_tools(is_admin=True)}
    assert "ops_ba_schedule_conflicts" not in client_tool_names
    assert "ops_ba_schedule_conflicts" in admin_tool_names

    denied_payload, denied_rows, denied_ok = chat_tools.run(
        _ctx(), "ops_ba_schedule_conflicts", {}, is_admin=False
    )
    assert denied_ok is False and denied_rows == 0 and "ops_ba_schedule_conflicts" in denied_payload["error"]

    # Detection: 1 cross-brand double-booking, 1 <30m tight turnaround, 1 >=40h overtime week.
    brand_a = SimpleNamespace(id=1, name="Brand Alpha")
    brand_b = SimpleNamespace(id=2, name="Brand Beta")
    ba_conflict = SimpleNamespace(
        id=301,
        uuid=uuid.uuid4(),
        user=SimpleNamespace(first_name="Jordan", last_name="Lee", email="j@test.com"),
    )
    ba_overtime = SimpleNamespace(
        id=302,
        uuid=uuid.uuid4(),
        user=SimpleNamespace(first_name="Taylor", last_name="Kim", email="t@test.com"),
    )

    def _ev(eid, brand, start_dt, end_dt, name, addr):
        return SimpleNamespace(
            id=eid,
            uuid=uuid.uuid4(),
            tenant_id=brand.id,
            tenant=brand,
            name=name,
            address=addr,
            start_time=start_dt,
            end_time=end_dt,
            new_end_time=None,
            date=start_dt,
            timezone_id=None,
            timezone=None,
            request_id=None,
            request=None,
            retailer=None,
            status=None,
        )

    # Today = Wed 2026-12-09 (ISO week Mon Dec 7 – Sun Dec 13)
    today = date(2026, 12, 9)
    # BA 301 on Thu Dec 10:
    #  - Shift 1: 12:00–16:00 (Brand Alpha)
    #  - Shift 2: 14:00–18:00 (Brand Beta) -> OVERLAP with Shift 1
    #  - Shift 3: 18:15–21:15 (Brand Alpha) -> 15m TIGHT turnaround after Shift 2
    s1 = _ev(1, brand_a, datetime(2026, 12, 10, 12, 0, tzinfo=dt_tz.utc), datetime(2026, 12, 10, 16, 0, tzinfo=dt_tz.utc), "HEB North", "100 Main St")
    s2 = _ev(2, brand_b, datetime(2026, 12, 10, 14, 0, tzinfo=dt_tz.utc), datetime(2026, 12, 10, 18, 0, tzinfo=dt_tz.utc), "Whole Foods", "200 Oak Ave")
    s3 = _ev(3, brand_a, datetime(2026, 12, 10, 18, 15, tzinfo=dt_tz.utc), datetime(2026, 12, 10, 21, 15, tzinfo=dt_tz.utc), "Sprouts", "300 Elm Rd")

    # BA 302 across Mon Dec 7 – Sat Dec 12: 5 x 9h = 45h across 2 brands -> OVERTIME (+5h)
    ot_events = [
        _ev(
            10 + i,
            brand_a if i % 2 == 0 else brand_b,
            datetime(2026, 12, 7 + i, 10, 0, tzinfo=dt_tz.utc),
            datetime(2026, 12, 7 + i, 19, 0, tzinfo=dt_tz.utc),
            f"Shift {i}",
            f"{i} Market St",
        )
        for i in range(5)
    ]

    bookings = [
        SimpleNamespace(ambassador_id=301, ambassador=ba_conflict, event_id=ev.id, event=ev)
        for ev in (s1, s2, s3)
    ] + [
        SimpleNamespace(ambassador_id=302, ambassador=ba_overtime, event_id=ev.id, event=ev)
        for ev in ot_events
    ]

    with (
        patch("spark_mcp.tools._ops_today", return_value=today),
        patch.object(AmbassadorEvent.objects, "select_related", return_value=_FakeQS(bookings)),
        patch.object(job_models.Job.objects, "filter", return_value=_FakeQS([])),
        patch("events.calendar_staffing.event_is_called_off", return_value=False),
        patch("events.cancelled.event_is_called_off", return_value=False),
    ):
        payload, total_issues = admin_ops_tools.ops_ba_schedule_conflicts(
            _ctx(), {"days_ahead": 999}
        )

    # days_ahead capped cleanly to 30
    assert payload["window"] == "next 30 days"
    assert payload["double_bookings_count"] == 1
    assert payload["double_bookings"][0]["cross_brand"] is True
    assert payload["double_bookings"][0]["ambassador_name"] == "Jordan Lee"
    assert payload["tight_turnarounds_count"] == 1
    assert payload["tight_turnarounds"][0]["gap_minutes"] == 15
    assert payload["tight_turnarounds"][0]["cross_brand"] is True
    assert payload["overtime_warnings_count"] == 1
    assert payload["overtime_warnings"][0]["ambassador_name"] == "Taylor Kim"
    assert payload["overtime_warnings"][0]["total_hours"] == 45.0
    assert payload["overtime_warnings"][0]["overtime_hours"] == 5.0
    assert payload["overtime_warnings"][0]["cross_brand"] is True
    assert payload["ambassadors_affected"] == 2
    assert total_issues == 3


def test_admin_ops_full_queryset_counts_not_capped_at_40_30_25():
    today = date(2026, 12, 10)
    now = datetime(2026, 12, 10, 15, 0, tzinfo=dt_tz.utc)

    # 1) ops_unstaffed_weekend_shifts: 45 shifts across 4 brands (> 30 sample cap).
    grouped_unstaffed = [
        {"tenant__name": "Brand A", "cnt": 20},
        {"tenant__name": "Brand B", "cnt": 12},
        {"tenant__name": "Brand C", "cnt": 8},
        {"tenant__name": "Brand D", "cnt": 5},
    ]
    sample_events = [
        SimpleNamespace(
            uuid=uuid.uuid4(),
            tenant=SimpleNamespace(name="Brand A"),
            name=f"Event {i}",
            retailer=None,
            date=now,
            state=SimpleNamespace(code="TX"),
        )
        for i in range(45)
    ]

    class _UnstaffedFakeQS(_FakeQS):
        def values(self, *args, **kwargs):
            return _FakeQS(grouped_unstaffed)

    with (
        patch("spark_mcp.tools._ops_today", return_value=today),
        patch.object(Event.objects, "filter", return_value=_UnstaffedFakeQS(sample_events)),
    ):
        u_payload, u_total = admin_ops_tools.ops_unstaffed_weekend_shifts(_ctx(), {})

    assert u_total == 45
    assert u_payload["total_unstaffed_shifts"] == 45
    assert u_payload["brands_affected"] == 4
    assert sum(row["unstaffed_shifts"] for row in u_payload["by_brand"]) == 45
    assert len(u_payload["shifts"]) == 30

    # 2) ops_recap_sla_breaches: 35 pending requests (> 25) & 55 missing recaps (> 40).
    grouped_reqs = [
        {"tenant__name": "Brand A", "cnt": 18},
        {"tenant__name": "Brand B", "cnt": 10},
        {"tenant__name": "Brand C", "cnt": 7},
    ]
    sample_reqs = [
        SimpleNamespace(
            uuid=uuid.uuid4(),
            tenant=SimpleNamespace(name="Brand A"),
            name=f"Req {i}",
            retailer=None,
            created_at=now - timedelta(hours=96),
        )
        for i in range(35)
    ]

    class _ReqFakeQS(_FakeQS):
        def values(self, *args, **kwargs):
            return _FakeQS(grouped_reqs)

    missing_tuples = [
        (i, "Brand A" if i < 30 else ("Brand B" if i < 45 else "Brand C"), f"slug-{i}", "")
        for i in range(55)
    ]
    sample_missing_events = [
        SimpleNamespace(
            uuid=uuid.uuid4(),
            tenant=SimpleNamespace(name="Brand A", slug="brand-a", request_url_name=""),
            name=f"Missing {i}",
            retailer=None,
            date=now - timedelta(days=5),
        )
        for i in range(55)
    ]

    class _MissingFakeQS(_FakeQS):
        def values_list(self, *args, **kwargs):
            return missing_tuples

    with (
        patch.object(Request.objects, "filter", return_value=_ReqFakeQS(sample_reqs)),
        patch(
            "recaps.filed.missing_recap_events_queryset",
            return_value=_MissingFakeQS(sample_missing_events),
        ),
        patch.object(CustomRecap.objects, "filter", return_value=_FakeQS([1, 2])) as cr_filter,
        patch.object(Recap.objects, "filter", return_value=_FakeQS([3])) as leg_filter,
    ):
        sla_payload, sla_total = admin_ops_tools.ops_recap_sla_breaches(_ctx(), {})

    assert sla_payload["pending_requests_breaching_sla"] == 35
    assert sum(r["count"] for r in sla_payload["pending_requests_by_brand"]) == 35
    assert len(sla_payload["pending_requests_sample"]) == 10
    assert sla_payload["missing_recaps_breaching_sla"] == 55
    assert sum(r["count"] for r in sla_payload["missing_recaps_by_brand"]) == 55
    assert len(sla_payload["missing_recaps_sample"]) == 10
    assert sla_payload["unapproved_recaps_breaching_sla"] == 3
    assert sla_total == 35 + 55 + 3
    # Verify filed Q predicates were passed as positional args to CustomRecap & Recap filters.
    assert cr_filter.call_args.args and isinstance(cr_filter.call_args.args[0], Q)
    assert leg_filter.call_args.args and isinstance(leg_filter.call_args.args[0], Q)


# ─── 6. Item #5A: UpdateJobInput SDL, validation, rate & hours persistence ──


def test_update_job_input_graphql_sdl_and_validation_bounds():
    for sdl in (schema_clients.as_str(), schema_spark.as_str()):
        match = re.search(r"input UpdateJobInput \{[^}]+\}", sdl)
        assert match is not None
        block = match.group(0)
        assert "hourlyRate: Float = null" in block
        assert "totalHours: Float = null" in block

    # Valid boundaries & 2-dp rounding
    assert job_mutations._validate_job_hourly_rate(None) is None
    assert job_mutations._validate_job_hourly_rate(0.01) == Decimal("0.01")
    assert job_mutations._validate_job_hourly_rate(500.0) == Decimal("500.0")
    assert job_mutations._validate_job_hourly_rate(32.556) == Decimal("32.56")

    assert job_mutations._validate_job_total_hours(None) is None
    assert job_mutations._validate_job_total_hours(0.25) == Decimal("0.25")
    assert job_mutations._validate_job_total_hours(24.0) == Decimal("24.0")
    assert job_mutations._validate_job_total_hours(4.5) == Decimal("4.5")

    # Reject out-of-bounds, non-finite, and bools
    for bad_rate in (0, -10.0, 0.009, 500.01, float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(GraphQLError, match="hourlyRate"):
            job_mutations._validate_job_hourly_rate(bad_rate)

    for bad_hours in (0, -1.0, 0.24, 24.01, float("nan"), float("inf"), float("-inf"), False):
        with pytest.raises(GraphQLError, match="totalHours"):
            job_mutations._validate_job_total_hours(bad_hours)


def test_update_job_non_mutating_rate_sync_and_total_hours_persistence_unit():
    actor = SimpleNamespace(id=1, email="admin@igniteproductions.co")
    old_rate = SimpleNamespace(id=70, amount=Decimal("25.00"))
    new_rate = SimpleNamespace(id=71, amount=Decimal("32.50"))
    start_dt = datetime(2026, 12, 15, 16, 0, tzinfo=dt_tz.utc)
    old_end_dt = datetime(2026, 12, 15, 20, 0, tzinfo=dt_tz.utc)

    saved_jobs: list[SimpleNamespace] = []

    class _FakeJob:
        def __init__(self):
            self.id = 88
            self.tenant_id = 42
            self.rate_id = old_rate.id
            self.rate = old_rate
            self.hourly_rate = Decimal("25.00")
            self.total_hours = Decimal("4.00")
            self.start_date = start_dt
            self.end_date = old_end_dt
            self.updated_by = None
            self.created_by = actor

        def save(self):
            saved_jobs.append(self)

    fake_job = _FakeJob()
    aj_filter_calls: list[tuple] = []
    aj_update_calls: list[dict] = []

    class _AjQS:
        def filter(self, *args, **kwargs):
            aj_filter_calls.append((args, kwargs))
            return self

        def update(self, **kwargs):
            aj_update_calls.append(kwargs)
            return 2

    svc = job_mutations.JobMutationService()
    svc.user = actor
    svc.tenant_id = 42
    svc.is_spark_schema = True
    svc.set_input(
        job_inputs.UpdateJobInput(
            id="88",
            name="Edited Shift",
            description="Desc",
            code="J88",
            address="123 Main St",
            job_title_id="1",
            event_id="2",
            # Unchanged end_date sent by form alongside updated total_hours:
            start_date=start_dt.isoformat(),
            end_date=old_end_dt.isoformat(),
            hourly_rate=32.5,
            total_hours=6.0,
        )
    )

    @contextmanager
    def _noop_atomic():
        yield

    job_qs = MagicMock()
    job_qs.get.return_value = fake_job

    with (
        patch.object(job_mutations.BaseMutationService, "validations", new_callable=AsyncMock),
        patch.object(job_mutations.transaction, "atomic", _noop_atomic),
        patch.object(job_models.Job.objects, "select_for_update", return_value=job_qs),
        patch(
            "jobs.mutations._get_or_create_hourly_rate_for_job",
            return_value=new_rate,
        ) as rate_helper_mock,
        patch.object(job_models.AmbassadorJob.objects, "filter", return_value=_AjQS()),
    ):
        result_job = asyncio.run(svc.save())

    # Old Rate row was NEVER mutated in-place.
    assert old_rate.amount == Decimal("25.00")
    rate_helper_mock.assert_called_once_with(
        tenant_id=42, amount=Decimal("32.5"), actor=actor
    )
    assert result_job.rate is new_rate
    assert result_job.hourly_rate == Decimal("32.5")
    assert result_job.total_hours == Decimal("6.0")
    # Unchanged form end_date was recomputed from start_date + 6h = 22:00 UTC.
    assert result_job.end_date == datetime(2026, 12, 15, 22, 0, tzinfo=dt_tz.utc)
    assert len(saved_jobs) == 1
    # Matching AmbassadorJob rows (null or old_rate_id) were synced to new_rate.
    assert len(aj_update_calls) == 1
    assert aj_update_calls[0]["rate"] is new_rate
    assert any(
        args and isinstance(args[0], Q) and "rate_id" in str(args[0]) and "rate__isnull" in str(args[0])
        for args, _ in aj_filter_calls
    )

    # Now verify an EXPLICITLY changed end_date is preserved alongside total_hours.
    explicit_end = datetime(2026, 12, 15, 23, 30, tzinfo=dt_tz.utc)
    fake_job2 = _FakeJob()
    job_qs.get.return_value = fake_job2
    svc.set_input(
        job_inputs.UpdateJobInput(
            id="88",
            name="Edited Shift",
            description="Desc",
            code="J88",
            address="123 Main St",
            job_title_id="1",
            event_id="2",
            start_date=start_dt.isoformat(),
            end_date=explicit_end.isoformat(),
            total_hours=5.0,
        )
    )
    with (
        patch.object(job_mutations.BaseMutationService, "validations", new_callable=AsyncMock),
        patch.object(job_mutations.transaction, "atomic", _noop_atomic),
        patch.object(job_models.Job.objects, "select_for_update", return_value=job_qs),
    ):
        result_job2 = asyncio.run(svc.save())
    assert result_job2.total_hours == Decimal("5.0")
    assert result_job2.end_date == explicit_end.isoformat()


# ─── 7. Full PostgreSQL CI Integration Test ─────────────────────────────────


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_wave15_postgres_integration_end_to_end():
    """End-to-end PostgreSQL CI test for Wave 15 Track B2 features."""
    from ambassadors.models import Ambassador, Source, Attendance
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase
    from events.models import EventStatus, TimeZone
    from recaps.models import CustomRecapTemplate

    helper = AmbassadorsGraphQLTestCase()
    roles = helper.setup_default_roles()
    sys_user = helper.get_system_user()
    tenant_a = helper.create_tenant(name="Wave15 Alpha")
    tenant_a.checkin_code = "W15-A"
    tenant_a.save(update_fields=["checkin_code"])
    tenant_b = helper.create_tenant(name="Wave15 Beta")
    tenant_b.checkin_code = "W15-B"
    tenant_b.save(update_fields=["checkin_code"])

    tz_row = TimeZone.objects.create(name="America/Chicago", code="", offset=-360)
    et_a = helper.create_event_type("Retail", tenant_a)
    et_b = helper.create_event_type("Retail", tenant_b)
    st_sched_a = EventStatus.objects.create(
        name="Scheduled", slug="scheduled", tenant=tenant_a, created_by=sys_user
    )
    st_sched_b = EventStatus.objects.create(
        name="Scheduled", slug="scheduled", tenant=tenant_b, created_by=sys_user
    )

    ba_user = helper.create_user(
        username="w15-ba@test.com",
        email="w15-ba@test.com",
        role=roles["ambassador"],
        first_name="Maya",
        last_name="Lin",
    )
    ba = helper.create_ambassador(ba_user)
    ba.phone = "(512) 555-0144"
    ba.save(update_fields=["phone"])

    now = timezone.now()
    # 1) Shift SMS memoization across 2 upcoming shifts for the same BA.
    ev1 = helper.create_event(
        name="Shift 1", tenant=tenant_a, address="100 Congress Ave", event_type=et_a, date=now + timedelta(minutes=60)
    )
    Event.objects.filter(id=ev1.id).update(
        start_time=now + timedelta(minutes=60),
        end_time=now + timedelta(hours=5),
        timezone=tz_row,
        status=st_sched_a,
    )
    ev2 = helper.create_event(
        name="Shift 2", tenant=tenant_b, address="200 Lamar Blvd", event_type=et_b, date=now + timedelta(minutes=90)
    )
    Event.objects.filter(id=ev2.id).update(
        start_time=now + timedelta(minutes=90),
        end_time=now + timedelta(hours=6),
        timezone=tz_row,
        status=st_sched_b,
    )
    AmbassadorEvent.objects.create(
        ambassador=ba, event=ev1, tenant=tenant_a, is_approved=True, created_by=sys_user
    )
    AmbassadorEvent.objects.create(
        ambassador=ba, event=ev2, tenant=tenant_b, is_approved=True, created_by=sys_user
    )

    opt_calls: list[str] = []
    sent_sms: list[dict] = []
    with override_settings(
        SHIFT_SMS_ENABLED=True,
        QUO_API_KEY="k",
        QUO_FROM_NUMBER="+17755550100",
        SHIFT_SMS_EVENTS_FROM="",
    ):
        res = shift_sms.send_shift_sms(
            now=now,
            send=lambda **kw: (sent_sms.append(kw) or "Q1"),
            opted_out=lambda p: (opt_calls.append(p) or False),
        )
    assert res["sent"] == 2
    assert opt_calls == ["+15125550144"]

    # 2) ops_ba_schedule_conflicts catches the real cross-brand overlap between ev1 & ev2.
    ctx = _ctx(tenant_id=tenant_a.id, tenant_name=tenant_a.name, user_id=sys_user.pk)
    conflict_payload, conflict_total = admin_ops_tools.ops_ba_schedule_conflicts(
        ctx, {"days_ahead": 7}
    )
    assert conflict_total >= 1
    assert conflict_payload["double_bookings_count"] >= 1
    assert any(db["cross_brand"] for db in conflict_payload["double_bookings"])

    # 3) ops_recap_sla_breaches excludes unfiled empty CustomRecap stub while counting filed unapproved recap.
    tpl = CustomRecapTemplate.objects.create(
        tenant=tenant_a, name="W15 Tpl", event_type=et_a, created_by=sys_user
    )
    old_ts = now - timedelta(hours=96)
    stub = CustomRecap.objects.create(
        name="Empty Stub",
        event=ev1,
        ambassador=ba,
        tenant=tenant_a,
        custom_recap_template=tpl,
        approved=False,
        created_by=sys_user,
        updated_by=sys_user,
    )
    filed_recap = CustomRecap.objects.create(
        name="Filed Unapproved",
        event=ev2,
        ambassador=ba,
        tenant=tenant_a,
        custom_recap_template=tpl,
        approved=False,
        submitted_at=old_ts,
        created_by=sys_user,
        updated_by=sys_user,
    )
    CustomRecap.objects.filter(id__in=[stub.id, filed_recap.id]).update(created_at=old_ts)
    sla_payload, _ = admin_ops_tools.ops_recap_sla_breaches(
        ctx, {"sla_hours": 72, "current_brand_only": True}
    )
    assert sla_payload["unapproved_recaps_breaching_sla"] == 1

    # 4) WalkupRecapDraft atomic claim + rollback on failure.
    past_ev = helper.create_event(
        name="Past Shift", tenant=tenant_a, address="300 Main", event_type=et_a, date=now - timedelta(days=1)
    )
    Event.objects.filter(id=past_ev.id).update(
        start_time=now - timedelta(days=1, hours=4),
        end_time=now - timedelta(days=1),
    )
    src_in, _ = Source.objects.get_or_create(name="clock_in")
    src_out, _ = Source.objects.get_or_create(name="clock_out")
    Attendance.objects.create(ambassador=ba, event=past_ev, source=src_in, clock_time=now - timedelta(days=1, hours=4))
    Attendance.objects.create(ambassador=ba, event=past_ev, source=src_out, clock_time=now - timedelta(days=1))
    draft = WalkupRecapDraft.objects.create(
        event=past_ev,
        ambassador=ba,
        scope="shift",
        payload={"v": 1, "values": {"notes": "Draft answers"}},
    )
    WalkupRecapDraft.objects.filter(id=draft.id).update(updated_at=now - timedelta(hours=5))

    def _fail_mail(**_):
        raise RuntimeError("transient mail error")

    fail_counts = draft_reminders.send_walkup_draft_reminders(now=now, send_email=_fail_mail)
    assert fail_counts["failed"] == 1
    draft.refresh_from_db()
    assert draft.reminder_sent_at is None

    ok_mails: list[dict] = []
    ok_counts = draft_reminders.send_walkup_draft_reminders(
        now=now, send_email=lambda **kw: ok_mails.append(kw)
    )
    assert ok_counts["sent"] == 1
    assert len(ok_mails) == 1
    draft.refresh_from_db()
    assert draft.reminder_sent_at is not None

    # 5) UpdateJobInput non-mutating Rate + AmbassadorJob sync + totalHours end_date sync.
    rate_type = job_models.RateType.objects.create(
        name="Hourly", tenant=tenant_a, created_by=sys_user
    )
    old_rate = job_models.Rate.objects.create(
        amount=Decimal("25.00"), rate_type=rate_type, tenant=tenant_a, created_by=sys_user
    )
    custom_rate = job_models.Rate.objects.create(
        amount=Decimal("40.00"), rate_type=rate_type, tenant=tenant_a, created_by=sys_user
    )
    title = job_models.JobTitle.objects.create(
        name="Brand Ambassador", tenant=tenant_a, created_by=sys_user
    )
    aj_status = job_models.Status.objects.create(
        name="Approved", slug="approved", tenant=tenant_a, created_by=sys_user
    )
    ev_start = now + timedelta(days=2)
    ev_end = ev_start + timedelta(hours=4)
    job = job_models.Job.objects.create(
        name="Editable Gig",
        description="Initial",
        code="G15",
        address="100 Congress Ave",
        start_date=ev_start,
        end_date=ev_end,
        job_title=title,
        event=ev1,
        tenant=tenant_a,
        rate=old_rate,
        hourly_rate=Decimal("25.00"),
        total_hours=Decimal("4.00"),
        created_by=sys_user,
    )
    other_job = job_models.Job.objects.create(
        name="Unrelated Gig Sharing Old Rate",
        description="Other",
        code="G16",
        address="200 Congress Ave",
        job_title=title,
        event=ev2,
        tenant=tenant_a,
        rate=old_rate,
        created_by=sys_user,
    )
    ba2_user = helper.create_user(
        username="w15-ba2@test.com", email="w15-ba2@test.com", role=roles["ambassador"]
    )
    ba2 = Ambassador.objects.create(user=ba2_user, created_by=sys_user)
    aj_matching = job_models.AmbassadorJob.objects.create(
        tenant=tenant_a, ambassador=ba, job=job, status=aj_status, rate=old_rate, created_by=sys_user
    )
    aj_custom = job_models.AmbassadorJob.objects.create(
        tenant=tenant_a, ambassador=ba2, job=job, status=aj_status, rate=custom_rate, created_by=sys_user
    )

    svc = job_mutations.JobMutationService()
    svc.user = sys_user
    svc.tenant_id = tenant_a.id
    svc.is_spark_schema = True
    svc.set_input(
        job_inputs.UpdateJobInput(
            id=str(job.id),
            name="Editable Gig",
            description="Initial",
            code="G15",
            address="100 Congress Ave",
            job_title_id=str(title.id),
            event_id=str(ev1.id),
            hourly_rate=35.0,
            total_hours=6.0,
        )
    )
    asyncio.run(svc.save())

    job.refresh_from_db()
    old_rate.refresh_from_db()
    other_job.refresh_from_db()
    aj_matching.refresh_from_db()
    aj_custom.refresh_from_db()

    assert old_rate.amount == Decimal("25.00")
    assert other_job.rate_id == old_rate.id
    assert job.rate_id != old_rate.id
    assert job.rate.amount == Decimal("35.00")
    assert job.hourly_rate == Decimal("35.00")
    assert job.total_hours == Decimal("6.00")
    assert job.end_date == ev_start + timedelta(hours=6)
    assert aj_matching.rate_id == job.rate_id
    assert aj_custom.rate_id == custom_rate.id
