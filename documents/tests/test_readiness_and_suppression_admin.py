"""SQLite-safe unit & SQL-compilation tests for:

1. ``documents.readiness.compute_ba_shift_readiness`` (batched zero-N+1 checks
   for ICA, Wingspan/W-9, brand readiness certification, and required credentials).
2. ``send_document_expiry_reminders --readiness-hours`` pre-shift readiness nudges
   with ``AuditLogEntry(kind="readiness_nudge")`` + cache deduplication, cancelled
   event filtering, dry-run mode, and ``--readiness-hours 0`` skip.
3. ``LiveBoardBA`` and ``SmartBaMatch`` compliance readiness fields
   (``isComplianceReady`` / ``readinessMissing``).
4. ``utils.email_suppression.list_suppressed_emails`` / ``count_suppressed_emails``
   and Ignite-admin-only GraphQL APIs (``suppressedEmails``, ``unsuppressEmail``,
   ``emailDeliveryConfigHealth``) on ``schema_clients``.
5. Composite PostgreSQL indexes on ``Recap``, ``CustomRecap``, and
   ``AmbassadorEvent`` plus SQL compilation of indexed queries & new ORM queries.
"""

from __future__ import annotations

import asyncio
import datetime
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache as django_cache
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db.models import Q
from django.http import HttpRequest
from django.test import override_settings
from django.utils import timezone

from academy.models import BrandCertification, TrainingHub
from ambassadors.models import Ambassador, AmbassadorEvent
from config.schema_client import schema_clients
from documents.models import AmbassadorDocument, DocumentStatus, DocumentType, VerificationStatus
from documents.readiness import (
    READINESS_NUDGE_KIND,
    BaShiftReadiness,
    compute_ba_shift_readiness,
    readiness_nudge_cache_key,
    readiness_nudge_operation,
)
from events.cancelled import active_event_q
from events.live_board import LiveBoardBA
from events.models import PayrollApproval
from legal.models import LegalAcceptance
from recaps.models import CustomRecap, Recap
from staffing.matching import SmartBaSignalInput, score_smart_ba_candidate
from staffing.schema import SmartBaMatch, _match_type
from tenants.schema import SystemHealthMutations, SystemHealthQueries
from utils.abuse.models import AuditLogEntry
from utils.email_suppression import (
    EVENT_BOUNCED,
    EVENT_COMPLAINED,
    EVENT_UNSUPPRESSED,
    SUPPRESSION_KIND,
    count_suppressed_emails,
    is_email_suppressed,
    list_suppressed_emails,
    record_email_suppression,
    unsuppress_email,
)
from wingspan.models import NotifiedWingspanPayment


@pytest.fixture(autouse=True)
def _clean_cache():
    django_cache.clear()
    yield
    django_cache.clear()


def _make_info(user, request: HttpRequest | None = None):
    req = request if request is not None else HttpRequest()
    req.user = user
    return SimpleNamespace(context=SimpleNamespace(request=req))


class _FakeQuerySet:
    """Minimal chainable fake queryset for SQLite-safe unit tests."""

    def __init__(self, rows: list):
        self._rows = list(rows)

    def filter(self, *args, **kwargs):
        return self

    def exclude(self, *args, **kwargs):
        return self

    def select_related(self, *args, **kwargs):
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
            out = [
                tuple(getattr(r, f) for f in fields)
                for r in self._rows
            ]
            return _FakeQuerySet(out)
        return _FakeQuerySet(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def count(self) -> int:
        return len(self._rows)

    def update(self, **kwargs) -> int:
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)


class _InMemoryAuditStore:
    """In-memory fake for ``AuditLogEntry.objects`` (SQLite-safe)."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self._next_id = 1
        self._clock = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=datetime.timezone.utc)

    def create(self, **kwargs):
        self._clock += datetime.timedelta(seconds=1)
        row = SimpleNamespace(
            id=self._next_id,
            created_at=self._clock,
            **kwargs,
        )
        self._next_id += 1
        self.rows.append(row)
        return row

    def filter(self, **kwargs):
        matched = list(self.rows)
        if "kind" in kwargs:
            matched = [r for r in matched if r.kind == kwargs["kind"]]
        if "user_email" in kwargs:
            matched = [r for r in matched if r.user_email == kwargs["user_email"]]
        if "user_email__in" in kwargs:
            allowed = set(kwargs["user_email__in"])
            matched = [r for r in matched if r.user_email in allowed]
        if "operation__in" in kwargs:
            allowed_ops = set(kwargs["operation__in"])
            matched = [r for r in matched if r.operation in allowed_ops]
        return _AuditQuery(matched)


class _AuditQuery:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = list(rows)

    def order_by(self, *fields: str):
        rows = list(self._rows)
        if fields and fields[0].startswith("-"):
            rows.sort(key=lambda r: (r.created_at, r.id), reverse=True)
        else:
            rows.sort(key=lambda r: (r.created_at, r.id))
        return _AuditQuery(rows)

    def only(self, *fields: str):
        return self

    def values_list(self, *fields: str, flat: bool = False):
        if flat and len(fields) == 1:
            return [getattr(r, fields[0]) for r in self._rows]
        return [tuple(getattr(r, f) for f in fields) for r in self._rows]

    def first(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


# ---------------------------------------------------------------------------
# 1. compute_ba_shift_readiness (batched, zero N+1)
# ---------------------------------------------------------------------------


def test_compute_ba_shift_readiness_empty_input():
    assert compute_ba_shift_readiness([]) == {}


def test_compute_ba_shift_readiness_batched_scenarios():
    today = timezone.now().date()
    future = today + datetime.timedelta(days=30)
    past = today - datetime.timedelta(days=5)

    # 4 BAs evaluated in one batched call:
    # - BA 1: fully ready (LegalAcceptance terms, Wingspan payment, brand certified, active alcohol_cert)
    # - BA 2: ICA via AmbassadorDocument + W-9 via AmbassadorDocument, but missing brand cert & alcohol_cert
    # - BA 3: paid PayrollApproval, expired W-9/ICA docs ignored, needs brand re-cert
    # - BA 4: missing everything
    amb_rows = [(1, 101), (2, 102), (3, 103), (4, 104)]
    legal_users = [101]
    wingspan_users = [101]
    payroll_ambs = [3]
    doc_rows = [
        # BA 1: active alcohol cert
        (1, DocumentType.ALCOHOL_CERT, "TX TABC", "tabc.pdf", future),
        # BA 2: ICA + W-9 uploaded as documents
        (2, DocumentType.OTHER, "Signed ICA 2026", "ica.pdf", None),
        (2, DocumentType.OTHER, "W-9 Tax Form", "w9_2026.pdf", None),
        # BA 3: expired ICA doc + expired alcohol_cert (must be ignored!)
        (3, DocumentType.OTHER, "Independent Contractor Agreement", "old_ica.pdf", past),
        (3, DocumentType.ALCOHOL_CERT, "Expired TABC", "old_tabc.pdf", past),
    ]
    hub = SimpleNamespace(
        id=9,
        tenant_id=55,
        code="LD-ABC123",
        is_active=True,
        enforcement_mode=TrainingHub.ENFORCEMENT_REQUIRED_CLAIM,
        required_credentials=[DocumentType.ALCOHOL_CERT],
    )

    amb_mgr = MagicMock()
    amb_mgr.filter.return_value = _FakeQuerySet(amb_rows)
    legal_mgr = MagicMock()
    legal_mgr.filter.return_value = _FakeQuerySet(legal_users)
    ws_mgr = MagicMock()
    ws_mgr.filter.return_value = _FakeQuerySet(wingspan_users)
    pay_mgr = MagicMock()
    pay_mgr.filter.return_value = _FakeQuerySet(payroll_ambs)
    doc_mgr = MagicMock()
    doc_mgr.filter.return_value = _FakeQuerySet(doc_rows)

    with (
        patch.object(Ambassador, "objects", amb_mgr),
        patch.object(LegalAcceptance, "objects", legal_mgr),
        patch.object(NotifiedWingspanPayment, "objects", ws_mgr),
        patch.object(PayrollApproval, "objects", pay_mgr),
        patch.object(AmbassadorDocument, "objects", doc_mgr),
        patch("academy.readiness.active_hub_for_tenant", return_value=hub),
        patch(
            "academy.readiness.certified_ambassador_ids_for_tenant",
            return_value=({1}, {3}, True),
        ) as cert_mock,
    ):
        result = compute_ba_shift_readiness(
            [1, 2, 3, 4, 2],  # duplicate id deduped
            tenant_id=55,
            event_state="tx",
        )

    # Exactly ONE batched query per table (zero N+1 across 4 BAs)
    assert amb_mgr.filter.call_count == 1
    assert legal_mgr.filter.call_count == 1
    assert ws_mgr.filter.call_count == 1
    assert pay_mgr.filter.call_count == 1
    assert doc_mgr.filter.call_count == 1
    assert cert_mock.call_count == 1

    r1 = result[1]
    assert isinstance(r1, BaShiftReadiness)
    assert r1.is_ready is True
    assert r1.missing_ica is False
    assert r1.missing_wingspan is False
    assert r1.missing_brand_cert is False
    assert r1.missing_docs == []
    assert r1.missing_items == []

    r2 = result[2]
    assert r2.is_ready is False
    assert r2.missing_ica is False
    assert r2.missing_wingspan is False
    assert r2.missing_brand_cert is True
    assert r2.missing_docs == [DocumentType.ALCOHOL_CERT]
    assert "Brand readiness certification" in r2.missing_items
    assert any("(TX)" in item for item in r2.missing_items)

    r3 = result[3]
    assert r3.is_ready is False
    assert r3.missing_ica is True  # expired ICA doc did not count
    assert r3.missing_wingspan is False  # satisfied via paid PayrollApproval
    assert r3.missing_brand_cert is True
    assert "Brand readiness re-certification" in r3.missing_items
    assert DocumentType.ALCOHOL_CERT in r3.missing_docs

    r4 = result[4]
    assert r4.is_ready is False
    assert r4.missing_ica is True
    assert r4.missing_wingspan is True
    assert r4.missing_brand_cert is True
    assert r4.missing_docs == [DocumentType.ALCOHOL_CERT]
    assert len(r4.missing_items) == 4


def test_compute_ba_shift_readiness_enforcement_off_skips_brand_cert():
    hub = SimpleNamespace(
        id=10,
        tenant_id=77,
        code="OFF-1",
        is_active=True,
        enforcement_mode=TrainingHub.ENFORCEMENT_OFF,
        required_credentials=[],
    )
    amb_mgr = MagicMock()
    amb_mgr.filter.return_value = _FakeQuerySet([(1, 101)])
    legal_mgr = MagicMock()
    legal_mgr.filter.return_value = _FakeQuerySet([101])
    ws_mgr = MagicMock()
    ws_mgr.filter.return_value = _FakeQuerySet([101])
    pay_mgr = MagicMock()
    pay_mgr.filter.return_value = _FakeQuerySet([])
    doc_mgr = MagicMock()
    doc_mgr.filter.return_value = _FakeQuerySet([])

    with (
        patch.object(Ambassador, "objects", amb_mgr),
        patch.object(LegalAcceptance, "objects", legal_mgr),
        patch.object(NotifiedWingspanPayment, "objects", ws_mgr),
        patch.object(PayrollApproval, "objects", pay_mgr),
        patch.object(AmbassadorDocument, "objects", doc_mgr),
        patch("academy.readiness.active_hub_for_tenant", return_value=hub),
        patch("academy.readiness.certified_ambassador_ids_for_tenant") as cert_mock,
    ):
        res = compute_ba_shift_readiness([1], tenant_id=77)

    assert cert_mock.call_count == 0
    assert res[1].missing_brand_cert is False
    assert res[1].is_ready is True


# ---------------------------------------------------------------------------
# 2. Pre-shift readiness nudges in send_document_expiry_reminders + dedupe
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_send_document_expiry_reminders_readiness_nudges_and_dedupe():
    nudges = AuditLogEntry.objects.filter(kind=READINESS_NUDGE_KIND)
    now = timezone.now()
    tenant = SimpleNamespace(id=42, name="Liquid Death")
    state = SimpleNamespace(code="TX")
    event = SimpleNamespace(
        id=900,
        name="HEB Austin #12",
        tenant_id=42,
        tenant=tenant,
        state=state,
        request=None,
        start_time=now + datetime.timedelta(hours=36),
        date=now + datetime.timedelta(hours=36),
    )
    user_missing = SimpleNamespace(
        id=201, pk=201, email="ba.missing@ignite.test", first_name="Alex", last_name="Rivera"
    )
    amb_missing = SimpleNamespace(
        id=301, user_id=201, user=user_missing, phone="5125550199", sms_opt_out=False
    )
    user_ready = SimpleNamespace(
        id=202, pk=202, email="ba.ready@ignite.test", first_name="Sam", last_name="Ready"
    )
    amb_ready = SimpleNamespace(
        id=302, user_id=202, user=user_ready, phone="5125550100", sms_opt_out=False
    )

    ae_missing = SimpleNamespace(
        id=1, tenant_id=42, event_id=900, event=event, ambassador_id=301, ambassador=amb_missing
    )
    ae_ready = SimpleNamespace(
        id=2, tenant_id=42, event_id=900, event=event, ambassador_id=302, ambassador=amb_ready
    )

    readiness_map = {
        301: BaShiftReadiness(
            ambassador_id=301,
            missing_ica=True,
            missing_wingspan=True,
            missing_brand_cert=True,
            missing_docs=[DocumentType.ALCOHOL_CERT],
            missing_items=[
                "Independent Contractor Agreement (ICA)",
                "Wingspan payout setup / W-9",
                "Brand readiness certification",
                "Alcohol Server Cert (TABC / TIPS) (TX)",
            ],
            is_ready=False,
        ),
        302: BaShiftReadiness(
            ambassador_id=302,
            missing_ica=False,
            missing_wingspan=False,
            missing_brand_cert=False,
            missing_docs=[],
            missing_items=[],
            is_ready=True,
        ),
    }

    doc_mgr = MagicMock()
    doc_mgr.filter.return_value = _FakeQuerySet([])
    doc_mgr.select_related.return_value = _FakeQuerySet([])
    cert_mgr = MagicMock()
    cert_mgr.select_related.return_value = _FakeQuerySet([])
    hub_mgr = MagicMock()
    hub_mgr.filter.return_value = _FakeQuerySet(
        [SimpleNamespace(id=1, tenant_id=42, code="LD-777", quiz_version=1)]
    )
    ae_mgr = MagicMock()
    ae_mgr.select_related.return_value = _FakeQuerySet([ae_missing, ae_ready])

    sent_emails: list[tuple[str, str, str]] = []
    sent_sms: list[tuple[str, str]] = []

    def _fake_email(to_email, subject, body, *, context="document_expiry", nudge=None):
        sent_emails.append((to_email, subject, body))
        return True

    def _fake_sms(phone, body, *, ambassador=None, context="document_expiry"):
        sent_sms.append((phone, body))
        return True

    with (
        patch.object(AmbassadorDocument, "objects", doc_mgr),
        patch.object(BrandCertification, "objects", cert_mgr),
        patch.object(TrainingHub, "objects", hub_mgr),
        patch.object(AmbassadorEvent, "objects", ae_mgr),
        patch("documents.readiness.compute_ba_shift_readiness", return_value=readiness_map),
        patch(
            "documents.management.commands.send_document_expiry_reminders._send_expiry_email",
            side_effect=_fake_email,
        ),
        patch(
            "documents.management.commands.send_document_expiry_reminders._send_expiry_sms",
            side_effect=_fake_sms,
        ),
    ):
        # 1) --readiness-hours 0 skips readiness nudges completely.
        out_skip = io.StringIO()
        call_command("send_document_expiry_reminders", "--readiness-hours", "0", stdout=out_skip)
        assert sent_emails == []
        assert sent_sms == []
        assert not nudges.exists()

        # 2) --dry-run logs without sending or writing AuditLogEntry.
        out_dry = io.StringIO()
        call_command(
            "send_document_expiry_reminders",
            "--readiness-hours",
            "72",
            "--dry-run",
            stdout=out_dry,
        )
        assert "[dry-run] readiness amb=301 event=900" in out_dry.getvalue()
        assert sent_emails == []
        assert sent_sms == []
        assert not nudges.exists()

        # 3) Live run nudges BA 301 once (Email + SMS) and skips ready BA 302.
        out_live = io.StringIO()
        call_command("send_document_expiry_reminders", "--readiness-hours", "72", stdout=out_live)
        assert len(sent_emails) == 1
        assert len(sent_sms) == 1
        assert sent_emails[0][0] == "ba.missing@ignite.test"
        assert "Independent Contractor Agreement (ICA)" in sent_emails[0][2]
        assert "Wingspan payout setup / W-9" in sent_emails[0][2]
        assert "Text 775-406-0435" in sent_emails[0][2]
        assert "/onboarding" not in sent_emails[0][2] + sent_sms[0][1]
        assert "/training/LD-777" in sent_emails[0][2]
        assert "Liquid Death" in sent_sms[0][1]
        assert nudges.get().operation == readiness_nudge_operation(301, 900)
        assert nudges.get().params["channels"] == ["email", "sms"]
        assert django_cache.get(readiness_nudge_cache_key(301, 900)) is True

        # 4) Second run is deduplicated by cache + AuditLogEntry (zero repeat sends).
        out_repeat = io.StringIO()
        call_command("send_document_expiry_reminders", "--readiness-hours", "72", stdout=out_repeat)
        assert len(sent_emails) == 1
        assert len(sent_sms) == 1
        assert nudges.count() == 1

        # 5) Even after cache clear, AuditLogEntry still prevents re-sending!
        django_cache.clear()
        call_command("send_document_expiry_reminders", "--readiness-hours", "72", stdout=io.StringIO())
        assert len(sent_emails) == 1
        assert len(sent_sms) == 1


# ---------------------------------------------------------------------------
# 3. LiveBoardBA & SmartBaMatch readiness fields
# ---------------------------------------------------------------------------


def test_live_board_ba_and_smart_ba_match_expose_readiness_fields():
    ba = LiveBoardBA(
        ambassador_uuid="00000000-0000-0000-0000-000000000001",
        name="Jordan Lee",
        status="upcoming",
        is_compliance_ready=False,
        readiness_missing=["Independent Contractor Agreement (ICA)", "Wingspan payout setup / W-9"],
    )
    assert ba.is_compliance_ready is False
    assert len(ba.readiness_missing) == 2

    scored = score_smart_ba_candidate(
        SmartBaSignalInput(
            ba_id=10,
            ba_uuid="00000000-0000-0000-0000-000000000010",
            name="Jordan Lee",
            email="jordan@test.co",
            phone="5125550101",
            units_per_hour=12.5,
            reliability_rate=96.0,
            on_time_checkins=9,
            total_tracked_shifts=10,
            brand_gigs=3,
            brand_certified=True,
            has_active_cert_doc=True,
            is_favorited=False,
            distance_miles=5.0,
            same_state=True,
            is_available=True,
            is_compliance_ready=False,
            readiness_missing=("Wingspan payout setup / W-9",),
        )
    )
    assert scored["is_compliance_ready"] is False
    assert scored["readiness_missing"] == ["Wingspan payout setup / W-9"]

    match_dto = _match_type(scored)
    assert isinstance(match_dto, SmartBaMatch)
    assert match_dto.is_compliance_ready is False
    assert match_dto.readiness_missing == ["Wingspan payout setup / W-9"]

    sdl = schema_clients.as_str()
    assert "isComplianceReady: Boolean!" in sdl
    assert "readinessMissing: [String!]!" in sdl


# ---------------------------------------------------------------------------
# 4. list_suppressed_emails, unsuppressEmail & emailDeliveryConfigHealth
# ---------------------------------------------------------------------------


def test_list_and_count_suppressed_emails_latest_status_ordering():
    store = _InMemoryAuditStore()
    with patch("utils.abuse.models.AuditLogEntry.objects", store):
        assert list_suppressed_emails() == []
        assert count_suppressed_emails() == 0

        assert record_email_suppression(
            "first@brand.co",
            event_type=EVENT_BOUNCED,
            reason="550 User unknown",
            bounce_type="Permanent",
            svix_id="msg_1",
        )
        assert record_email_suppression(
            "Second@Brand.co",
            event_type=EVENT_COMPLAINED,
            reason="Marked as spam",
            svix_id="msg_2",
        )
        assert record_email_suppression(
            "third@brand.co",
            event_type=EVENT_BOUNCED,
            reason="Mailbox disabled",
            bounce_type="Permanent",
            svix_id="msg_3",
        )
        # Unsuppress second -> excluded from list & count.
        assert unsuppress_email("second@brand.co", actor=SimpleNamespace(pk=7, email="ops@igniteproductions.co", is_staff=True))
        assert is_email_suppressed("second@brand.co") is False

        listed = list_suppressed_emails(limit=10)
        assert [r["email"] for r in listed] == ["third@brand.co", "first@brand.co"]
        assert listed[0]["event_type"] == EVENT_BOUNCED
        assert listed[0]["reason"] == "Mailbox disabled"
        assert listed[0]["bounce_type"] == "Permanent"
        assert listed[0]["svix_id"] == "msg_3"
        assert listed[0]["suppressed_at"]
        assert count_suppressed_emails() == 2

        # Limit respected.
        assert [r["email"] for r in list_suppressed_emails(limit=1)] == ["third@brand.co"]
        assert list_suppressed_emails(limit=0) == []

        # Re-bouncing second puts it back at the top (newest first).
        assert record_email_suppression(
            "second@brand.co",
            event_type=EVENT_BOUNCED,
            reason="Hard bounce again",
            bounce_type="Permanent",
            svix_id="msg_4",
        )
        listed2 = list_suppressed_emails(limit=10)
        assert [r["email"] for r in listed2] == [
            "second@brand.co",
            "third@brand.co",
            "first@brand.co",
        ]
        assert count_suppressed_emails() == 3


def test_suppressed_emails_and_config_health_graphql_admin_only_gate():
    store = _InMemoryAuditStore()
    admin_user = SimpleNamespace(
        pk=1, id=1, is_authenticated=True, is_staff=True, is_superuser=False, email="kyle@igniteproductions.co"
    )
    client_user = SimpleNamespace(
        pk=2, id=2, is_authenticated=True, is_staff=False, is_superuser=False, email="brand@client.co"
    )
    anon_user = SimpleNamespace(pk=None, is_authenticated=False, email="")

    async def _fake_resolve_access(user, *, request=None):
        if getattr(user, "is_staff", False):
            return ("spark-admin", True, False, user.email)
        return ("client", False, False, getattr(user, "email", ""))

    queries_obj = SystemHealthQueries()
    mutations_obj = SystemHealthMutations()

    with (
        patch("utils.abuse.models.AuditLogEntry.objects", store),
        patch("tenants.schema.resolve_request_user_access", side_effect=_fake_resolve_access),
        patch("utils.graphql.permissions.resolve_request_user_access", side_effect=_fake_resolve_access),
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=False,
            RESEND_API_KEY="re_live_super_secret_key_DO_NOT_EXPOSE",
            RESEND_WEBHOOK_SECRET="whsec_super_secret_DO_NOT_EXPOSE",
            POS_INBOUND_EMAIL_SECRET="",
        ),
    ):
        record_email_suppression(
            "bounced@acme.co",
            event_type=EVENT_BOUNCED,
            reason="550 Invalid recipient",
            bounce_type="Permanent",
            svix_id="msg_gql_1",
        )

        # 1) Direct resolver calls reject client & anonymous users with PermissionDenied.
        for non_admin in (client_user, anon_user):
            with pytest.raises(PermissionDenied):
                asyncio.run(queries_obj.suppressed_emails(_make_info(non_admin), limit=50))
            with pytest.raises(PermissionDenied):
                asyncio.run(queries_obj.email_delivery_config_health(_make_info(non_admin)))
            with pytest.raises(PermissionDenied):
                asyncio.run(mutations_obj.unsuppress_email(_make_info(non_admin), email="bounced@acme.co"))

        # 2) Full GraphQL schema execution rejects non-admins via IsSparkAdminAccess.
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError

        client_req = HttpRequest()
        client_req.user = client_user
        setattr(client_req, USER_OR_ERROR_KEY, UserOrError(user=client_user, error=None))
        res_client_q = asyncio.run(
            schema_clients.execute(
                """
                query {
                  suppressedEmails(limit: 20) { email eventType reason bounceType suppressedAt svixId }
                  emailDeliveryConfigHealth {
                    resendApiConfigured
                    resendWebhookConfigured
                    posInboundSecretConfigured
                    suppressedCount
                  }
                }
                """,
                context_value=SimpleNamespace(request=client_req),
            )
        )
        assert res_client_q.errors is not None and len(res_client_q.errors) >= 1

        res_client_m = asyncio.run(
            schema_clients.execute(
                'mutation { unsuppressEmail(email: "bounced@acme.co") { success message email } }',
                context_value=SimpleNamespace(request=client_req),
            )
        )
        assert res_client_m.errors is not None
        assert is_email_suppressed("bounced@acme.co") is True

        # 3) Ignite admin succeeds on suppressedEmails & emailDeliveryConfigHealth (no secret leaks!).
        admin_req = HttpRequest()
        admin_req.user = admin_user
        setattr(admin_req, USER_OR_ERROR_KEY, UserOrError(user=admin_user, error=None))
        res_admin_q = asyncio.run(
            schema_clients.execute(
                """
                query {
                  suppressedEmails(limit: 20) { email eventType reason bounceType suppressedAt svixId }
                  emailDeliveryConfigHealth {
                    resendApiConfigured
                    resendWebhookConfigured
                    posInboundSecretConfigured
                    suppressedCount
                  }
                }
                """,
                context_value=SimpleNamespace(request=admin_req),
            )
        )
        assert res_admin_q.errors is None, res_admin_q.errors
        assert res_admin_q.data["suppressedEmails"] == [
            {
                "email": "bounced@acme.co",
                "eventType": EVENT_BOUNCED,
                "reason": "550 Invalid recipient",
                "bounceType": "Permanent",
                "suppressedAt": res_admin_q.data["suppressedEmails"][0]["suppressedAt"],
                "svixId": "msg_gql_1",
            }
        ]
        cfg = res_admin_q.data["emailDeliveryConfigHealth"]
        assert cfg == {
            "resendApiConfigured": True,
            "resendWebhookConfigured": True,
            "posInboundSecretConfigured": False,
            "suppressedCount": 1,
        }
        # Confirm no secret material ever appears anywhere in the serialized payload.
        assert "DO_NOT_EXPOSE" not in str(res_admin_q.data)

        # 4) Ignite admin unsuppressEmail clears suppression and records actor audit trail.
        res_admin_m = asyncio.run(
            schema_clients.execute(
                'mutation { unsuppressEmail(email: "BOUNCED@ACME.CO") { success message email } }',
                context_value=SimpleNamespace(request=admin_req),
            )
        )
        assert res_admin_m.errors is None, res_admin_m.errors
        assert res_admin_m.data["unsuppressEmail"]["success"] is True
        assert res_admin_m.data["unsuppressEmail"]["email"] == "bounced@acme.co"
        assert is_email_suppressed("bounced@acme.co") is False
        assert store.rows[-1].operation == EVENT_UNSUPPRESSED
        assert store.rows[-1].params["actor_email"] == "kyle@igniteproductions.co"
        assert list_suppressed_emails() == []

        # Invalid email fails cleanly without raising.
        res_bad = asyncio.run(
            schema_clients.execute(
                'mutation { unsuppressEmail(email: "not-an-email") { success message email } }',
                context_value=SimpleNamespace(request=admin_req),
            )
        )
        assert res_bad.errors is None, res_bad.errors
        assert res_bad.data["unsuppressEmail"]["success"] is False


# ---------------------------------------------------------------------------
# 5. Composite PostgreSQL index definitions & SQL compilation tests
# ---------------------------------------------------------------------------


def test_composite_indexes_declared_and_indexed_queries_compile_to_valid_sql():
    recap_idx_fields = {tuple(idx.fields) for idx in Recap._meta.indexes}
    assert ("approved", "archived_at", "-created_at") in recap_idx_fields
    assert ("submited_at",) in recap_idx_fields
    assert ("shared_at",) in recap_idx_fields

    custom_idx_fields = {tuple(idx.fields) for idx in CustomRecap._meta.indexes}
    assert ("tenant", "approved", "archived_at", "-created_at") in custom_idx_fields
    assert ("tenant", "submitted_at") in custom_idx_fields
    assert ("tenant", "shared_at") in custom_idx_fields

    ae_idx_fields = {tuple(idx.fields) for idx in AmbassadorEvent._meta.indexes}
    assert ("event", "is_approved") in ae_idx_fields
    assert ("ambassador", "is_approved") in ae_idx_fields

    now = timezone.now()
    horizon = now + datetime.timedelta(hours=72)

    queries = [
        # Indexed Recap queries
        Recap.objects.filter(approved=True, archived_at__isnull=True).order_by("-created_at"),
        Recap.objects.filter(submited_at__isnull=False, shared_at__isnull=True),
        # Indexed CustomRecap queries
        CustomRecap.objects.filter(
            tenant_id=1, approved=True, archived_at__isnull=True
        ).order_by("-created_at"),
        CustomRecap.objects.filter(tenant_id=1, submitted_at__isnull=False),
        CustomRecap.objects.filter(tenant_id=1, shared_at__isnull=False),
        # Indexed AmbassadorEvent queries + readiness nudge upcoming query
        AmbassadorEvent.objects.filter(event_id=1, is_approved=True),
        AmbassadorEvent.objects.filter(ambassador_id=1, is_approved=True),
        AmbassadorEvent.objects.select_related(
            "event",
            "event__tenant",
            "event__state",
            "event__request",
            "event__request__state",
            "ambassador",
            "ambassador__user",
        )
        .filter(
            active_event_q("event__"),
            is_approved=True,
            event__isnull=False,
            ambassador__isnull=False,
        )
        .filter(
            Q(event__start_time__gt=now, event__start_time__lte=horizon)
            | Q(
                event__start_time__isnull=True,
                event__date__gt=now,
                event__date__lte=horizon,
            )
        ),
        # Batched readiness & suppression queries
        LegalAcceptance.objects.filter(
            user_id__in=[1, 2],
            document__in=(LegalAcceptance.DOCUMENT_TERMS, "ica"),
        ).values_list("user_id", flat=True),
        NotifiedWingspanPayment.objects.filter(user_id__in=[1, 2]).values_list(
            "user_id", flat=True
        ),
        PayrollApproval.objects.filter(
            ambassador_id__in=[1, 2], paid_at__isnull=False
        ).values_list("ambassador_id", flat=True),
        AmbassadorDocument.objects.filter(
            ambassador_id__in=[1, 2], status=DocumentStatus.ACTIVE
        )
        .exclude(verification_status=VerificationStatus.REJECTED)
        .values_list("ambassador_id", "doc_type", "title", "original_filename", "expires_on"),
        AuditLogEntry.objects.filter(kind=SUPPRESSION_KIND)
        .order_by("-created_at", "-id")
        .only("id", "user_email", "operation", "params", "detail", "created_at"),
        AuditLogEntry.objects.filter(
            kind=READINESS_NUDGE_KIND, operation__in=["ba:1:ev:2"]
        ).values_list("operation", flat=True),
    ]

    for qs in queries:
        sql, params = qs.query.get_compiler("default").as_sql()
        assert sql.strip().upper().startswith("SELECT"), sql
        assert isinstance(params, (list, tuple))
