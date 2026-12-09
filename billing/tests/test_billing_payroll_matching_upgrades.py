"""Unit, SQL-compilation, and GraphQL-schema tests for Billing, Hours Check,
Web Check-in Referrals, Payroll Extras, and Smart BA Matching upgrades.

Runs locally in <2s with ``DATABASE_URL=sqlite:///:memory:`` (no Postgres
required), while also verifying SQL compilation of every new/updated Django ORM
query per AGENTS.md.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from graphql import GraphQLError

from ambassadors.models import AmbassadorRating, CheckinStoreChange
from billing.email_service import (
    InvoiceEmailMailer,
    build_public_invoice_url,
    send_invoice_email,
    send_overdue_invoice_reminders,
)
from billing.inputs import GenerateDraftInvoiceInput, SetInvoiceStatusInput
from billing.models import Invoice
from billing.mutations import (
    BillingMutations,
    _build_draft_invoice_from_events_sync,
    _match_provider_agreement,
    billable_events_queryset,
)
from billing.pdf import InvoicePdfError
from events.payroll import compute_payroll_extras
from hours_check import rules as hc_rules
from hours_check.facts import Punch, ShiftFacts
from hours_check.thresholds import DEFAULTS as HC_DEFAULTS
from photo_library.models import RecapPhotoTag
from pilot.models import BrandCostLine
from staffing.matching import (
    SmartBaSignalInput,
    compute_smart_ba_matches,
    score_smart_ba_candidate,
)
from tenants.models import ARCHIVED_NAME_PREFIX


# ===========================================================================
# 1. ORM SQL compilation & Strawberry schema parity
# ===========================================================================
def test_orm_queries_compile_cleanly():
    """Compile all new/modified ORM queries to catch FieldErrors locally."""
    qs_events = billable_events_queryset(1, date(2026, 12, 1), date(2026, 12, 31))
    sql_events, _params = qs_events.query.get_compiler("default").as_sql()
    assert "EXISTS" in sql_events.upper()

    qs_overdue = (
        Invoice.objects.filter(
            status=Invoice.STATUS_SENT,
            deleted_at__isnull=True,
            due_date__lt=date(2026, 12, 9),
        )
        .exclude(tenant__name__istartswith=ARCHIVED_NAME_PREFIX)
        .select_related("tenant")
        .order_by("due_date", "id")
    )
    sql_overdue, _ = qs_overdue.query.get_compiler("default").as_sql()
    assert "due_date" in sql_overdue

    qs_sc = CheckinStoreChange.objects.filter(
        event_id=1, ambassador_id=2
    ).order_by("-created_at", "-id")
    sql_sc, _ = qs_sc.query.get_compiler("default").as_sql()
    assert "far_override" in sql_sc and "created_retailer" in sql_sc

    from django.db.models import Avg, Count

    qs_ratings = (
        AmbassadorRating.objects.filter(ambassador_id__in=[1, 2])
        .values("ambassador_id")
        .annotate(avg_score=Avg("score"), c=Count("id"))
    )
    sql_ratings, _ = qs_ratings.query.get_compiler("default").as_sql()
    assert "AVG" in sql_ratings.upper()

    qs_photos = (
        RecapPhotoTag.objects.filter(
            status=RecapPhotoTag.STATUS_TAGGED,
            quality_score__isnull=False,
            custom_recap_file__custom_recap__ambassador_id__in=[1, 2],
            custom_recap_file__custom_recap__archived_at__isnull=True,
        )
        .values("custom_recap_file__custom_recap__ambassador_id")
        .annotate(avg_q=Avg("quality_score"), c=Count("id"))
    )
    sql_photos, _ = qs_photos.query.get_compiler("default").as_sql()
    assert "quality_score" in sql_photos


def test_clients_schema_exposes_billing_and_payroll_upgrades():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    assert "generateDraftInvoiceFromEvents(" in sdl
    assert "input GenerateDraftInvoiceInput" in sdl
    for field in (
        "mileageMiles",
        "mileageReimbursement",
        "extensionMinutes",
        "extensionPay",
        "expenseReimbursement",
        "qualifiedReferralsCount",
        "referralBonus",
        "highHoursCheckWarnings",
        "totalPayout",
        "totalMileageReimbursement",
        "totalExtensionPay",
        "totalExpenseReimbursement",
        "totalReferralBonus",
        "totalHighHoursCheckWarnings",
    ):
        assert field in sdl, f"Missing GraphQL field {field} in schema_clients"


# ===========================================================================
# 2. Billing: draft invoice generation, setInvoiceStatus email/webhook, AR
# ===========================================================================
def test_match_provider_agreement_prefers_event_type_and_ignite_managed():
    ignite_provider = SimpleNamespace(is_ignite_managed=True)
    external_provider = SimpleNamespace(is_ignite_managed=False)

    ag_default = SimpleNamespace(
        id=1,
        event_type_id=None,
        provider=ignite_provider,
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )
    ag_specific_ext = SimpleNamespace(
        id=2,
        event_type_id=7,
        provider=external_provider,
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )
    ag_specific_ignite = SimpleNamespace(
        id=3,
        event_type_id=7,
        provider=ignite_provider,
        effective_from=date(2026, 1, 1),
        effective_to=date(2026, 12, 31),
    )
    ag_expired = SimpleNamespace(
        id=4,
        event_type_id=7,
        provider=ignite_provider,
        effective_from=date(2025, 1, 1),
        effective_to=date(2025, 12, 31),
    )

    picked = _match_provider_agreement(
        [ag_default, ag_specific_ext, ag_specific_ignite, ag_expired],
        event_type_id=7,
        ev_date=date(2026, 6, 15),
    )
    assert picked is ag_specific_ignite

    picked_other = _match_provider_agreement(
        [ag_default, ag_specific_ext, ag_specific_ignite],
        event_type_id=99,
        ev_date=date(2026, 6, 15),
    )
    assert picked_other is ag_default


def _fake_qs(rows):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.select_related.return_value = qs
    qs.prefetch_related.return_value = qs
    qs.order_by.return_value = qs
    qs.distinct.return_value = qs
    qs.values.return_value = qs
    qs.annotate.return_value = qs
    qs.values_list.return_value = rows
    qs.__iter__.side_effect = lambda: iter(rows)
    qs.__getitem__.side_effect = lambda s: rows[s]
    return qs


def test_generate_draft_invoice_applies_provider_agreement_and_passthroughs():
    """Rate card: $350 demo fee (4h included) + 2 extra hrs @ $75 ($150) +
    $40 approved product spend + 20 mi @ $0.725/mi ($14.50) + 5% admin fee on
    product ($2.00) = $556.50 subtotal + 8.25% tax ($45.91) = $602.41 total."""
    ev_dt = datetime(2026, 12, 4, 17, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(id=10, name="Acme Bev", default_mileage_rate=None)
    booking = SimpleNamespace(is_approved=True, ambassador_id=5)
    ev = SimpleNamespace(
        id=101,
        name="Whole Foods #12",
        date=ev_dt,
        start_time=ev_dt,
        end_time=ev_dt + timedelta(hours=4),
        event_type_id=3,
        mileage_rate=None,
        tenant=tenant,
        ambassadors_events=SimpleNamespace(all=lambda: [booking]),
    )
    agreement = SimpleNamespace(
        id=20,
        name="Ignite Retail Demo SOW",
        currency="USD",
        event_type_id=3,
        provider=SimpleNamespace(is_ignite_managed=True),
        contracted_demo_fee=Decimal("350.00"),
        included_hours=Decimal("4.00"),
        extra_hour_rate=Decimal("75.00"),
        mileage_rate=Decimal("0.725"),
        admin_fee_percent=Decimal("5.00"),
        admin_fee_bases=[BrandCostLine.CAT_PRODUCT],
        tax_percent=Decimal("8.25"),
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )

    created_invoice = Invoice(
        id=501,
        tenant_id=10,
        number="INV-00501",
        status=Invoice.STATUS_DRAFT,
        tax_rate=Decimal("8.25"),
    )
    bulk_items: list = []

    def _capture_bulk(items):
        bulk_items.extend(items)

    def _fake_create(**kwargs):
        created_invoice.tax_rate = kwargs["tax_rate"]
        created_invoice.issue_date = kwargs["issue_date"]
        created_invoice.due_date = kwargs["due_date"]
        created_invoice.notes = kwargs["notes"]
        created_invoice.currency = kwargs["currency"]
        return created_invoice

    mock_atomic = MagicMock()
    mock_atomic.__enter__.return_value = None
    mock_atomic.__exit__.return_value = False

    with (
        patch("billing.mutations.billable_events_queryset", return_value=[ev]),
        patch("pilot.models.ProviderAgreement.objects", _fake_qs([agreement])),
        patch(
            "ambassadors.attendance_hours.clock_facts",
            return_value={
                (101, 5): {
                    "first_in": ev_dt,
                    "last_out": ev_dt + timedelta(hours=6),
                    "latest_kind": "clock_out",
                }
            },
        ),
        patch("ambassadors.attendance_hours.rate_map", return_value={(101, 5): 30.0}),
        patch("ambassadors.models.ShiftExtensionRequest.objects", _fake_qs([])),
        patch(
            "ambassadors.models.PayableMileageClaim.objects",
            _fake_qs([{"event_id": 101, "m": Decimal("20.00")}]),
        ),
        patch("ambassadors.models.MileageSession.objects", _fake_qs([])),
        patch("pilot.models.BrandCostLine.objects", _fake_qs([])),
        patch("recaps.models.CustomRecap.objects", _fake_qs([(900, 101)])),
        patch("recaps.models.CustomFieldValue.objects", _fake_qs([(900, "$40.00")])),
        patch("recaps.models.Recap.objects", _fake_qs([])),
        patch("billing.mutations.transaction.atomic", return_value=mock_atomic),
        patch("billing.mutations.models.Invoice.objects.create", side_effect=_fake_create),
        patch.object(Invoice, "save"),
        patch(
            "billing.mutations.models.InvoiceLineItem.objects.bulk_create",
            side_effect=_capture_bulk,
        ),
    ):
        inv, count = _build_draft_invoice_from_events_sync(
            tenant_id=10,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            due_in_days=30,
            notes="",
            user=None,
        )

    assert count == 1
    assert inv is created_invoice
    assert len(bulk_items) == 5
    assert [it.amount for it in bulk_items] == [
        Decimal("350.00"),  # demo fee
        Decimal("150.00"),  # 2 extra hours @ $75
        Decimal("40.00"),   # approved recap product spend pass-through
        Decimal("14.50"),   # 20 mi @ $0.725/mi
        Decimal("2.00"),    # 5% admin fee on $40 product spend
    ]
    assert inv.subtotal == Decimal("556.50")
    assert inv.tax_amount == Decimal("45.91")
    assert inv.total == Decimal("602.41")


def test_generate_draft_invoice_falls_back_to_event_rate_and_hours_without_agreement():
    ev_dt = datetime(2026, 12, 5, 17, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(id=11, name="No-SOW Brand", default_mileage_rate=None)
    booking = SimpleNamespace(is_approved=True, ambassador_id=8)
    ev = SimpleNamespace(
        id=202,
        name="Sprouts #4",
        date=ev_dt,
        start_time=ev_dt,
        end_time=ev_dt + timedelta(hours=4),
        event_type_id=None,
        mileage_rate=None,
        tenant=tenant,
        ambassadors_events=SimpleNamespace(all=lambda: [booking]),
    )
    created_invoice = Invoice(
        id=502,
        tenant_id=11,
        number="INV-00502",
        status=Invoice.STATUS_DRAFT,
        tax_rate=Decimal("0.00"),
    )
    bulk_items: list = []

    mock_atomic = MagicMock()
    mock_atomic.__enter__.return_value = None
    mock_atomic.__exit__.return_value = False

    with (
        patch("billing.mutations.billable_events_queryset", return_value=[ev]),
        patch("pilot.models.ProviderAgreement.objects", _fake_qs([])),
        patch("ambassadors.attendance_hours.clock_facts", return_value={}),
        patch("ambassadors.attendance_hours.rate_map", return_value={(202, 8): 32.5}),
        patch("ambassadors.models.ShiftExtensionRequest.objects", _fake_qs([])),
        patch("ambassadors.models.PayableMileageClaim.objects", _fake_qs([])),
        patch("ambassadors.models.MileageSession.objects", _fake_qs([])),
        patch("pilot.models.BrandCostLine.objects", _fake_qs([])),
        patch("recaps.models.CustomRecap.objects", _fake_qs([])),
        patch("recaps.models.Recap.objects", _fake_qs([])),
        patch("billing.mutations.transaction.atomic", return_value=mock_atomic),
        patch(
            "billing.mutations.models.Invoice.objects.create",
            return_value=created_invoice,
        ),
        patch.object(Invoice, "save"),
        patch(
            "billing.mutations.models.InvoiceLineItem.objects.bulk_create",
            side_effect=bulk_items.extend,
        ),
    ):
        inv, count = _build_draft_invoice_from_events_sync(
            tenant_id=11,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            due_in_days=15,
            notes="Net 15",
            user=None,
        )

    assert count == 1
    assert len(bulk_items) == 1
    assert bulk_items[0].quantity == Decimal("4.00")
    assert bulk_items[0].unit_price == Decimal("32.50")
    assert inv.total == Decimal("130.00")


def test_generate_draft_invoice_raises_when_no_eligible_events():
    with (
        patch("billing.mutations.billable_events_queryset", return_value=[]),
        pytest.raises(GraphQLError, match="No eligible unbilled"),
    ):
        _build_draft_invoice_from_events_sync(
            tenant_id=11,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            due_in_days=30,
            notes="",
            user=None,
        )


def test_generate_draft_invoice_mutation_enforces_spark_admin_and_date_validation():
    async def _deny_admin(_info):
        raise GraphQLError("Only Ignite admins can manage invoices.")

    async def _allow_admin(_info):
        return None

    async def _run():
        inp = GenerateDraftInvoiceInput(
            tenant_id="10",
            start_date="2026-12-01",
            end_date="2026-12-31",
            due_in_days=30,
        )
        with patch("billing.mutations._require_spark_admin", side_effect=_deny_admin):
            denied = await BillingMutations().generate_draft_invoice_from_events(
                MagicMock(), inp
            )

        bad_dates = GenerateDraftInvoiceInput(
            tenant_id="10",
            start_date="2026-12-31",
            end_date="2026-12-01",
        )
        service_mock = MagicMock()
        service_mock.get_user = MagicMock(
            side_effect=lambda _info: asyncio.sleep(0, result=SimpleNamespace(id=1))
        )
        with (
            patch("billing.mutations._require_spark_admin", side_effect=_allow_admin),
            patch("billing.mutations.InvoiceQueriesService", return_value=service_mock),
        ):
            invalid = await BillingMutations().generate_draft_invoice_from_events(
                MagicMock(), bad_dates
            )
        return denied, invalid

    denied, invalid = asyncio.run(_run())
    assert denied.success is False
    assert "Ignite admins" in denied.message
    assert invalid.success is False
    assert "startDate" in invalid.message


def test_set_invoice_status_sent_dispatches_full_webhook_and_fail_open_email():
    """set_invoice_status -> sent must send total, totalAmount, and actionUrl
    on the webhook AND call send_invoice_email fail-open (mail error never
    reverts the status change)."""
    inv = SimpleNamespace(
        id=42,
        uuid="00000000-0000-0000-0000-000000000042",
        tenant_id=7,
        tenant=SimpleNamespace(id=7, name="Liquid Death"),
        number="INV-00042",
        status=Invoice.STATUS_DRAFT,
        total=Decimal("1234.50"),
        due_date=date(2027, 1, 10),
        sent_at=None,
        paid_at=None,
        updated_by=None,
        save=MagicMock(),
    )
    webhook_calls: list[dict] = []

    def _capture_webhook(**kwargs):
        webhook_calls.append(kwargs)

    async def _noop_admin(_info):
        return None

    service_mock = MagicMock()
    service_mock.get_user = MagicMock(
        side_effect=lambda _info: asyncio.sleep(0, result=SimpleNamespace(id=1))
    )
    service_mock.get_role_slug.return_value = "spark-admin"
    service_mock.get_queryset.return_value.get.return_value = inv

    async def _run():
        with (
            patch("billing.mutations._require_spark_admin", side_effect=_noop_admin),
            patch("billing.mutations.InvoiceQueriesService", return_value=service_mock),
            patch(
                "billing.mutations.models.Invoice.objects.select_related"
            ) as mock_sr,
            patch("pilot.webhooks.dispatch_webhook_event", side_effect=_capture_webhook),
            patch(
                "billing.mutations.send_invoice_email",
                side_effect=RuntimeError("SMTP down"),
            ) as mock_email,
        ):
            mock_sr.return_value.get.return_value = inv
            return (
                await BillingMutations().set_invoice_status(
                    MagicMock(),
                    SetInvoiceStatusInput(id="42", status="sent"),
                ),
                mock_email,
            )

    resp, mock_email = asyncio.run(_run())
    assert resp.success is True
    assert inv.status == Invoice.STATUS_SENT
    assert inv.sent_at is not None
    assert mock_email.call_count == 1
    assert len(webhook_calls) == 1
    payload = webhook_calls[0]["data"]
    assert payload["total"] == 1234.5
    assert payload["totalAmount"] == "$1,234.50"
    assert payload["actionUrl"] == build_public_invoice_url(inv)
    assert "/invoice/" in payload["actionUrl"]


def test_send_invoice_email_attaches_pdf_and_degrades_gracefully():
    inv = SimpleNamespace(
        id=88,
        uuid="00000000-0000-0000-0000-000000000088",
        tenant_id=3,
        tenant=SimpleNamespace(
            id=3, name="Acme Brand", recap_recipient_emails="ap@acme.io"
        ),
        number="INV-00088",
        currency="USD",
        total=Decimal("500.00"),
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31),
        notes="Thank you for your business.",
    )
    sent_envelopes = []

    def _capture_send(self_mailer):
        sent_envelopes.append(self_mailer.envelope())
        return True

    with (
        patch("billing.email_service.generate_invoice_pdf", return_value=b"%PDF-1.7"),
        patch.object(InvoiceEmailMailer, "send", _capture_send),
    ):
        res = send_invoice_email(inv, recipients=["ap@acme.io"])

    assert res["sent"] is True
    assert res["pdf_attached"] is True
    assert len(sent_envelopes) == 1
    env = sent_envelopes[0]
    assert env.to_emails == ["ap@acme.io"]
    assert "INV-00088" in env.subject
    assert env.attachments[0]["filename"] == "INV-00088.pdf"
    assert env.attachments[0]["content_type"] == "application/pdf"
    assert "/invoice/" in env.html

    # Fail-open when PDF renderer fails -> still sends link-only email
    sent_envelopes.clear()
    with (
        patch(
            "billing.email_service.generate_invoice_pdf",
            side_effect=InvoicePdfError("no weasyprint"),
        ),
        patch.object(InvoiceEmailMailer, "send", _capture_send),
    ):
        res_no_pdf = send_invoice_email(inv, recipients=["ap@acme.io"])
    assert res_no_pdf["sent"] is True
    assert res_no_pdf["pdf_attached"] is False
    assert sent_envelopes[0].attachments == []


def test_send_overdue_invoice_reminders_dry_run_apply_and_throttling():
    cache.clear()
    inv_ok = SimpleNamespace(
        id=701,
        uuid="00000000-0000-0000-0000-000000000701",
        tenant_id=5,
        tenant=SimpleNamespace(id=5, name="Brand A", recap_recipient_emails="ar@branda.io"),
        number="INV-00701",
        currency="USD",
        total=Decimal("900.00"),
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 25),
        notes="",
    )
    inv_no_contact = SimpleNamespace(
        id=702,
        uuid="00000000-0000-0000-0000-000000000702",
        tenant_id=6,
        tenant=SimpleNamespace(id=6, name="Brand B", recap_recipient_emails=""),
        number="INV-00702",
        currency="USD",
        total=Decimal("450.00"),
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 20),
        notes="",
    )

    audit_log_mock = MagicMock()
    audit_log_mock.objects.filter.return_value.exists.return_value = False

    def _resolve_recip(tenant):
        return ["ar@branda.io"] if tenant.id == 5 else []

    ref_today = date(2026, 12, 9)

    with (
        patch("billing.email_service.models.Invoice.objects", _fake_qs([inv_ok, inv_no_contact])),
        patch("billing.email_service.resolve_invoice_recipient_emails", side_effect=_resolve_recip),
        patch("pilot.models.WorkspaceAuditLog", audit_log_mock),
        patch("billing.email_service.send_invoice_email") as mock_send,
    ):
        dry = send_overdue_invoice_reminders(dry_run=True, today=ref_today)
        assert dry["dry_run"] is True
        assert dry["checked"] == 2
        assert dry["eligible"] == 1
        assert dry["sent"] == 0
        assert dry["skipped_no_recipients"] == 1
        assert dry["invoices"][0]["status"] == "would_send"
        assert dry["invoices"][0]["days_overdue"] == 14
        assert dry["invoices"][1]["status"] == "no_recipients"
        mock_send.assert_not_called()

        # Apply mode sends once and throttles via cache + WorkspaceAuditLog
        mock_send.return_value = {"sent": True, "pdf_attached": True}
        applied = send_overdue_invoice_reminders(dry_run=False, today=ref_today)
        assert applied["dry_run"] is False
        assert applied["sent"] == 1
        assert applied["invoices"][0]["status"] == "sent"
        assert mock_send.call_count == 1
        assert audit_log_mock.objects.create.call_count == 1

        # Second immediate run skips invoice 701 as throttled
        second = send_overdue_invoice_reminders(dry_run=False, today=ref_today)
        assert second["sent"] == 0
        assert second["skipped_throttled"] == 1
        assert second["invoices"][0]["status"] == "throttled"
        assert mock_send.call_count == 1

    # Management command dry-run JSON smoke test
    buf = StringIO()
    with patch(
        "billing.management.commands.send_overdue_invoice_reminders.send_overdue_invoice_reminders",
        return_value={"dry_run": True, "as_of": "2026-12-09", "checked": 0, "eligible": 0, "sent": 0, "skipped_throttled": 0, "skipped_no_recipients": 0, "failed": 0, "invoices": []},
    ) as mock_cmd:
        call_command("send_overdue_invoice_reminders", "--json", stdout=buf)
    mock_cmd.assert_called_once_with(dry_run=True, tenant_id=None, throttle_days=7)
    parsed = json.loads(buf.getvalue())
    assert parsed["dry_run"] is True


# ===========================================================================
# 3. Hours Check: CheckinStoreChange far_override (HIGH) & created_retailer (MEDIUM)
# ===========================================================================
def _clean_shift(**overrides) -> ShiftFacts:
    t0 = datetime(2026, 12, 5, 17, 0, 7, tzinfo=dt_tz.utc)
    t1 = t0 + timedelta(hours=4)
    sf = ShiftFacts(
        event_id=10,
        event_uuid="ev-10",
        event_name="Total Wine #1",
        tenant_id=1,
        ambassador_id=20,
        ambassador_uuid="ba-20",
        ambassador_name="Jordan BA",
        ba_user_id=200,
        booked_start=t0,
        booked_end=t1,
        scheduled_hours=4.0,
        punches=[
            Punch("clock_in", t0, (30.2672, -97.7431), None, None, t0, t0),
            Punch("clock_out", t1, (30.2672, -97.7431), None, None, t1, t1),
        ],
        first_in=t0,
        last_out=t1,
        worked_hours=4.0,
        estimated=False,
        venue=(30.2672, -97.7431),
        venue_source="event",
        has_pings=True,
        has_recap=True,
        recap_submitted_at=t1 - timedelta(minutes=5),
    )
    for k, v in overrides.items():
        setattr(sf, k, v)
    return sf


def test_hours_check_store_change_far_override_and_created_retailer_rules():
    sf_normal = _clean_shift(
        store_changes=[
            SimpleNamespace(
                far_override=False,
                created_retailer=False,
                distance_km=0.2,
                to_store_name="Total Wine #1",
                to_address="100 Main St",
            )
        ]
    )
    assert hc_rules.check_shift(sf_normal, HC_DEFAULTS) == []

    sf_flagged = _clean_shift(
        store_changes=[
            SimpleNamespace(
                far_override=True,
                created_retailer=True,
                distance_km=18.4,
                from_store_name="HEB #10",
                from_address="10 First St",
                to_store_name="Corner Spirits",
                to_address="999 Far Rd",
                store_number="402",
                to_retailer_id=777,
            )
        ]
    )
    flags = hc_rules.check_shift(sf_flagged, HC_DEFAULTS)
    by_code = {f.code: f for f in flags}

    assert "store_change_far_override" in by_code
    far_flag = by_code["store_change_far_override"]
    assert far_flag.severity == hc_rules.HIGH
    assert far_flag.uses_location is True
    assert "18.4 km" in far_flag.summary
    assert "Corner Spirits #402" in far_flag.summary
    assert any("18.4 km" in val for _lbl, val in far_flag.facts)

    assert "store_change_created_retailer" in by_code
    ret_flag = by_code["store_change_created_retailer"]
    assert ret_flag.severity == hc_rules.MEDIUM
    assert "Corner Spirits #402" in ret_flag.summary
    assert any(lbl == "Created retailer" for lbl, _val in ret_flag.facts)

    # HIGH severity sorts before MEDIUM
    assert flags[0].code == "store_change_far_override"


# ===========================================================================
# 4. Web Check-in: referral conversion hook on clock-out
# ===========================================================================
def test_checkin_web_clock_out_triggers_referral_hook_fail_open():
    from ambassadors import checkin_web

    user = SimpleNamespace(id=55, first_name="Casey")
    amb = SimpleNamespace(id=550, user=user)
    amb_event = SimpleNamespace(ambassador=amb, event=SimpleNamespace(id=99))
    referral = SimpleNamespace(id=12, referrer_id=44)
    fake_att = SimpleNamespace(id=1)

    with (
        patch("ambassadors.models.Attendance.objects.create", return_value=fake_att),
        patch("ambassadors.checkin_web._ensure_source", return_value=SimpleNamespace(name="clock_out")),
        patch("ambassadors.referrals.complete_first_shift_if_referred", return_value=referral) as mock_ref,
        patch("ambassadors.push.enqueue_push") as mock_push,
    ):
        att = checkin_web.record_attendance(
            amb_event=amb_event,
            kind="clock_out",
            coordinates=[30.26, -97.74],
            actor=user,
        )
        assert att is fake_att
        mock_ref.assert_called_once_with(user)
        mock_push.assert_called_once()
        assert mock_push.call_args.args[0] == 44

        # clock_in must NOT trigger referral completion
        mock_ref.reset_mock()
        checkin_web.record_attendance(
            amb_event=amb_event,
            kind="clock_in",
            coordinates=[30.26, -97.74],
            actor=user,
        )
        mock_ref.assert_not_called()

        # abandon_open_clock passes complete_referral=False -> does NOT trigger
        checkin_web.record_attendance(
            amb_event=amb_event,
            kind="clock_out",
            coordinates=None,
            actor=user,
            complete_referral=False,
        )
        mock_ref.assert_not_called()

    # Fail-open when referral service raises
    with (
        patch("ambassadors.models.Attendance.objects.create", return_value=fake_att),
        patch("ambassadors.checkin_web._ensure_source", return_value=SimpleNamespace(name="clock_out")),
        patch(
            "ambassadors.referrals.complete_first_shift_if_referred",
            side_effect=RuntimeError("db hiccup"),
        ),
    ):
        att = checkin_web.record_attendance(
            amb_event=amb_event,
            kind="clock_out",
            coordinates=None,
            actor=user,
        )
        assert att is fake_att


# ===========================================================================
# 5. Payroll extras: mileage, extensions, OOP spend, referrals, HIGH warnings
# ===========================================================================
def test_payroll_extras_aggregates_mileage_extensions_oop_referrals_and_high_warnings():
    tenant = SimpleNamespace(id=1, default_mileage_rate=Decimal("0.70"))
    ev1 = SimpleNamespace(id=101, tenant_id=1, tenant=tenant, mileage_rate=None)
    ev2 = SimpleNamespace(id=102, tenant_id=1, tenant=tenant, mileage_rate=Decimal("0.65"))

    # BA 10: payable mileage claim (25 mi @ $0.70 = $17.50), 60 min approved
    # extension on estimated shift @ $28/hr ($28.00), OOP spend $42.50 + legacy
    # $15.00, 1 unpaid referral ($50) + 1 already-paid referral (ignored), 2
    # unreviewed HIGH hours_check warnings (1 reviewed HIGH + 1 MEDIUM ignored).
    # BA 20: GPS MileageSession ($12.40), 60 min extension ALREADY clocked
    # (5h clocked on 4h booking -> extension_pay=$30, incremental=$0).
    fake_report = SimpleNamespace(
        shifts=[
            SimpleNamespace(
                facts=SimpleNamespace(ambassador_id=10),
                flags=[
                    SimpleNamespace(
                        flag=SimpleNamespace(severity=hc_rules.HIGH),
                        reviewed=False,
                    ),
                    SimpleNamespace(
                        flag=SimpleNamespace(severity=hc_rules.HIGH),
                        reviewed=False,
                    ),
                    SimpleNamespace(
                        flag=SimpleNamespace(severity=hc_rules.HIGH),
                        reviewed=True,
                    ),
                    SimpleNamespace(
                        flag=SimpleNamespace(severity=hc_rules.MEDIUM),
                        reviewed=False,
                    ),
                ],
            )
        ]
    )

    ref_unpaid_at = datetime(2026, 12, 6, 18, 0, tzinfo=dt_tz.utc)
    ref_paid_at = datetime(2026, 11, 10, 18, 0, tzinfo=dt_tz.utc)
    prior_paid_at = datetime(2026, 11, 16, 12, 0, tzinfo=dt_tz.utc)

    with (
        patch(
            "ambassadors.models.PayableMileageClaim.objects",
            _fake_qs([{"event_id": 101, "ambassador_id": 10, "m": Decimal("25.00")}]),
        ),
        patch(
            "ambassadors.models.MileageSession.objects",
            _fake_qs(
                [
                    {
                        "event_id": 102,
                        "ambassador_id": 20,
                        "m": Decimal("18.00"),
                        "r": Decimal("12.40"),
                    }
                ]
            ),
        ),
        patch(
            "ambassadors.models.ShiftExtensionRequest.objects",
            _fake_qs(
                [
                    {"event_id": 101, "ambassador_id": 10, "mins": 60},
                    {"event_id": 102, "ambassador_id": 20, "mins": 60},
                ]
            ),
        ),
        patch("recaps.models.CustomRecap.objects", _fake_qs([(500, 10)])) as mock_cr_mgr,
        patch("recaps.models.CustomFieldValue.objects", _fake_qs([(500, "$42.50")])),
        patch("recaps.models.Recap.objects", _fake_qs([(10, Decimal("15.00"))])),
        patch(
            "events.models.PayrollApproval.objects",
            _fake_qs([(10, date(2026, 11, 15), prior_paid_at)]),
        ),
        patch(
            "ambassadors.models.AmbassadorReferral.objects",
            _fake_qs([(100, ref_unpaid_at), (100, ref_paid_at)]),
        ),
        patch("hours_check.service.run_check", return_value=fake_report),
    ):
        extras = compute_payroll_extras(
            events=[ev1, ev2],
            amb_ids={10, 20},
            user_to_amb={100: 10, 200: 20},
            rates={(101, 10): 28.0, (102, 20): 30.0},
            shift_hours_meta={
                (101, 10): (4.0, 4.0, True),   # estimated -> full ext incremental
                (102, 20): (5.0, 4.0, False),  # already clocked 1h over -> 0 incremental
            },
            start=date(2026, 12, 1),
            end=date(2026, 12, 15),
            tenant_ids={1},
        )
        # Ensure corporate-card recaps are excluded from BA OOP reimbursement
        assert mock_cr_mgr.filter.call_args.kwargs.get("used_corpo_card") is False

    ba10 = extras[10]
    assert ba10["mileage_miles"] == pytest.approx(25.0)
    assert ba10["mileage_reimbursement"] == pytest.approx(17.50)
    assert ba10["extension_minutes"] == 60
    assert ba10["extension_pay"] == pytest.approx(28.0)
    assert ba10["incremental_extension_pay"] == pytest.approx(28.0)
    assert ba10["expense_reimbursement"] == pytest.approx(57.50)
    assert ba10["qualified_referrals_count"] == 1
    assert ba10["referral_bonus"] == pytest.approx(50.0)
    assert ba10["high_hours_check_warnings"] == 2

    ba20 = extras[20]
    assert ba20["mileage_miles"] == pytest.approx(18.0)
    assert ba20["mileage_reimbursement"] == pytest.approx(12.40)
    assert ba20["extension_minutes"] == 60
    assert ba20["extension_pay"] == pytest.approx(30.0)
    assert ba20["incremental_extension_pay"] == pytest.approx(0.0)
    assert ba20["qualified_referrals_count"] == 0
    assert ba20["high_hours_check_warnings"] == 0


# ===========================================================================
# 6. Smart BA Matching: AmbassadorRating + RecapPhotoTag.quality_score lift
# ===========================================================================
def _ba_sig(**overrides) -> SmartBaSignalInput:
    base = dict(
        ba_id=1,
        ba_uuid="00000000-0000-0000-0000-000000000001",
        name="Alex",
        email="alex@brand.io",
        phone="+15555550101",
        units_per_hour=10.0,
        reliability_rate=90.0,
        on_time_checkins=9,
        total_tracked_shifts=10,
        brand_gigs=2,
        brand_certified=False,
        has_active_cert_doc=False,
        is_favorited=False,
        distance_miles=10.0,
        same_state=True,
        is_available=True,
    )
    base.update(overrides)
    return SmartBaSignalInput(**base)


def test_smart_ba_matching_rating_and_photo_quality_scoring_lift():
    baseline = score_smart_ba_candidate(_ba_sig())
    assert baseline["avg_rating"] is None
    assert baseline["avg_photo_quality"] is None
    assert not any("★ rating" in r for r in baseline["reasons"])
    assert not any("photo quality" in r for r in baseline["reasons"])

    high_rated = score_smart_ba_candidate(
        _ba_sig(avg_rating=4.9, rating_count=6)
    )
    assert high_rated["score"] > baseline["score"]
    assert "4.9★ rating" in high_rated["reasons"]
    assert high_rated["rating_count"] == 6

    great_photos = score_smart_ba_candidate(
        _ba_sig(avg_photo_quality=92.0, photo_tag_count=8)
    )
    assert great_photos["score"] > baseline["score"]
    assert "92% photo quality" in great_photos["reasons"]
    assert great_photos["photo_tag_count"] == 8

    both_high = score_smart_ba_candidate(
        _ba_sig(
            avg_rating=4.9,
            rating_count=6,
            avg_photo_quality=92.0,
            photo_tag_count=8,
        )
    )
    assert both_high["score"] > high_rated["score"]
    assert both_high["score"] > great_photos["score"]
    assert "4.9★ rating" in both_high["summary_reason"]
    assert "92% photo quality" in both_high["summary_reason"]

    low_quality = score_smart_ba_candidate(
        _ba_sig(
            avg_rating=1.5,
            rating_count=3,
            avg_photo_quality=20.0,
            photo_tag_count=4,
        )
    )
    assert low_quality["score"] < baseline["score"]


def test_compute_smart_ba_matches_ranks_rated_high_photo_ba_above_unrated_peer():
    ba_star = SimpleNamespace(
        id=1,
        uuid="00000000-0000-0000-0000-000000000001",
        user=SimpleNamespace(first_name="Star", last_name="BA", email="star@ba.io"),
        user_id=101,
        phone="5551112222",
        coordinates=[30.2672, -97.7431],
        location=None,
        address="Austin, TX",
        _recurring_availability=[],
    )
    ba_plain = SimpleNamespace(
        id=2,
        uuid="00000000-0000-0000-0000-000000000002",
        user=SimpleNamespace(first_name="Plain", last_name="BA", email="plain@ba.io"),
        user_id=102,
        phone="5553334444",
        coordinates=[30.2672, -97.7431],
        location=None,
        address="Austin, TX",
        _recurring_availability=[],
    )

    tenant_qs = MagicMock()
    tenant_qs.filter.return_value.values_list.return_value.first.return_value = "Acme"

    with (
        patch("staffing.matching.Tenant.objects", tenant_qs),
        patch("staffing.matching.Ambassador.objects", _fake_qs([ba_plain, ba_star])),
        patch("staffing.matching.AmbassadorEvent.objects", _fake_qs([])),
        patch("staffing.matching.TenantFavoriteAmbassador.objects", _fake_qs([])),
        patch("staffing.matching.AmbassadorDocument.objects", _fake_qs([])),
        patch(
            "academy.readiness.certified_ambassador_ids_for_tenant",
            return_value=(set(), set(), False),
        ),
        patch("inventory.service.active_kit_holders_for_tenant", return_value={}),
        patch("staffing.matching._units_per_hour_by_ambassador", return_value={}),
        patch(
            "staffing.matching._checkin_reliability_by_ambassador",
            return_value={1: (90.0, 9, 10), 2: (90.0, 9, 10)},
        ),
        patch(
            "staffing.matching._ratings_by_ambassador",
            return_value={1: (4.9, 5)},
        ),
        patch(
            "staffing.matching._photo_quality_by_ambassador",
            return_value={1: (94.0, 10)},
        ),
        patch("documents.readiness.compute_ba_shift_readiness", return_value={}),
    ):
        matches = compute_smart_ba_matches(
            tenant_id=1,
            lat=30.2672,
            lng=-97.7431,
            limit=10,
        )

    assert len(matches) == 2
    assert matches[0]["ba_numeric_id"] == 1
    assert matches[1]["ba_numeric_id"] == 2
    assert matches[0]["score"] > matches[1]["score"]
    assert "4.9★ rating" in matches[0]["reasons"]
    assert "94% photo quality" in matches[0]["reasons"]
    assert matches[1]["avg_rating"] is None
    assert matches[1]["avg_photo_quality"] is None
