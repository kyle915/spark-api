"""SQLite-safe unit, GraphQL execution, SQL-compilation & warning tests for:

1. ``ambassadorsReadiness`` (Relay + numeric IDs, batched O(1) readiness, admin-only).
2. ``sendBulkReadinessNudge`` (non-admin refusal, email suppression skip, already-ready
   skip, missing contact skip, 100-per-call cap, email+SMS + ``AuditLogEntry``).
3. ``calendarStaffingWeek`` (open shifts, BA rollups, rate precedence + $25 fallback,
   daily labor totals, ``activeShiftsNow``, ``openCoverRequests`` for dropped
   ``OpenShift`` + unassigned/unconfirmed <72h, admin-only gate, SQL compilation).
4. Strawberry 0.345 deprecation cleanup (zero repo-local ``DeprecationWarning`` on
   schema construction, exact ``CreateOrUpdateTenantThemeInput.cssVariables: dict``
   SDL compatibility, and factory-based limiter extensions).
"""

from __future__ import annotations

import asyncio
import datetime
import uuid
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache as django_cache
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpRequest
from django.test import override_settings
from django.utils import timezone
from strawberry.relay import to_base64

from ambassadors.models import Ambassador, AmbassadorEvent, OpenShift
from config.schema_ambassador import schema_ambassador
from config.schema_client import schema_clients
from config.schema_mobile import schema_mobile
from config.schema_spark import schema_spark
from documents.readiness import READINESS_NUDGE_KIND, BaShiftReadiness
from documents.readiness_schema import (
    MAX_BULK_READINESS_NUDGE_IDS,
    TalentReadinessMutations,
    TalentReadinessQueries,
)
from events.calendar_staffing import (
    DEFAULT_HOURLY_RATE,
    CalendarStaffingQueries,
    build_calendar_staffing_week_sync,
)
from events.cancelled import active_event_q
from events.models import Event
from jobs.models import Job
from tenants.inputs import CreateOrUpdateTenantThemeInput
from tenants.models import Tenant
from utils.abuse.models import AuditLogEntry
from utils.email_suppression import EVENT_BOUNCED, record_email_suppression


@pytest.fixture(autouse=True)
def _clear_cache():
    django_cache.clear()
    yield
    django_cache.clear()


def _make_info(user, request: HttpRequest | None = None):
    req = request if request is not None else HttpRequest()
    req.user = user
    return SimpleNamespace(context=SimpleNamespace(request=req))


def _make_graphql_context(user):
    from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError

    req = HttpRequest()
    req.user = user
    setattr(req, USER_OR_ERROR_KEY, UserOrError(user=user, error=None))
    return SimpleNamespace(request=req)


class _FakeQuerySet:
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
                getattr(r, fname) if hasattr(r, fname) else r
                for r in self._rows
            ]
            return _FakeQuerySet(out)
        if fields and self._rows and not isinstance(self._rows[0], tuple):
            out = [tuple(getattr(r, f) for f in fields) for r in self._rows]
            return _FakeQuerySet(out)
        return _FakeQuerySet(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def __getitem__(self, item):
        return self._rows[item]

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)


class _InMemoryAuditStore:
    """In-memory fake for ``AuditLogEntry.objects`` supporting bulk_create & filter."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self._next_id = 1
        self._clock = datetime.datetime(
            2026, 12, 9, 12, 0, 0, tzinfo=datetime.timezone.utc
        )

    def _record(self, **kwargs):
        self._clock += datetime.timedelta(seconds=1)
        row = SimpleNamespace(
            id=self._next_id,
            created_at=self._clock,
            **kwargs,
        )
        self._next_id += 1
        self.rows.append(row)
        return row

    def create(self, **kwargs):
        return self._record(**kwargs)

    def bulk_create(self, objs):
        created = []
        for obj in objs:
            created.append(
                self._record(
                    tenant_id=obj.tenant_id,
                    user_id=obj.user_id,
                    user_email=obj.user_email,
                    is_admin=obj.is_admin,
                    kind=obj.kind,
                    operation=obj.operation,
                    params=obj.params,
                    success=obj.success,
                    detail=obj.detail,
                )
            )
        return created

    def filter(self, **kwargs):
        matched = list(self.rows)
        if "kind" in kwargs:
            matched = [r for r in matched if r.kind == kwargs["kind"]]
        if "user_email" in kwargs:
            matched = [r for r in matched if r.user_email == kwargs["user_email"]]
        if "user_email__in" in kwargs:
            allowed = set(kwargs["user_email__in"])
            matched = [r for r in matched if r.user_email in allowed]
        return _FakeAuditQuery(matched)


class _FakeAuditQuery:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = list(rows)

    def order_by(self, *fields: str):
        rows = list(self._rows)
        if fields and fields[0].startswith("-"):
            rows.sort(key=lambda r: (r.created_at, r.id), reverse=True)
        else:
            rows.sort(key=lambda r: (r.created_at, r.id))
        return _FakeAuditQuery(rows)

    def only(self, *fields: str):
        return self

    def values_list(self, *fields: str, flat: bool = False):
        if flat and len(fields) == 1:
            return _FakeQuerySet([getattr(r, fields[0]) for r in self._rows])
        return _FakeQuerySet(
            [tuple(getattr(r, f) for f in fields) for r in self._rows]
        )

    def first(self):
        return self._rows[0] if self._rows else None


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


def _anon_user():
    return SimpleNamespace(pk=None, is_authenticated=False, email="")


async def _fake_resolve_access(user, *, request=None):
    if getattr(user, "is_staff", False):
        return ("spark-admin", True, False, user.email)
    return ("client", False, False, getattr(user, "email", ""))


# ---------------------------------------------------------------------------
# 1. ambassadorsReadiness query (batched, Relay + numeric IDs, admin-only)
# ---------------------------------------------------------------------------


def test_ambassadors_readiness_query_decodes_ids_batches_once_and_blocks_non_admins():
    relay_id_10 = to_base64("AmbassadorType", 10)
    tenant_relay_55 = to_base64("TenantType", 55)

    readiness_map = {
        10: BaShiftReadiness(
            ambassador_id=10,
            missing_ica=False,
            missing_wingspan=False,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=[],
            is_ready=True,
        ),
        20: BaShiftReadiness(
            ambassador_id=20,
            missing_ica=True,
            missing_wingspan=False,
            missing_brand_cert=True,
            missing_docs=[],
            missing_items=[
                "Independent Contractor Agreement (ICA)",
                "Brand readiness certification",
            ],
            is_ready=False,
        ),
    }

    q_obj = TalentReadinessQueries()
    with (
        patch(
            "utils.graphql.permissions.resolve_request_user_access",
            side_effect=_fake_resolve_access,
        ),
        patch(
            "documents.readiness_schema.compute_ba_shift_readiness",
            return_value=readiness_map,
        ) as mock_readiness,
        override_settings(ABUSE_GUARDRAILS_ENABLED=False),
    ):
        # 1) Direct resolver rejects client & anonymous users.
        for non_admin in (_client_user(), _anon_user()):
            with pytest.raises(PermissionDenied):
                asyncio.run(
                    q_obj.ambassadors_readiness(
                        _make_info(non_admin),
                        ambassador_ids=[relay_id_10, "20"],
                    )
                )
        assert mock_readiness.call_count == 0

        # 2) GraphQL execution rejects non-admin on BOTH schema_clients & schema_spark.
        gql = """
        query($ids: [ID!]!, $tid: ID) {
          ambassadorsReadiness(ambassadorIds: $ids, tenantId: $tid) {
            ambassadorId
            ambassadorNumericId
            isComplianceReady
            missingIca
            missingWingspan
            missingBrandCert
            readinessMissing
          }
        }
        """
        for schema in (schema_clients, schema_spark):
            denied = asyncio.run(
                schema.execute(
                    gql,
                    variable_values={"ids": [relay_id_10, "20"], "tid": tenant_relay_55},
                    context_value=_make_graphql_context(_client_user()),
                )
            )
            assert denied.errors is not None and len(denied.errors) >= 1

        # 3) Ignite admin succeeds on schema_clients & schema_spark with Relay + numeric IDs.
        for schema in (schema_clients, schema_spark):
            res = asyncio.run(
                schema.execute(
                    gql,
                    variable_values={
                        "ids": [relay_id_10, "20", "10"],  # duplicate pk=10 deduped
                        "tid": tenant_relay_55,
                    },
                    context_value=_make_graphql_context(_admin_user()),
                )
            )
            assert res.errors is None, res.errors
            rows = res.data["ambassadorsReadiness"]
            assert rows == [
                {
                    "ambassadorId": relay_id_10,
                    "ambassadorNumericId": 10,
                    "isComplianceReady": True,
                    "missingIca": False,
                    "missingWingspan": False,
                    "missingBrandCert": False,
                    "readinessMissing": [],
                },
                {
                    "ambassadorId": "20",
                    "ambassadorNumericId": 20,
                    "isComplianceReady": False,
                    "missingIca": True,
                    "missingWingspan": False,
                    "missingBrandCert": True,
                    "readinessMissing": [
                        "Independent Contractor Agreement (ICA)",
                        "Brand readiness certification",
                    ],
                },
            ]

        # Exactly 1 batched call per GraphQL execution (2 schemas total).
        assert mock_readiness.call_count == 2
        assert mock_readiness.call_args.args == ([10, 20],)
        assert mock_readiness.call_args.kwargs == {"tenant_id": 55}

        # 4) Empty list skips readiness computation completely.
        empty_res = asyncio.run(
            schema_clients.execute(
                gql,
                variable_values={"ids": [], "tid": None},
                context_value=_make_graphql_context(_admin_user()),
            )
        )
        assert empty_res.errors is None
        assert empty_res.data["ambassadorsReadiness"] == []
        assert mock_readiness.call_count == 2


# ---------------------------------------------------------------------------
# 2. sendBulkReadinessNudge mutation
# ---------------------------------------------------------------------------


def test_send_bulk_readiness_nudge_suppression_ready_skip_cap_and_audit():
    store = _InMemoryAuditStore()

    # 4 ambassadors:
    # - 101: missing ICA + Wingspan + brand cert, valid email + phone -> SENT (email + sms)
    # - 102: already compliant -> SKIPPED
    # - 103: missing ICA, email is bounce-suppressed and no phone -> SKIPPED
    # - 104: missing Wingspan, no email and no phone -> SKIPPED
    amb_101 = SimpleNamespace(
        id=101,
        phone="5125550101",
        sms_opt_out=False,
        user=SimpleNamespace(
            pk=501,
            email="alex@ba.test",
            first_name="Alex",
            last_name="Rivera",
        ),
    )
    amb_102 = SimpleNamespace(
        id=102,
        phone="5125550102",
        sms_opt_out=False,
        user=SimpleNamespace(
            pk=502,
            email="ready@ba.test",
            first_name="Sam",
            last_name="Ready",
        ),
    )
    amb_103 = SimpleNamespace(
        id=103,
        phone="",
        sms_opt_out=False,
        user=SimpleNamespace(
            pk=503,
            email="bounced@ba.test",
            first_name="Bounce",
            last_name="Case",
        ),
    )
    amb_104 = SimpleNamespace(
        id=104,
        phone="",
        sms_opt_out=False,
        user=SimpleNamespace(
            pk=504,
            email="",
            first_name="No",
            last_name="Contact",
        ),
    )

    readiness_map = {
        101: BaShiftReadiness(
            ambassador_id=101,
            missing_ica=True,
            missing_wingspan=True,
            missing_brand_cert=True,
            missing_docs=[],
            missing_items=[
                "Independent Contractor Agreement (ICA)",
                "Wingspan payout setup / W-9",
                "Brand readiness certification",
            ],
            is_ready=False,
        ),
        102: BaShiftReadiness(
            ambassador_id=102,
            missing_ica=False,
            missing_wingspan=False,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=[],
            is_ready=True,
        ),
        103: BaShiftReadiness(
            ambassador_id=103,
            missing_ica=True,
            missing_wingspan=False,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=["Independent Contractor Agreement (ICA)"],
            is_ready=False,
        ),
        104: BaShiftReadiness(
            ambassador_id=104,
            missing_ica=False,
            missing_wingspan=True,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=["Wingspan payout setup / W-9"],
            is_ready=False,
        ),
    }

    amb_mgr = MagicMock()
    amb_mgr.select_related.return_value = _FakeQuerySet(
        [amb_101, amb_102, amb_103, amb_104]
    )
    tenant_mgr = MagicMock()
    tenant_mgr.filter.return_value = _FakeQuerySet([SimpleNamespace(name="Liquid Death")])
    hub_mgr = MagicMock()
    hub_mgr.filter.return_value = _FakeQuerySet([SimpleNamespace(code="LD-CERT")])

    sent_emails: list[tuple[str, str, str]] = []
    sent_sms: list[tuple[str, str]] = []

    def _fake_email(to_email, subject, body, *, context="document_expiry", nudge=None):
        sent_emails.append((to_email, subject, body))
        return True

    def _fake_sms(phone, body, *, ambassador=None, context="document_expiry"):
        sent_sms.append((phone, body))
        return True

    mut_obj = TalentReadinessMutations()
    mutation = """
    mutation($ids: [ID!]!, $tid: ID) {
      sendBulkReadinessNudge(ambassadorIds: $ids, tenantId: $tid) {
        success
        message
        sentCount
        skippedCount
      }
    }
    """

    with (
        patch(
            "utils.graphql.permissions.resolve_request_user_access",
            side_effect=_fake_resolve_access,
        ),
        patch.object(AuditLogEntry, "objects", store),
        patch.object(Ambassador, "objects", amb_mgr),
        patch.object(Tenant, "objects", tenant_mgr),
        patch("academy.models.TrainingHub.objects", hub_mgr),
        patch(
            "documents.readiness_schema.compute_ba_shift_readiness",
            return_value=readiness_map,
        ),
        patch(
            "documents.management.commands.send_document_expiry_reminders._send_expiry_email",
            side_effect=_fake_email,
        ),
        patch(
            "documents.management.commands.send_document_expiry_reminders._send_expiry_sms",
            side_effect=_fake_sms,
        ),
        override_settings(ABUSE_GUARDRAILS_ENABLED=False),
    ):
        # Record bounce suppression for 103.
        assert record_email_suppression(
            "bounced@ba.test",
            event_type=EVENT_BOUNCED,
            reason="550 5.1.1 User unknown",
            bounce_type="Permanent",
        )

        # 1) Non-admin refusal (direct + GraphQL on clients & spark).
        for non_admin in (_client_user(), _anon_user()):
            with pytest.raises(PermissionDenied):
                asyncio.run(
                    mut_obj.send_bulk_readiness_nudge(
                        _make_info(non_admin),
                        ambassador_ids=["101"],
                    )
                )
        for schema in (schema_clients, schema_spark):
            denied = asyncio.run(
                schema.execute(
                    mutation,
                    variable_values={"ids": ["101"], "tid": None},
                    context_value=_make_graphql_context(_client_user()),
                )
            )
            assert denied.errors is not None and len(denied.errors) >= 1
        assert sent_emails == []
        assert sent_sms == []

        # 2) Admin call sends to 101, skips 102 (ready), 103 (suppressed), 104 (no contact).
        res = asyncio.run(
            schema_clients.execute(
                mutation,
                variable_values={
                    "ids": [
                        to_base64("AmbassadorType", 101),
                        "102",
                        "103",
                        "104",
                    ],
                    "tid": to_base64("TenantType", 42),
                },
                context_value=_make_graphql_context(_admin_user()),
            )
        )
        assert res.errors is None, res.errors
        payload = res.data["sendBulkReadinessNudge"]
        assert payload["success"] is True
        assert payload["sentCount"] == 1
        assert payload["skippedCount"] == 3

        assert len(sent_emails) == 1
        assert sent_emails[0][0] == "alex@ba.test"
        assert "Independent Contractor Agreement (ICA)" in sent_emails[0][2]
        assert "Wingspan payout setup / W-9" in sent_emails[0][2]
        assert "Text 775-406-0435" in sent_emails[0][2]
        assert "/onboarding" not in sent_emails[0][2]
        assert "/training/LD-CERT" in sent_emails[0][2]

        assert len(sent_sms) == 1
        assert sent_sms[0][0] == "5125550101"
        assert "Liquid Death" in sent_sms[0][1]

        nudge_logs = [r for r in store.rows if r.kind == READINESS_NUDGE_KIND]
        assert len(nudge_logs) == 1
        assert nudge_logs[0].operation == "bulk:ba:101"
        assert nudge_logs[0].tenant_id == 42
        assert nudge_logs[0].params["channels"] == ["email", "sms"]

        # 3) Verify 100-per-call cap trims incoming IDs above MAX_BULK_READINESS_NUDGE_IDS.
        over_cap_ids = [str(i) for i in range(1, MAX_BULK_READINESS_NUDGE_IDS + 15)]
        with patch(
            "documents.readiness_schema.compute_ba_shift_readiness",
            return_value={},
        ) as cap_mock:
            res_cap = asyncio.run(
                schema_spark.execute(
                    mutation,
                    variable_values={"ids": over_cap_ids, "tid": None},
                    context_value=_make_graphql_context(_admin_user()),
                )
            )
            assert res_cap.errors is None, res_cap.errors
            assert len(cap_mock.call_args.args[0]) == MAX_BULK_READINESS_NUDGE_IDS
            assert res_cap.data["sendBulkReadinessNudge"]["sentCount"] == 0
            assert (
                res_cap.data["sendBulkReadinessNudge"]["skippedCount"]
                == len(over_cap_ids)
            )


# ---------------------------------------------------------------------------
# 3. calendarStaffingWeek query (open shifts, BA rollups, daily totals, cover)
# ---------------------------------------------------------------------------


def test_calendar_staffing_week_rollups_open_shifts_live_and_cover_requests():
    tz_utc = datetime.timezone.utc
    # Anchor "now" inside the queried week so all scenarios (live, open, imminent <72h) align.
    now = datetime.datetime(2026, 12, 10, 18, 0, 0, tzinfo=tz_utc)  # Thu 10:00 AM PT
    start_day = datetime.date(2026, 12, 7)
    end_day = datetime.date(2026, 12, 13)

    la_tz = SimpleNamespace(id=1, name="America/Los_Angeles", code="PST", offset=-8)
    tenant_ld = SimpleNamespace(id=10, name="Liquid Death")

    # Event 1 (Thu Dec 10, 10am-2pm PT = 18:00-22:00 UTC): staffed by BA 1 (clocked in now!)
    ev_live = SimpleNamespace(
        id=1001,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001001"),
        name="Whole Foods Austin",
        tenant_id=10,
        tenant=tenant_ld,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=5,
        retailer=SimpleNamespace(name="Whole Foods Market"),
        request_id=None,
        request=None,
        start_time=datetime.datetime(2026, 12, 10, 18, 0, tzinfo=tz_utc),
        end_time=datetime.datetime(2026, 12, 10, 22, 0, tzinfo=tz_utc),
        new_end_time=None,
        date=datetime.datetime(2026, 12, 10, 18, 0, tzinfo=tz_utc),
    )

    # Event 2 (Fri Dec 11, 12pm-4pm PT = 20:00-00:00 UTC): OPEN (0 BAs, needed 2, imminent <30h)
    ev_open = SimpleNamespace(
        id=1002,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001002"),
        name="HEB Mueller Demo",
        tenant_id=10,
        tenant=tenant_ld,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=None,
        retailer=None,
        request_id=77,
        request=SimpleNamespace(retailer_name="H-E-B", ba_count=2),
        start_time=datetime.datetime(2026, 12, 11, 20, 0, tzinfo=tz_utc),
        end_time=datetime.datetime(2026, 12, 12, 0, 0, tzinfo=tz_utc),
        new_end_time=None,
        date=datetime.datetime(2026, 12, 11, 20, 0, tzinfo=tz_utc),
    )

    # Event 3 (Sat Dec 12, 11am-2pm PT = 19:00-22:00 UTC): staffed by BA 2 (unconfirmed, <72h)
    # Also has an unclaimed OpenShift drop from another BA!
    ev_drop = SimpleNamespace(
        id=1003,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001003"),
        name="Target Domain Sampling",
        tenant_id=10,
        tenant=tenant_ld,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=6,
        retailer=SimpleNamespace(name="Target"),
        request_id=None,
        request=None,
        start_time=datetime.datetime(2026, 12, 12, 19, 0, tzinfo=tz_utc),
        end_time=datetime.datetime(2026, 12, 12, 22, 0, tzinfo=tz_utc),
        new_end_time=None,
        date=datetime.datetime(2026, 12, 12, 19, 0, tzinfo=tz_utc),
    )

    # Event 4 (Fri Dec 11, 10am-1pm PT = 18:00-21:00 UTC): staffed by BA 2 (unconfirmed within 24h!)
    ev_unconfirmed = SimpleNamespace(
        id=1004,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000001004"),
        name="Sprouts Sunset Valley",
        tenant_id=10,
        tenant=tenant_ld,
        timezone_id=1,
        timezone=la_tz,
        retailer_id=7,
        retailer=SimpleNamespace(name="Sprouts"),
        request_id=None,
        request=None,
        start_time=datetime.datetime(2026, 12, 11, 18, 0, tzinfo=tz_utc),
        end_time=datetime.datetime(2026, 12, 11, 21, 0, tzinfo=tz_utc),
        new_end_time=None,
        date=datetime.datetime(2026, 12, 11, 18, 0, tzinfo=tz_utc),
    )

    ba_1 = SimpleNamespace(
        id=501,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000000501"),
        phone="5125551111",
        user=SimpleNamespace(first_name="Alice", last_name="Zephyr", email="alice@ba.test"),
    )
    ba_2 = SimpleNamespace(
        id=502,
        uuid=uuid.UUID("00000000-0000-0000-0000-000000000502"),
        phone="5125552222",
        user=SimpleNamespace(first_name="Ben", last_name="Carter", email="ben@ba.test"),
    )

    ae_rows = [
        SimpleNamespace(
            id=1,
            event_id=1001,
            ambassador_id=501,
            ambassador=ba_1,
            confirmed_at=now - datetime.timedelta(hours=12),
            confirmation_requested_at=now - datetime.timedelta(hours=24),
        ),
        SimpleNamespace(
            id=2,
            event_id=1003,
            ambassador_id=502,
            ambassador=ba_2,
            confirmed_at=now - datetime.timedelta(hours=2),
            confirmation_requested_at=now - datetime.timedelta(hours=4),
        ),
        SimpleNamespace(
            id=3,
            event_id=1004,
            ambassador_id=502,
            ambassador=ba_2,
            confirmed_at=None,
            confirmation_requested_at=now - datetime.timedelta(hours=2),
        ),
    ]

    open_shift_drop = SimpleNamespace(
        id=91,
        event_id=1003,
        event=ev_drop,
        released_by=SimpleNamespace(
            first_name="Chris", last_name="Drop", email="chris@ba.test"
        ),
    )

    event_mgr = MagicMock()
    event_mgr.filter.return_value = _FakeQuerySet(
        [ev_live, ev_open, ev_drop, ev_unconfirmed]
    )
    ae_mgr = MagicMock()
    ae_mgr.filter.return_value = _FakeQuerySet(ae_rows)
    os_mgr = MagicMock()
    os_mgr.filter.return_value = _FakeQuerySet([open_shift_drop])
    job_mgr = MagicMock()
    # Event 1002 has Job hourly_rate=$30; Event 1003/1004 fall back to $25 default.
    job_mgr.filter.return_value = _FakeQuerySet([(1002, 30.0, None, 4.0)])

    # BA 1 on Event 1001 has booked AmbassadorJob rate=$32 and is clocked in right now!
    fake_rates = {(1001, 501): 32.0}
    fake_facts = {
        (1001, 501): {
            "first_in": now - datetime.timedelta(minutes=20),
            "last_out": None,
            "latest_kind": "clock_in",
        }
    }
    fake_readiness = {
        501: BaShiftReadiness(
            ambassador_id=501,
            missing_ica=False,
            missing_wingspan=False,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=[],
            is_ready=True,
        ),
        502: BaShiftReadiness(
            ambassador_id=502,
            missing_ica=False,
            missing_wingspan=True,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=["Wingspan payout setup / W-9"],
            is_ready=False,
        ),
    }

    with (
        patch.object(Event, "objects", event_mgr),
        patch.object(AmbassadorEvent, "objects", ae_mgr),
        patch.object(OpenShift, "objects", os_mgr),
        patch.object(Job, "objects", job_mgr),
        patch("events.calendar_staffing._open_shift_event_ids", return_value={1001}),
        patch("events.calendar_staffing.clock_facts", return_value=fake_facts) as cf_mock,
        patch("events.calendar_staffing.rate_map", return_value=fake_rates) as rm_mock,
        patch(
            "events.calendar_staffing.compute_ba_shift_readiness",
            return_value=fake_readiness,
        ) as rd_mock,
    ):
        payload = build_calendar_staffing_week_sync(
            start=start_day,
            end=end_day,
            tenant_pk=10,
            now=now,
        )

    # Constant batched lookups — each helper called exactly ONCE!
    assert cf_mock.call_count == 1
    assert rm_mock.call_count == 1
    assert rd_mock.call_count == 1
    assert ae_mgr.filter.call_count == 1
    assert job_mgr.filter.call_count == 1

    assert payload.start_date == "2026-12-07"
    assert payload.end_date == "2026-12-13"

    # 1) Open shifts: Event 1002 (0 assigned, 2 needed, 4h @ $30/hr = $120 per slot)
    assert len(payload.open_shifts) == 1
    os_item = payload.open_shifts[0]
    assert os_item.event_uuid == str(ev_open.uuid)
    assert os_item.date == "2026-12-11"
    assert os_item.needed_count == 2
    assert os_item.assigned_count == 0
    assert os_item.hours == 4.0
    assert os_item.estimated_pay == 120.0
    assert os_item.status == "open"

    # 2) BA rows: sorted by hours desc -> Ben (6h @ $25 = $150), Alice (4h @ $32 = $128)
    assert len(payload.ba_rows) == 2
    ben_row, alice_row = payload.ba_rows
    assert ben_row.name == "Ben Carter"
    assert ben_row.total_hours == 6.0
    assert ben_row.hourly_rate == DEFAULT_HOURLY_RATE
    assert ben_row.estimated_pay == 150.0
    assert ben_row.is_compliance_ready is False
    assert ben_row.readiness_missing == ["Wingspan payout setup / W-9"]
    assert len(ben_row.shifts) == 2
    assert ben_row.shifts[0].status == "unconfirmed"

    assert alice_row.name == "Alice Zephyr"
    assert alice_row.total_hours == 4.0
    assert alice_row.hourly_rate == 32.0
    assert alice_row.estimated_pay == 128.0
    assert alice_row.is_compliance_ready is True
    assert alice_row.shifts[0].is_live_now is True
    assert alice_row.shifts[0].status == "clocked_in"

    # 3) Daily totals: 7 entries for Dec 7..13
    assert len(payload.daily_totals) == 7
    by_day = {d.date: d for d in payload.daily_totals}
    # Thu Dec 10: 1 staffed shift (4h, $128)
    assert by_day["2026-12-10"].shift_count == 1
    assert by_day["2026-12-10"].open_count == 0
    assert by_day["2026-12-10"].total_hours == 4.0
    assert by_day["2026-12-10"].estimated_pay == 128.0
    # Fri Dec 11: Event 1002 (open, 2 needed * 4h @ $30 = 8h, $240) + Event 1004 (Ben, 3h @ $25 = $75)
    assert by_day["2026-12-11"].shift_count == 2
    assert by_day["2026-12-11"].open_count == 1
    assert by_day["2026-12-11"].total_hours == 11.0
    assert by_day["2026-12-11"].estimated_pay == 315.0
    # Sat Dec 12: Event 1003 (Ben, 3h @ $25 = $75)
    assert by_day["2026-12-12"].shift_count == 1
    assert by_day["2026-12-12"].total_hours == 3.0
    assert by_day["2026-12-12"].estimated_pay == 75.0
    # Empty days stay zeroed
    assert by_day["2026-12-07"].shift_count == 0

    # 4) activeShiftsNow: Event 1001 is live right now
    assert len(payload.active_shifts_now) == 1
    assert payload.active_shifts_now[0].event_uuid == str(ev_live.uuid)
    assert payload.active_shifts_now[0].is_live_now is True
    assert payload.active_shifts_now[0].status == "live"

    # 5) openCoverRequests:
    #    - ev_unconfirmed (urgent <24h, unconfirmed BA)
    #    - ev_open (unassigned <72h, hourlyRate=$30)
    #    - ev_drop (OpenShift drop by Chris Drop)
    cover_by_uuid = {c.event_uuid: c for c in payload.open_cover_requests}
    assert str(ev_drop.uuid) in cover_by_uuid
    assert "Chris Drop" in cover_by_uuid[str(ev_drop.uuid)].reason
    assert str(ev_open.uuid) in cover_by_uuid
    assert "Unassigned" in cover_by_uuid[str(ev_open.uuid)].reason
    assert cover_by_uuid[str(ev_open.uuid)].hourly_rate == 30.0
    assert str(ev_unconfirmed.uuid) in cover_by_uuid
    assert "Unconfirmed BA: Ben Carter" in cover_by_uuid[str(ev_unconfirmed.uuid)].reason
    assert cover_by_uuid[str(ev_unconfirmed.uuid)].is_urgent is True
    # Urgent cover requests are sorted ahead of non-urgent ones.
    assert payload.open_cover_requests[0].is_urgent is True


def test_calendar_staffing_week_graphql_admin_only_and_date_validation():
    q_obj = CalendarStaffingQueries()
    gql = """
    query($s: String!, $e: String!, $tid: ID) {
      calendarStaffingWeek(startDate: $s, endDate: $e, tenantId: $tid) {
        startDate
        endDate
        openShifts { eventId eventUuid eventName brandName store date startTime endTime hours estimatedPay status neededCount assignedCount isLiveNow }
        baRows { ambassadorId ambassadorUuid name phone hourlyRate totalHours estimatedPay isComplianceReady readinessMissing shifts { eventId } }
        dailyTotals { date shiftCount openCount totalHours estimatedPay }
        activeShiftsNow { eventId isLiveNow }
        openCoverRequests { eventId eventUuid eventName brandName date startTime reason hourlyRate isUrgent }
      }
    }
    """

    with (
        patch(
            "utils.graphql.permissions.resolve_request_user_access",
            side_effect=_fake_resolve_access,
        ),
        patch(
            "events.calendar_staffing.build_calendar_staffing_week_sync",
            return_value=build_calendar_staffing_week_sync.__annotations__ and None,
        ) as stub_build,
        override_settings(ABUSE_GUARDRAILS_ENABLED=False),
    ):
        # 1) Direct resolver denies non-admins.
        for non_admin in (_client_user(), _anon_user()):
            with pytest.raises(PermissionDenied):
                asyncio.run(
                    q_obj.calendar_staffing_week(
                        _make_info(non_admin),
                        start_date="2026-12-07",
                        end_date="2026-12-13",
                    )
                )

        # 2) GraphQL execution denies client on BOTH schema_clients and schema_spark.
        for schema in (schema_clients, schema_spark):
            denied = asyncio.run(
                schema.execute(
                    gql,
                    variable_values={"s": "2026-12-07", "e": "2026-12-13", "tid": None},
                    context_value=_make_graphql_context(_client_user()),
                )
            )
            assert denied.errors is not None and len(denied.errors) >= 1
        assert stub_build.call_count == 0

        # 3) Admin executes cleanly on both schemas with valid dates; bad dates return GraphQLError.
        from events.calendar_staffing import CalendarStaffingWeekPayload

        stub_build.return_value = CalendarStaffingWeekPayload(
            start_date="2026-12-07",
            end_date="2026-12-13",
        )
        for schema in (schema_clients, schema_spark):
            ok = asyncio.run(
                schema.execute(
                    gql,
                    variable_values={
                        "s": "2026-12-07",
                        "e": "2026-12-13",
                        "tid": to_base64("TenantType", 9),
                    },
                    context_value=_make_graphql_context(_admin_user()),
                )
            )
            assert ok.errors is None, ok.errors
            assert ok.data["calendarStaffingWeek"]["startDate"] == "2026-12-07"
            assert ok.data["calendarStaffingWeek"]["endDate"] == "2026-12-13"

        bad = asyncio.run(
            schema_clients.execute(
                gql,
                variable_values={"s": "2026-12-14", "e": "2026-12-07", "tid": None},
                context_value=_make_graphql_context(_admin_user()),
            )
        )
        assert bad.errors is not None and "endDate" in bad.errors[0].message


# ---------------------------------------------------------------------------
# 4. SQL compilation checks for all new ORM queries (no Postgres required)
# ---------------------------------------------------------------------------


def test_new_talent_and_calendar_staffing_orm_queries_compile_to_valid_sql():
    now = timezone.now()
    lo = datetime.date(2026, 12, 6)
    hi = datetime.date(2026, 12, 14)

    querysets = [
        Event.objects.filter(active_event_q(""))
        .filter(co_activation_host__isnull=True, tenant_id=1)
        .filter(
            Q(start_time__date__range=(lo, hi))
            | Q(start_time__isnull=True, date__date__range=(lo, hi))
        )
        .select_related("tenant", "timezone", "request", "retailer", "status")
        .order_by("start_time", "date", "id"),
        OpenShift.objects.filter(
            active_event_q("event__"),
            claimed_at__isnull=True,
            event__isnull=False,
            event__co_activation_host__isnull=True,
            event__tenant_id=1,
        )
        .filter(
            Q(event__start_time__gte=now - datetime.timedelta(hours=2))
            | Q(
                event__start_time__isnull=True,
                event__date__gte=now - datetime.timedelta(hours=24),
            )
        )
        .select_related(
            "event",
            "event__tenant",
            "event__timezone",
            "event__request",
            "event__retailer",
            "released_by",
        )
        .order_by("event__start_time", "event__date", "id"),
        AmbassadorEvent.objects.filter(
            event_id__in=[1, 2],
            is_approved=True,
            ambassador__isnull=False,
        )
        .select_related("ambassador", "ambassador__user")
        .order_by("id"),
        Job.objects.filter(event_id__in=[1, 2], deleted_at__isnull=True)
        .order_by("created_at", "id")
        .values_list("event_id", "hourly_rate", "rate__amount", "total_hours"),
        Ambassador.objects.select_related("user").filter(id__in=[1, 2]),
    ]

    for qs in querysets:
        sql, params = qs.query.get_compiler("default").as_sql()
        assert sql
        assert isinstance(params, tuple)


# ---------------------------------------------------------------------------
# 5. Strawberry 0.345 zero repo-local deprecation warnings & SDL compatibility
# ---------------------------------------------------------------------------


def test_zero_repo_local_strawberry_deprecation_warnings_and_preserved_dict_scalar():
    import strawberry
    from strawberry.extensions import (
        MaxAliasesLimiter,
        MaxTokensLimiter,
        QueryDepthLimiter,
        SchemaExtension,
    )

    from utils.abuse.graphql_extension import ClientsGuardrails, guardrail_extensions
    from utils.graphql.monitored_schema import MonitoredJwtSchema

    repo_root = str(Path(__file__).resolve().parents[2])

    @strawberry.type
    class _CheckQuery:
        @strawberry.field
        def ping(self) -> str:
            return "ok"

    @strawberry.type
    class _CheckMutation:
        @strawberry.mutation
        def theme(self, input: CreateOrUpdateTenantThemeInput) -> str:
            return str(input.css_variables)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        test_schema = MonitoredJwtSchema(
            query=_CheckQuery,
            mutation=_CheckMutation,
            extensions=[*guardrail_extensions(ClientsGuardrails)],
        )

    repo_deprecations = [
        f"{w.filename}:{w.lineno}: {w.message}"
        for w in caught
        if issubclass(w.category, DeprecationWarning)
        and str(w.filename).startswith(repo_root)
        and "/.venv/" not in str(w.filename)
    ]
    assert repo_deprecations == [], f"Unexpected repo DeprecationWarnings: {repo_deprecations}"

    # No schema passes deprecated extension instances; factories build fresh limiters per call.
    for schema in (schema_clients, schema_spark, schema_ambassador, schema_mobile, test_schema):
        assert not any(isinstance(ext, SchemaExtension) for ext in schema.extensions)
        resolved = list(schema.get_extensions())
        ext_types = [type(e) for e in resolved]
        assert MaxTokensLimiter in ext_types
        assert QueryDepthLimiter in ext_types
        assert MaxAliasesLimiter in ext_types

    # Exact SDL compatibility preserved for CreateOrUpdateTenantThemeInput.cssVariables!
    sdl = schema_clients.as_str()
    assert "cssVariables: dict = null" in sdl
    assert "\nscalar dict" in sdl or sdl.startswith("scalar dict")

    # And CreateOrUpdateTenantThemeInput accepts a dict payload cleanly.
    with override_settings(ABUSE_GUARDRAILS_ENABLED=False):
        res = asyncio.run(
            test_schema.execute(
                "mutation($i: CreateOrUpdateTenantThemeInput!) { theme(input: $i) }",
                variable_values={
                    "i": {
                        "tenantId": "1",
                        "colorScheme": "DARK",
                        "cssVariables": {"--color-primary": "oklch(50% 0.2 200)"},
                    }
                },
                context_value=_make_graphql_context(_admin_user()),
            )
        )
    assert res.errors is None, res.errors
    assert "--color-primary" in res.data["theme"]
