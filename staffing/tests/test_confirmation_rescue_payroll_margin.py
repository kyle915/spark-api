"""Tests for:
1. 24h shift confirmation multi-channel delivery (push/SMS/email + 1-tap confirm URL),
   no-show cascade `confirmation_requested_at` false-alarm guard, rescue claim
   side effects (AmbassadorJob rate + EventConfirmation + replaced no-show unapprove),
   and Smart BA Matching 18-month lookback + field projection.
2. Batched `hours_check.service.run_check_many` + `events/payroll.py` upgrades
   (batch call, exception logging, deterministic `.order_by("id")`, atomic approve,
   exact unapprove deleted count, Wingspan payout auto-reconciliation).
3. Live agency gross margin on `eventPnl` & `campaignCost` + `unbilledRevenueRollup`.

Fast unit & ORM SQL-compilation tests run locally in <2s with
``DATABASE_URL=sqlite:///:memory:``; PostgreSQL-backed ``@pytest.mark.django_db``
tests run automatically in the PostgreSQL CI suite.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.conf import settings
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse

from ambassadors.models import AmbassadorEvent, Attendance, OpenShift
from billing.models import Invoice, InvoiceLineItem
from billing.schema import (
    BillingQueryClient,
    compute_unbilled_revenue_rollup,
    unbilled_events_queryset,
)
from events.campaign_pnl import CampaignPnlQueries
from events.models import PayrollApproval
from events.payroll import (
    ApprovePayrollInput,
    PayrollMutations,
    _payroll_action,
    compute_payroll_extras,
    reconcile_wingspan_payroll_approvals,
)
from events.pnl import estimate_event_billable_revenue, event_pnl_rows
from hours_check import rules as hc_rules
from hours_check.facts import ShiftFacts
from hours_check.models import HoursFlagReview
from hours_check.service import CheckReport, run_check_many
from pilot.models import BrandCostLine, ProviderAgreement
from recaps.models import CustomFieldValue, CustomRecap, Recap
from staffing.cascade import evaluate_noshow_cascades
from staffing.matching import (
    MATCHING_HISTORY_LOOKBACK_DAYS,
    _checkin_reliability_by_ambassador,
    _units_per_hour_by_ambassador,
)
from staffing.models import NoShowCascadeAlert
from staffing.rescue import (
    PublicConfirmShiftView,
    PublicRescueClaimView,
    mint_rescue_token,
    mint_shift_confirm_token,
    shift_confirm_url,
    verify_shift_confirm_token,
)
from wingspan.client import Payment

_IS_SQLITE = "sqlite" in (
    settings.DATABASES.get("default", {}).get("ENGINE") or ""
).lower()


def _fake_qs(rows, *, first_val=None, exists_val=None, delete_count=None, update_count=None):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.select_related.return_value = qs
    qs.prefetch_related.return_value = qs
    qs.select_for_update.return_value = qs
    qs.only.return_value = qs
    qs.order_by.return_value = qs
    qs.distinct.return_value = qs
    qs.values.return_value = qs
    qs.annotate.return_value = qs
    qs.values_list.return_value = qs
    qs.__iter__.side_effect = lambda: iter(rows)
    qs.__getitem__.side_effect = lambda s: rows[s]
    qs.first.return_value = first_val if first_val is not None else (rows[0] if rows else None)
    qs.exists.return_value = bool(rows) if exists_val is None else bool(exists_val)
    qs.delete.return_value = (
        len(rows) if delete_count is None else delete_count,
        {},
    )
    qs.update.return_value = len(rows) if update_count is None else update_count
    return qs


def _mock_atomic():
    cm = MagicMock()
    cm.__enter__.return_value = None
    cm.__exit__.return_value = False
    return cm


# ===========================================================================
# 1. ORM SQL Compilation & GraphQL Schema / URL Parity
# ===========================================================================


def test_all_new_and_edited_orm_queries_compile_cleanly():
    """Compile every new/edited ORM query locally to catch FieldErrors fast."""
    from ambassadors.models import CheckinStoreChange
    from events.cancelled import active_event_q
    from django.db.models import Q, Sum

    now = datetime(2026, 12, 9, 15, 0, tzinfo=dt_tz.utc)
    cutoff = now - timedelta(days=MATCHING_HISTORY_LOOKBACK_DAYS)

    # 1a. send_shift_confirmations Phase A queryset
    qs_phase_a = (
        AmbassadorEvent.objects.select_related(
            "event",
            "event__tenant",
            "event__timezone",
            "event__retailer",
            "ambassador",
            "ambassador__user",
        ).filter(
            active_event_q(),
            is_approved=True,
            event__isnull=False,
            confirmation_requested_at__isnull=True,
            confirmed_at__isnull=True,
            event__start_time__gt=now,
            event__start_time__lte=now + timedelta(hours=26),
        )
    )
    sql_a, _ = qs_phase_a.query.get_compiler("default").as_sql()
    assert "confirmation_requested_at" in sql_a

    # 1b. evaluate_noshow_cascades unconfirmed_rows guard
    qs_cascade = AmbassadorEvent.objects.filter(
        active_event_q(),
        is_approved=True,
        confirmation_requested_at__isnull=False,
        confirmed_at__isnull=True,
        event__start_time__gt=now,
        event__start_time__lte=now + timedelta(minutes=120),
    )
    sql_cascade, _ = qs_cascade.query.get_compiler("default").as_sql()
    assert "confirmation_requested_at" in sql_cascade
    assert "IS NOT NULL" in sql_cascade.upper()

    # 1c. Smart BA matching 18-month lookback + .only() projections
    recap_window_q = Q(event__start_time__gte=cutoff) | Q(
        event__start_time__isnull=True, event__date__gte=cutoff
    )
    qs_recap = (
        Recap.objects.filter(
            recap_window_q,
            event__tenant_id=1,
            ambassador_id__in=[10, 20],
            archived_at__isnull=True,
        )
        .select_related("event")
        .only(
            "id",
            "ambassador_id",
            "event_id",
            "products_sold",
            "total_cans_sold",
            "total_packs_sold",
            "event__id",
            "event__start_time",
            "event__end_time",
            "event__new_end_time",
        )
    )
    sql_recap, _ = qs_recap.query.get_compiler("default").as_sql()
    assert "products_sold" in sql_recap

    qs_custom = (
        CustomRecap.objects.filter(
            recap_window_q,
            tenant_id=1,
            ambassador_id__in=[10, 20],
            archived_at__isnull=True,
        )
        .select_related("event")
        .only(
            "id",
            "ambassador_id",
            "event_id",
            "event__id",
            "event__start_time",
            "event__end_time",
            "event__new_end_time",
        )
    )
    sql_custom, _ = qs_custom.query.get_compiler("default").as_sql()
    assert "start_time" in sql_custom

    qs_past_ae = (
        AmbassadorEvent.objects.filter(
            ambassador_id__in=[10, 20],
            is_approved=True,
            event__start_time__lt=now,
            event__start_time__gte=cutoff,
        )
        .select_related("event")
        .only(
            "id",
            "ambassador_id",
            "event_id",
            "no_show_alerted_at",
            "event__id",
            "event__start_time",
        )
    )
    sql_past_ae, _ = qs_past_ae.query.get_compiler("default").as_sql()
    assert "no_show_alerted_at" in sql_past_ae

    qs_att = Attendance.objects.filter(
        ambassador_id__in=[10, 20],
        event_id__in=[1, 2],
        clock_time__gte=cutoff - timedelta(days=1),
    ).values_list("ambassador_id", "event_id", "source__name", "clock_time")
    sql_att, _ = qs_att.query.get_compiler("default").as_sql()
    assert "clock_time" in sql_att

    qs_os = OpenShift.objects.filter(released_by_id__in=[1, 2], created_at__gte=cutoff)
    sql_os, _ = qs_os.query.get_compiler("default").as_sql()
    assert "created_at" in sql_os

    # 2. Batched hours_check & deterministic payroll queries
    qs_hc_bookings = AmbassadorEvent.objects.filter(
        event__tenant_id__in=[1, 2],
        event__date__date__gte=date(2026, 12, 1),
        event__date__date__lte=date(2026, 12, 15),
        is_approved=True,
    ).select_related("event", "event__timezone", "ambassador", "ambassador__user")
    sql_hc_b, _ = qs_hc_bookings.query.get_compiler("default").as_sql()
    assert "tenant_id" in sql_hc_b

    qs_hc_rev = HoursFlagReview.objects.filter(
        tenant_id__in=[1, 2], event_id__in=[10, 20]
    ).select_related("reviewed_by")
    sql_hc_rev, _ = qs_hc_rev.query.get_compiler("default").as_sql()
    assert "fingerprint" in sql_hc_rev

    qs_hc_sc = CheckinStoreChange.objects.filter(
        event_id__in=[10, 20], ambassador_id__in=[1, 2]
    ).order_by("-created_at", "-id")
    sql_hc_sc, _ = qs_hc_sc.query.get_compiler("default").as_sql()
    assert "far_override" in sql_hc_sc

    qs_cfv = (
        CustomFieldValue.objects.filter(custom_recap_id__in=[1, 2])
        .order_by("id")
        .values_list("custom_recap_id", "value")
    )
    sql_cfv, _ = qs_cfv.query.get_compiler("default").as_sql()
    assert "ORDER BY" in sql_cfv.upper()

    qs_appr = PayrollApproval.objects.select_related(
        "ambassador", "ambassador__user", "tenant"
    ).filter(
        paid_at__isnull=True,
        period_start__lte=date(2026, 12, 15),
        period_end__gte=date(2026, 12, 1),
    )
    sql_appr, _ = qs_appr.query.get_compiler("default").as_sql()
    assert "paid_at" in sql_appr

    # 3. PnL InvoiceLineItem + ProviderAgreement + Unbilled Revenue Rollup
    qs_ili = (
        InvoiceLineItem.objects.filter(
            event_id__in=[1, 2],
            invoice__deleted_at__isnull=True,
        )
        .exclude(invoice__status=Invoice.STATUS_VOID)
        .values("event_id")
        .annotate(total_amt=Sum("amount"))
    )
    sql_ili, _ = qs_ili.query.get_compiler("default").as_sql()
    assert "SUM" in sql_ili.upper()

    qs_pa = ProviderAgreement.objects.filter(
        tenant_id__in=[1, 2], is_active=True
    ).select_related("provider")
    sql_pa, _ = qs_pa.query.get_compiler("default").as_sql()
    assert "contracted_demo_fee" in sql_pa

    qs_unbilled = unbilled_events_queryset(
        date(2026, 12, 1), date(2026, 12, 31), now=now
    )
    sql_unbilled, _ = qs_unbilled.query.get_compiler("default").as_sql()
    assert "EXISTS" in sql_unbilled.upper()
    assert "SELECT DISTINCT" not in sql_unbilled.upper()


def test_clients_schema_and_public_urls_expose_new_surfaces():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    assert "reconcileWingspanPayrollApprovals(" in sdl
    assert "type WingspanReconcileResult" in sdl
    assert "unbilledRevenueRollup(" in sdl
    assert "type UnbilledRevenueRollup" in sdl
    assert "type UnbilledRevenueTenantRow" in sdl
    for field in (
        "billableRevenue",
        "invoicedRevenue",
        "grossMargin",
        "grossMarginPct",
        "unbilledEventsCount",
        "unbilledEstimatedRevenue",
        "totalUnbilledEvents",
        "totalEstimatedRevenue",
    ):
        assert field in sdl, f"Missing GraphQL field {field} in schema_clients"

    url = reverse("public-confirm-shift", kwargs={"token": "sample-tok"})
    assert url == "/api/public/confirm-shift/sample-tok"


# ===========================================================================
# 2. Task 1 — 24h Confirmations, Confirm Endpoint, Cascade Guard, Rescue Claim
# ===========================================================================


def test_confirm_shift_token_and_public_view_get_post_idempotent_and_release():
    tok = mint_shift_confirm_token(77, 19)
    assert verify_shift_confirm_token(tok) == (77, 19)
    assert verify_shift_confirm_token("bad-token") is None
    # The same time gives the same link; it runs out seven days later.
    dated = [
        mint_shift_confirm_token(77, 19, at=datetime.now(dt_tz.utc) - timedelta(days=days))
        for days in (6, 8, -2)
    ]
    assert [verify_shift_confirm_token(t) for t in dated] == [(77, 19), None, (77, 19)]
    noon = datetime(2026, 12, 10, 12, 0, tzinfo=dt_tz.utc)
    assert mint_shift_confirm_token(77, 19, at=noon) == mint_shift_confirm_token(
        77, 19, at=noon
    )
    url = shift_confirm_url(tok)
    # The client site would answer with its sign-in page.
    assert url == f"https://api.igniteproductions.co/api/public/confirm-shift/{tok}"

    ev = SimpleNamespace(
        id=5,
        uuid="00000000-0000-0000-0000-000000000005",
        name="Whole Foods Austin",
        address="525 N Lamar Blvd",
        tenant=SimpleNamespace(id=1, name="Liquid Death"),
        start_time=datetime(2026, 12, 10, 18, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 10, 22, 0, tzinfo=dt_tz.utc),
        timezone=None,
    )
    user = SimpleNamespace(first_name="Maya", last_name="Lin", email="maya@ba.io")
    ae = SimpleNamespace(
        id=77,
        uuid="00000000-0000-0000-0000-000000000077",
        ambassador_id=19,
        ambassador=SimpleNamespace(id=19, user=user),
        event=ev,
        tenant=ev.tenant,
        is_approved=True,
        confirmed_at=None,
        save=MagicMock(),
    )

    rf = RequestFactory()
    view = PublicConfirmShiftView.as_view()

    # GET renders 1-tap page WITHOUT prematurely stamping confirmed_at
    with (
        patch("ambassadors.models.AmbassadorEvent.objects", _fake_qs([ae])),
        patch("staffing.rescue._resolve_release_url_for_ae", return_value="https://client.igniteproductions.co/jobs/release/abc"),
        patch("ambassadors.draft_reminders.standing_checkin_url", return_value="https://client.igniteproductions.co/checkin/LD"),
    ):
        get_resp = view(rf.get(f"/api/public/confirm-shift/{tok}"), token=tok)
    assert get_resp.status_code == 200
    html = get_resp.content.decode()
    assert "Confirm Shift" in html
    assert "Need to Release" in html
    assert ae.confirmed_at is None

    # POST action=confirm stamps confirmed_at atomically & returns JSON when requested
    with (
        patch("ambassadors.models.AmbassadorEvent.objects", _fake_qs([ae])),
        patch("staffing.rescue.transaction.atomic", return_value=_mock_atomic()),
        patch("staffing.rescue._resolve_release_url_for_ae", return_value=""),
        patch("ambassadors.draft_reminders.standing_checkin_url", return_value="https://client.igniteproductions.co/checkin/LD"),
    ):
        post_resp = view(
            rf.post(
                f"/api/public/confirm-shift/{tok}",
                data=json.dumps({"action": "confirm"}),
                content_type="application/json",
            ),
            token=tok,
        )
    assert post_resp.status_code == 200
    body = json.loads(post_resp.content.decode())
    assert body["ok"] is True
    assert body["confirmed"] is True
    assert ae.confirmed_at is not None
    first_stamp = ae.confirmed_at
    assert ae.save.call_count == 1

    # Second POST is idempotent (keeps original confirmed_at)
    with (
        patch("ambassadors.models.AmbassadorEvent.objects", _fake_qs([ae])),
        patch("staffing.rescue.transaction.atomic", return_value=_mock_atomic()),
        patch("staffing.rescue._resolve_release_url_for_ae", return_value=""),
        patch("ambassadors.draft_reminders.standing_checkin_url", return_value=""),
    ):
        post_resp2 = view(
            rf.post(
                f"/api/public/confirm-shift/{tok}",
                data=json.dumps({"action": "confirm"}),
                content_type="application/json",
            ),
            token=tok,
        )
    assert post_resp2.status_code == 200
    assert ae.confirmed_at == first_stamp
    assert ae.save.call_count == 1

    # POST action=release alerts ops fail-open without unapproving shift
    with (
        patch("ambassadors.models.AmbassadorEvent.objects", _fake_qs([ae])),
        patch("staffing.rescue.transaction.atomic", return_value=_mock_atomic()),
        patch("staffing.rescue._resolve_release_url_for_ae", return_value=""),
        patch("ambassadors.draft_reminders.standing_checkin_url", return_value=""),
        patch("staffing.cascade._ops_alert_emails", return_value=["ops@igniteproductions.co"]),
        patch("staffing.cascade._send_email_fail_open") as mock_ops_mail,
    ):
        rel_resp = view(
            rf.post(
                f"/api/public/confirm-shift/{tok}",
                data=json.dumps({"action": "release"}),
                content_type="application/json",
            ),
            token=tok,
        )
    assert rel_resp.status_code == 200
    rel_body = json.loads(rel_resp.content.decode())
    assert rel_body["status"] == "release_escalated"
    assert mock_ops_mail.call_count == 1
    assert ae.is_approved is True


@pytest.mark.django_db
def test_send_shift_confirmations_reaches_web_sms_and_email_bas_without_push_device():
    """Web/SMS BAs with NO PushDevice get SMS + email with 1-tap confirm link
    and have confirmation_requested_at stamped."""
    now = datetime(2026, 12, 9, 15, 0, tzinfo=dt_tz.utc)
    ev = SimpleNamespace(
        id=101,
        uuid="00000000-0000-0000-0000-000000000101",
        name="HEB Mueller",
        address="1801 E 51st St",
        tenant=SimpleNamespace(id=1, name="Torch"),
        start_time=now + timedelta(hours=20),
        end_time=now + timedelta(hours=24),
        timezone=None,
    )
    # Row 1: Web/SMS BA (no PushDevice, valid phone + real email)
    ae_web = SimpleNamespace(
        id=1001,
        uuid="00000000-0000-0000-0000-000000001001",
        event_id=101,
        ambassador_id=501,
        event=ev,
        ambassador=SimpleNamespace(
            id=501,
            user_id=901,
            phone="5125550199",
            sms_opt_out=False,
            user=SimpleNamespace(
                id=901,
                first_name="Jordan",
                email="jordan@realdomain.io",
                get_full_name=lambda: "Jordan Reed",
            ),
        ),
        confirmation_requested_at=None,
        confirmed_at=None,
    )
    # Row 2: Truly unreachable BA (no PushDevice, no phone, placeholder email)
    ae_unreach = SimpleNamespace(
        id=1002,
        uuid="00000000-0000-0000-0000-000000001002",
        event_id=101,
        ambassador_id=502,
        event=ev,
        ambassador=SimpleNamespace(
            id=502,
            user_id=902,
            phone="",
            sms_opt_out=False,
            user=SimpleNamespace(
                id=902,
                first_name="Ghost",
                email="ghost@walkup.spark",
                get_full_name=lambda: "Ghost BA",
            ),
        ),
        confirmation_requested_at=None,
        confirmed_at=None,
    )

    stamped_filter_calls: list[dict] = []
    ae_mgr = MagicMock()
    phase_a_qs = _fake_qs([ae_web, ae_unreach])
    phase_b_qs = _fake_qs([])
    ae_mgr.select_related.side_effect = [phase_a_qs, phase_b_qs]

    def _capture_filter(**kwargs):
        stamped_filter_calls.append(kwargs)
        upd = MagicMock()
        upd.update.return_value = 1
        return upd

    ae_mgr.filter.side_effect = _capture_filter

    sent_sms: list[dict] = []
    sent_emails: list[dict] = []

    def _capture_email(self_cmd, row, *, to_email, confirm_url, release_url):
        sent_emails.append(
            {
                "to": to_email,
                "confirm_url": confirm_url,
                "release_url": release_url,
            }
        )
        return True

    buf = StringIO()
    with (
        patch("ambassadors.models.AmbassadorEvent.objects", ae_mgr),
        patch("ambassadors.models.PushDevice.objects", _fake_qs([])),
        patch("ambassadors.models.Attendance.objects", _fake_qs([])),
        patch("jobboard.models.JobBoardBooking.objects", _fake_qs([])),
        patch("events.models.EventConfirmation.objects", _fake_qs([])),
        patch("ambassadors.shift_sms.sms_configured", return_value=True),
        patch("ambassadors.shift_sms.quo_says_opted_out", return_value=False),
        patch("ambassadors.shift_sms.quo_has_text", return_value=False),
        patch(
            "ambassadors.shift_sms.send_quo_sms",
            side_effect=lambda **kw: sent_sms.append(kw) or "msg_123",
        ),
        patch("staffing.cascade._email_configured", return_value=True),
        patch(
            "events.management.commands.send_shift_confirmations.Command._send_confirmation_email",
            _capture_email,
        ),
        patch("django.utils.timezone.now", return_value=now),
    ):
        call_command("send_shift_confirmations", stdout=buf)

    out_text = buf.getvalue()
    assert "asked 1" in out_text
    assert "1 unreachable" in out_text
    assert len(sent_sms) == 1
    assert sent_sms[0]["to"] == "+15125550199"
    assert "/api/public/confirm-shift/" in sent_sms[0]["body"]
    assert len(sent_emails) == 1
    assert sent_emails[0]["to"] == "jordan@realdomain.io"
    assert "/api/public/confirm-shift/" in sent_emails[0]["confirm_url"]
    assert "action=release" in sent_emails[0]["release_url"]
    # Stamped before the text and the email, and left stamped.
    assert [call["pk"] for call in stamped_filter_calls] == [1001]


def test_evaluate_noshow_cascades_requires_confirmation_requested_at_guard():
    """Shifts where the BA was never asked to confirm must NOT trigger an
    unconfirmed_near_start emergency cascade."""
    now = datetime(2026, 12, 9, 15, 0, tzinfo=dt_tz.utc)
    captured_filters: list[dict] = []

    base_qs = MagicMock()
    base_qs.select_related.return_value = base_qs
    base_qs.order_by.return_value = base_qs

    def _filter(*args, **kwargs):
        captured_filters.append(kwargs)
        if "confirmed_at__isnull" in kwargs:
            return _fake_qs([])
        if "event__start_time__lte" in kwargs and "event__start_time__gte" in kwargs:
            return _fake_qs([])
        return base_qs

    base_qs.filter.side_effect = _filter

    with patch("staffing.cascade.AmbassadorEvent.objects", base_qs):
        summary = evaluate_noshow_cascades(now=now, dry_run=True, tenant_id=1)

    assert summary["flagged"] == 0
    unconf_filters = [f for f in captured_filters if "confirmed_at__isnull" in f]
    assert len(unconf_filters) == 1
    assert unconf_filters[0]["confirmation_requested_at__isnull"] is False


def test_public_rescue_claim_creates_job_with_rate_confirmation_and_unapproves_noshow():
    """Claiming /api/public/rescue/<token>/claim atomically:
    1) creates AmbassadorJob with the replaced shift's non-zero hourly rate,
    2) creates & dispatches EventConfirmation for the rescuing BA,
    3) sets is_approved=False + no_show_alerted_at on the replaced no-show BA."""
    now = datetime(2026, 12, 9, 16, 0, tzinfo=dt_tz.utc)
    tenant = SimpleNamespace(id=1, name="Liquid Death")
    ev = SimpleNamespace(
        id=200,
        uuid="00000000-0000-0000-0000-000000000200",
        name="Sprouts #9",
        address="100 Main St",
        date=now,
        start_time=now,
        end_time=now + timedelta(hours=4),
        timezone=None,
        event_type=SimpleNamespace(name="Retail Sampling"),
        created_by=SimpleNamespace(id=1),
    )
    orig_ae = SimpleNamespace(
        id=800,
        ambassador_id=50,
        is_approved=True,
        no_show_alerted_at=None,
        updated_by=None,
        save=MagicMock(),
    )
    alert = SimpleNamespace(
        id=900,
        uuid="00000000-0000-0000-0000-000000000900",
        tenant=tenant,
        tenant_id=1,
        event=ev,
        event_id=200,
        ambassador_event=orig_ae,
        ambassador_event_id=800,
        missing_ambassador_id=50,
        status=NoShowCascadeAlert.STATUS_DISPATCHED,
        delivery_audit=[],
        notified_backup_bas=[],
        notes="",
        resolved_at=None,
        save=MagicMock(),
        STATUS_OPEN=NoShowCascadeAlert.STATUS_OPEN,
        STATUS_DISPATCHED=NoShowCascadeAlert.STATUS_DISPATCHED,
        STATUS_COVERED=NoShowCascadeAlert.STATUS_COVERED,
    )
    backup_user = SimpleNamespace(
        id=61, first_name="Casey", last_name="Backup", email="casey@ba.io"
    )
    backup_ba = SimpleNamespace(
        id=60,
        uuid="00000000-0000-0000-0000-000000000060",
        user=backup_user,
        user_id=61,
        phone="5125550111",
    )
    new_ae = SimpleNamespace(id=801, ambassador=backup_ba, event=ev, is_approved=True)
    job = SimpleNamespace(id=300, rate=SimpleNamespace(id=400, amount=Decimal("32.00")))
    status = SimpleNamespace(id=10, slug="accepted")
    rate_32 = SimpleNamespace(id=400, amount=Decimal("32.00"))
    created_conf = SimpleNamespace(id=700, ba_email="casey@ba.io")

    # Build AmbassadorEvent manager mock supporting filter/exists, get_or_create, and lock of orig_ae
    ae_mgr = MagicMock()
    ae_mgr.filter.return_value.exists.return_value = False
    ae_mgr.get_or_create.return_value = (new_ae, True)
    ae_mgr.select_for_update.return_value.filter.return_value.first.return_value = orig_ae

    aj_mgr = MagicMock()
    aj_mgr.get_or_create.return_value = (SimpleNamespace(id=500, rate=rate_32), True)

    conf_mgr = MagicMock()
    conf_mgr.filter.return_value.order_by.return_value.first.return_value = None
    conf_mgr.create.return_value = created_conf
    conf_mgr.filter.return_value.update.return_value = 1

    tok = mint_rescue_token(900, 60)
    rf = RequestFactory()
    view = PublicRescueClaimView.as_view()

    with (
        patch("staffing.rescue.transaction.atomic", return_value=_mock_atomic()),
        patch("staffing.models.NoShowCascadeAlert.objects", _fake_qs([alert])),
        patch("events.models.Event.objects", _fake_qs([ev])),
        patch("ambassadors.models.Ambassador.objects", _fake_qs([backup_ba])),
        patch("ambassadors.models.AmbassadorEvent.objects", ae_mgr),
        patch(
            "staffing.rescue._resolve_rescue_job_and_rate",
            return_value=(job, status, rate_32),
        ),
        patch("jobs.models.AmbassadorJob.objects", aj_mgr),
        patch("events.models.EventConfirmation.objects", conf_mgr),
        patch("events.event_confirmations.send_confirmation_stage") as mock_send_conf,
        patch("staffing.cascade._ops_alert_emails", return_value=[]),
        patch("staffing.cascade._send_sms_fail_open"),
        patch(
            "ambassadors.draft_reminders.standing_checkin_url",
            return_value="https://client.igniteproductions.co/checkin/LD",
        ),
        patch("staffing.rescue.timezone.now", return_value=now),
    ):
        resp = view(rf.post(f"/api/public/rescue/{tok}/claim"), token=tok)

    assert resp.status_code == 200
    body = json.loads(resp.content.decode())
    assert body["ok"] is True

    # 1) AmbassadorJob created with proper $32/hr rate
    aj_mgr.get_or_create.assert_called_once()
    aj_defaults = aj_mgr.get_or_create.call_args.kwargs["defaults"]
    assert aj_defaults["rate"] is rate_32
    assert aj_defaults["status"] is status

    # 2) EventConfirmation created & STAGE_BOOKED dispatched post-commit
    conf_mgr.create.assert_called_once()
    assert conf_mgr.create.call_args.kwargs["ba_email"] == "casey@ba.io"
    assert conf_mgr.create.call_args.kwargs["send_reminders"] is True
    mock_send_conf.assert_called_once_with(created_conf, "booked")

    # 3) Replaced no-show AmbassadorEvent unapproved + stamped no_show_alerted_at
    assert orig_ae.is_approved is False
    assert orig_ae.no_show_alerted_at == now
    assert orig_ae.save.call_count == 1
    assert alert.status == NoShowCascadeAlert.STATUS_COVERED


def test_smart_ba_matching_applies_18_month_lookback_and_only_projection():
    now = datetime(2026, 12, 9, 12, 0, tzinfo=dt_tz.utc)
    expected_cutoff = now - timedelta(days=MATCHING_HISTORY_LOOKBACK_DAYS)

    recap_qs = _fake_qs([])
    custom_qs = _fake_qs([])
    with (
        patch("staffing.matching.Recap.objects", recap_qs),
        patch("staffing.matching.CustomRecap.objects", custom_qs),
    ):
        out = _units_per_hour_by_ambassador(1, [10, 20], now=now)
    assert out == {}
    assert recap_qs.only.called
    assert custom_qs.only.called

    ae_qs = _fake_qs([])
    os_qs = _fake_qs([])
    cand = SimpleNamespace(id=10, user_id=100)
    with (
        patch("staffing.matching.AmbassadorEvent.objects", ae_qs),
        patch("staffing.matching.OpenShift.objects", os_qs),
    ):
        rel = _checkin_reliability_by_ambassador([cand], now)
    assert rel == {10: (None, 0, 0)}
    assert ae_qs.filter.call_args.kwargs["event__start_time__gte"] == expected_cutoff
    assert ae_qs.only.called
    assert os_qs.filter.call_args.kwargs["created_at__gte"] == expected_cutoff


# ===========================================================================
# 3. Task 2 — Batched hours_check, Payroll Atomicity/Dedupe, Wingspan Reconcile
# ===========================================================================


def test_run_check_many_batches_multiple_tenants_in_one_pass():
    t0 = datetime(2026, 12, 5, 17, 0, tzinfo=dt_tz.utc)
    t1 = t0 + timedelta(hours=6)  # 2h over 4h booked -> HIGH over_booked
    sf_t1 = ShiftFacts(
        event_id=11,
        event_uuid="ev-11",
        event_name="Store A",
        tenant_id=1,
        ambassador_id=101,
        ambassador_uuid="ba-101",
        ambassador_name="Alex A",
        ba_user_id=1001,
        booked_start=t0,
        booked_end=t0 + timedelta(hours=4),
        scheduled_hours=4.0,
        first_in=t0,
        last_out=t1,
        worked_hours=6.0,
        estimated=False,
        has_recap=True,
    )
    sf_t2 = ShiftFacts(
        event_id=22,
        event_uuid="ev-22",
        event_name="Store B",
        tenant_id=2,
        ambassador_id=202,
        ambassador_uuid="ba-202",
        ambassador_name="Bri B",
        ba_user_id=2002,
        booked_start=t0,
        booked_end=t0 + timedelta(hours=4),
        scheduled_hours=4.0,
        first_in=t0,
        last_out=t1,
        worked_hours=6.0,
        estimated=False,
        has_recap=True,
    )
    sf_t1.store_changes = []
    sf_t2.store_changes = []

    review_qs = _fake_qs([])
    with (
        patch(
            "hours_check.service.gather_many",
            return_value={1: [sf_t1], 2: [sf_t2], 3: []},
        ) as mock_gm,
        patch("hours_check.models.HoursFlagReview.objects", review_qs),
    ):
        reports = run_check_many([2, 1, 3, 1], date(2026, 12, 1), date(2026, 12, 15))

    mock_gm.assert_called_once_with([1, 2, 3], date(2026, 12, 1), date(2026, 12, 15))
    assert review_qs.filter.call_count == 1
    assert set(reports.keys()) == {1, 2, 3}
    assert reports[1].flagged_shifts == 1
    assert reports[2].flagged_shifts == 1
    assert reports[3].total_shifts == 0


def test_compute_payroll_extras_uses_run_check_many_logs_errors_and_orders_cfv():
    ev1 = SimpleNamespace(id=101, tenant_id=1, tenant=None, mileage_rate=None)
    ev2 = SimpleNamespace(id=102, tenant_id=2, tenant=None, mileage_rate=None)

    fake_reports = {
        1: CheckReport(
            date(2026, 12, 1),
            date(2026, 12, 15),
            1,
            [
                SimpleNamespace(
                    facts=SimpleNamespace(ambassador_id=10),
                    flags=[
                        SimpleNamespace(
                            flag=SimpleNamespace(severity=hc_rules.HIGH),
                            reviewed=False,
                        )
                    ],
                )
            ],
            {},
        ),
        2: CheckReport(
            date(2026, 12, 1),
            date(2026, 12, 15),
            1,
            [
                SimpleNamespace(
                    facts=SimpleNamespace(ambassador_id=10),
                    flags=[
                        SimpleNamespace(
                            flag=SimpleNamespace(severity=hc_rules.HIGH),
                            reviewed=False,
                        )
                    ],
                )
            ],
            {},
        ),
    }

    cfv_qs = _fake_qs([(500, "$18.50"), (500, "$99.00")])
    with (
        patch("ambassadors.models.PayableMileageClaim.objects", _fake_qs([])),
        patch("ambassadors.models.MileageSession.objects", _fake_qs([])),
        patch("ambassadors.models.ShiftExtensionRequest.objects", _fake_qs([])),
        patch("recaps.models.CustomRecap.objects", _fake_qs([(500, 10)])),
        patch("recaps.models.CustomFieldValue.objects", cfv_qs),
        patch("recaps.models.Recap.objects", _fake_qs([])),
        patch("events.models.PayrollApproval.objects", _fake_qs([])),
        patch("ambassadors.models.AmbassadorReferral.objects", _fake_qs([])),
        patch("hours_check.service.run_check_many", return_value=fake_reports) as mock_rcm,
    ):
        extras = compute_payroll_extras(
            events=[ev1, ev2],
            amb_ids={10},
            user_to_amb={100: 10},
            rates={},
            shift_hours_meta={},
            start=date(2026, 12, 1),
            end=date(2026, 12, 15),
            tenant_ids={1, 2},
        )

    mock_rcm.assert_called_once_with([1, 2], date(2026, 12, 1), date(2026, 12, 15))
    cfv_qs.order_by.assert_called_with("id")
    # Deterministic first-positive-wins ($18.50, not $99.00)
    assert extras[10]["expense_reimbursement"] == pytest.approx(18.50)
    assert extras[10]["high_hours_check_warnings"] == 2

    # When run_check_many raises, compute_payroll_extras logs via logger.exception & fails open
    with (
        patch("ambassadors.models.PayableMileageClaim.objects", _fake_qs([])),
        patch("ambassadors.models.MileageSession.objects", _fake_qs([])),
        patch("ambassadors.models.ShiftExtensionRequest.objects", _fake_qs([])),
        patch("recaps.models.CustomRecap.objects", _fake_qs([])),
        patch("recaps.models.Recap.objects", _fake_qs([])),
        patch("events.models.PayrollApproval.objects", _fake_qs([])),
        patch("ambassadors.models.AmbassadorReferral.objects", _fake_qs([])),
        patch("hours_check.service.run_check_many", side_effect=RuntimeError("boom")),
        patch("events.payroll.logger.exception") as mock_log_exc,
    ):
        extras_err = compute_payroll_extras(
            events=[ev1, ev2],
            amb_ids={10},
            user_to_amb={100: 10},
            rates={},
            shift_hours_meta={},
            start=date(2026, 12, 1),
            end=date(2026, 12, 15),
            tenant_ids={1, 2},
        )
    assert mock_log_exc.call_count == 1
    assert extras_err[10]["high_hours_check_warnings"] == 0


def test_payroll_approve_atomic_and_unapprove_returns_actual_deleted_count():
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=1)))
    )
    inp = ApprovePayrollInput(
        start_date="2026-12-01",
        end_date="2026-12-15",
        tenant_id="1",
        ambassador_uuids=["u1", "u2"],
    )

    # unapprove: 2 BAs requested, but only 1 PayrollApproval row actually deleted -> count == 1
    with (
        patch("events.payroll._accessible_tenants", new=AsyncMock(return_value=(True, None))),
        patch("ambassadors.models.Ambassador.objects", _fake_qs([(10, "u1"), (20, "u2")])),
        patch("events.models.PayrollApproval.objects", _fake_qs([], delete_count=1)),
    ):
        res_un = asyncio.run(_payroll_action(info, inp, kind="unapprove"))
    assert res_un.success is True
    assert res_un.count == 1
    assert "1 BA" in res_un.message

    # approve: runs inside transaction.atomic()
    atomic_cm = _mock_atomic()
    pa_mgr = MagicMock()
    with (
        patch("events.payroll._accessible_tenants", new=AsyncMock(return_value=(True, None))),
        patch("ambassadors.models.Ambassador.objects", _fake_qs([(10, "u1"), (20, "u2")])),
        patch(
            "events.payroll._compute_period_hours",
            return_value={
                10: {"hours": 4.0, "pay": 120.0, "any": True},
                20: {"hours": 3.0, "pay": 90.0, "any": True},
            },
        ),
        patch("events.payroll.transaction.atomic", return_value=atomic_cm) as mock_at,
        patch("events.models.PayrollApproval.objects", pa_mgr),
    ):
        res_ap = asyncio.run(_payroll_action(info, inp, kind="approve"))
    assert res_ap.success is True
    assert res_ap.count == 2
    mock_at.assert_called_once()
    assert atomic_cm.__enter__.call_count == 1
    assert pa_mgr.update_or_create.call_count == 2


def test_reconcile_wingspan_payroll_approvals_dry_run_and_apply():
    ap1 = SimpleNamespace(
        id=1,
        uuid="ap-1",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 7),
        estimated_pay=Decimal("180.00"),
        paid_at=None,
        tenant=SimpleNamespace(name="Torch"),
        ambassador=SimpleNamespace(
            uuid="ba-1",
            user=SimpleNamespace(email="Maya@Example.io"),
        ),
    )
    # Multi-tenant BA paid in one combined payout ($100 + $150 = $250)
    ap2a = SimpleNamespace(
        id=2,
        uuid="ap-2a",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 7),
        estimated_pay=Decimal("100.00"),
        paid_at=None,
        tenant=SimpleNamespace(name="Torch"),
        ambassador=SimpleNamespace(
            uuid="ba-2",
            user=SimpleNamespace(email="alex@example.io"),
        ),
    )
    ap2b = SimpleNamespace(
        id=3,
        uuid="ap-2b",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 7),
        estimated_pay=Decimal("150.00"),
        paid_at=None,
        tenant=SimpleNamespace(name="Liquid Death"),
        ambassador=SimpleNamespace(
            uuid="ba-2",
            user=SimpleNamespace(email="alex@example.io"),
        ),
    )
    ap_unmatched = SimpleNamespace(
        id=4,
        uuid="ap-4",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 7),
        estimated_pay=Decimal("220.00"),
        paid_at=None,
        tenant=SimpleNamespace(name="Torch"),
        ambassador=SimpleNamespace(
            uuid="ba-4",
            user=SimpleNamespace(email="pending@example.io"),
        ),
    )

    payments = [
        Payment(
            id="pay_1",
            contractor_email="maya@example.io",
            amount=180.25,  # within $1.00 tolerance
            status="paid",
            pay_date="2026-12-11",
        ),
        Payment(
            id="pay_2",
            contractor_email="alex@example.io",
            amount=250.00,
            status="sent",
            pay_date="2026-12-12",
        ),
        Payment(
            id="pay_pending",
            contractor_email="pending@example.io",
            amount=220.00,
            status="pending",  # must be ignored
            pay_date="2026-12-12",
        ),
    ]

    pa_qs = _fake_qs([ap1, ap2a, ap2b, ap_unmatched], update_count=1)
    with (
        patch("wingspan.client.is_connected", return_value=True),
        patch("wingspan.client.list_payments", new=AsyncMock(return_value=payments)),
        patch("events.models.PayrollApproval.objects", pa_qs),
    ):
        dry = asyncio.run(
            reconcile_wingspan_payroll_approvals(
                date(2026, 12, 1), date(2026, 12, 15), dry_run=True
            )
        )
    assert dry["success"] is True
    assert dry["dry_run"] is True
    assert dry["matched_count"] == 3
    assert dry["updated_count"] == 0
    assert dry["unmatched_approvals"] == 1
    assert pa_qs.update.call_count == 0

    pa_qs2 = _fake_qs([ap1, ap2a, ap2b, ap_unmatched], update_count=1)
    with (
        patch("wingspan.client.is_connected", return_value=True),
        patch("wingspan.client.list_payments", new=AsyncMock(return_value=payments)),
        patch("events.models.PayrollApproval.objects", pa_qs2),
        patch("events.payroll.transaction.atomic", return_value=_mock_atomic()) as mock_at,
    ):
        applied = asyncio.run(
            reconcile_wingspan_payroll_approvals(
                date(2026, 12, 1), date(2026, 12, 15), dry_run=False
            )
        )
    assert applied["success"] is True
    assert applied["matched_count"] == 3
    assert applied["updated_count"] == 3
    assert mock_at.call_count == 1
    assert pa_qs2.update.call_count == 3

    # Mutation wrapper rejects inverted date range gracefully
    res_bad = asyncio.run(
        PayrollMutations().reconcile_wingspan_payroll_approvals(
            MagicMock(),
            start_date="2026-12-20",
            end_date="2026-12-01",
            dry_run=True,
        )
    )
    assert res_bad.success is False
    assert "endDate" in res_bad.message


# ===========================================================================
# 4. Task 3 — Live Gross Margin on eventPnl & campaignCost + Unbilled Rollup
# ===========================================================================


def test_event_pnl_rows_computes_invoiced_and_rate_card_billable_gross_margin():
    ev_dt = datetime(2026, 12, 5, 17, 0, tzinfo=dt_tz.utc)
    events = [
        # Event 1: billed ($500 invoiced), 4h @ $30/hr = $120 labor + $30 spend = $150 cost -> $350 margin (70.0%)
        {
            "id": 1,
            "uuid": "u-1",
            "name": "Billed Store",
            "date": ev_dt,
            "start_time": ev_dt,
            "end_time": ev_dt + timedelta(hours=4),
            "event_type_id": 7,
        },
        # Event 2: unbilled, matches ProviderAgreement ($350 for 4h + 1 extra hr @ $75 + $25 spend + 5% admin on product = $451.25)
        # Cost = 5h @ $30 = $150 + $25 spend = $175 -> margin = $276.25 (61.2%)
        {
            "id": 2,
            "uuid": "u-2",
            "name": "Unbilled SOW Store",
            "date": ev_dt + timedelta(days=1),
            "start_time": ev_dt + timedelta(days=1),
            "end_time": ev_dt + timedelta(days=1, hours=5),
            "event_type_id": 7,
        },
        # Event 3: unbilled, no matching agreement -> revenue/margin = None
        {
            "id": 3,
            "uuid": "u-3",
            "name": "Unbilled No SOW",
            "date": ev_dt + timedelta(days=2),
            "start_time": ev_dt + timedelta(days=2),
            "end_time": ev_dt + timedelta(days=2, hours=4),
            "event_type_id": 99,
        },
    ]

    agreement = SimpleNamespace(
        id=50,
        event_type_id=7,
        provider=SimpleNamespace(is_ignite_managed=True),
        contracted_demo_fee=Decimal("350.00"),
        included_hours=Decimal("4.00"),
        extra_hour_rate=Decimal("75.00"),
        admin_fee_percent=Decimal("5.00"),
        admin_fee_bases=[BrandCostLine.CAT_PRODUCT],
        effective_from=date(2026, 1, 1),
        effective_to=None,
    )

    with (
        patch("events.models.Event.objects", _fake_qs(events)),
        patch(
            "ambassadors.models.AmbassadorEvent.objects",
            _fake_qs([(1, 10), (2, 10), (3, 10)]),
        ),
        patch("ambassadors.models.Attendance.objects", _fake_qs([])),
        patch(
            "jobs.models.AmbassadorJob.objects",
            _fake_qs([(1, 10, Decimal("30")), (2, 10, Decimal("30")), (3, 10, Decimal("30"))]),
        ),
        patch(
            "recaps.receipts_export.collect_expense_rows",
            return_value=[
                {"event_uuid": "u-1", "amount": 30.0},
                {"event_uuid": "u-2", "amount": 25.0},
            ],
        ),
        patch(
            "billing.models.InvoiceLineItem.objects",
            _fake_qs([{"event_id": 1, "total_amt": Decimal("500.00")}]),
        ),
        patch("pilot.models.ProviderAgreement.objects", _fake_qs([agreement])),
    ):
        rows = event_pnl_rows(1, date(2026, 12, 1), date(2026, 12, 31))

    assert len(rows) == 3
    by_id = {r["event_id"]: r for r in rows}

    r1 = by_id[1]
    assert r1["is_billed"] is True
    assert r1["invoiced_revenue"] == 500.0
    assert r1["billable_revenue"] == 500.0
    assert r1["total_cost"] == 150.0
    assert r1["gross_margin"] == 350.0
    assert r1["gross_margin_pct"] == 70.0

    r2 = by_id[2]
    assert r2["is_billed"] is False
    assert r2["invoiced_revenue"] is None
    assert r2["billable_revenue"] == 451.25
    assert r2["total_cost"] == 175.0
    assert r2["gross_margin"] == 276.25
    assert r2["gross_margin_pct"] == 61.2

    r3 = by_id[3]
    assert r3["is_billed"] is False
    assert r3["invoiced_revenue"] is None
    assert r3["billable_revenue"] is None
    assert r3["gross_margin"] is None
    assert r3["gross_margin_pct"] is None

    # Direct helper check for hourly-only agreement (no flat demo fee)
    hourly_ag = SimpleNamespace(
        contracted_demo_fee=None,
        extra_hour_rate=Decimal("65.00"),
        included_hours=Decimal("4.00"),
        admin_fee_percent=Decimal("0"),
        admin_fee_bases=[],
    )
    assert estimate_event_billable_revenue(hourly_ag, hours_total=4.0) == 260.0


def test_campaign_cost_rolls_up_margin_and_unbilled_metrics():
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=1)))
    )
    fake_rows = [
        {
            "event_id": 1,
            "ba_count": 1,
            "hours": 4.0,
            "labor_cost": 120.0,
            "spend": 30.0,
            "total_cost": 150.0,
            "missing_rates": 0,
            "billable_revenue": 500.0,
            "invoiced_revenue": 500.0,
            "is_billed": True,
            "gross_margin": 350.0,
            "gross_margin_pct": 70.0,
        },
        {
            "event_id": 2,
            "ba_count": 1,
            "hours": 4.0,
            "labor_cost": 120.0,
            "spend": 0.0,
            "total_cost": 120.0,
            "missing_rates": 0,
            "billable_revenue": 400.0,
            "invoiced_revenue": None,
            "is_billed": False,
            "gross_margin": 280.0,
            "gross_margin_pct": 70.0,
        },
    ]

    with (
        patch(
            "events.campaign_pnl._accessible_tenants",
            new=AsyncMock(return_value=(True, None)),
        ),
        patch("events.campaign_pnl.Event.objects", _fake_qs([10])),
        patch("tenants.models.Tenant.objects", _fake_qs([(10, "Torch")])),
        patch("events.pnl.event_pnl_rows", return_value=fake_rows),
        patch(
            "events.campaign_pnl._program_output",
            return_value={"samples": 100, "engagements": 200, "units_sold": 50},
        ),
    ):
        report = asyncio.run(
            CampaignPnlQueries().campaign_cost(
                info, start_date="2026-12-01", end_date="2026-12-31"
            )
        )

    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.billable_revenue == 900.0
    assert row.invoiced_revenue == 500.0
    assert row.gross_margin == 630.0
    assert row.gross_margin_pct == 70.0
    assert row.unbilled_events_count == 1
    assert row.unbilled_estimated_revenue == 400.0

    assert report.billable_revenue == 900.0
    assert report.invoiced_revenue == 500.0
    assert report.gross_margin == 630.0
    assert report.gross_margin_pct == 70.0
    assert report.unbilled_events_count == 1
    assert report.unbilled_estimated_revenue == 400.0


def test_unbilled_revenue_rollup_computes_per_tenant_and_grand_totals():
    t1 = SimpleNamespace(id=1, name="Torch")
    t2 = SimpleNamespace(id=2, name="Liquid Death")
    ev1 = SimpleNamespace(
        id=101,
        tenant_id=1,
        tenant=t1,
        event_type_id=5,
        date=datetime(2026, 12, 2, 18, 0, tzinfo=dt_tz.utc),
        start_time=datetime(2026, 12, 2, 18, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 2, 22, 0, tzinfo=dt_tz.utc),
    )
    ev2 = SimpleNamespace(
        id=102,
        tenant_id=1,
        tenant=t1,
        event_type_id=5,
        date=datetime(2026, 12, 8, 18, 0, tzinfo=dt_tz.utc),
        start_time=datetime(2026, 12, 8, 18, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 8, 22, 0, tzinfo=dt_tz.utc),
    )
    ev3 = SimpleNamespace(
        id=201,
        tenant_id=2,
        tenant=t2,
        event_type_id=8,
        date=datetime(2026, 12, 5, 18, 0, tzinfo=dt_tz.utc),
        start_time=datetime(2026, 12, 5, 18, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 5, 22, 0, tzinfo=dt_tz.utc),
    )
    ag1 = SimpleNamespace(
        id=1,
        tenant_id=1,
        event_type_id=5,
        provider=SimpleNamespace(is_ignite_managed=True),
        contracted_demo_fee=Decimal("400.00"),
        included_hours=Decimal("4.00"),
        extra_hour_rate=Decimal("75.00"),
        admin_fee_percent=Decimal("0"),
        admin_fee_bases=[],
        effective_from=None,
        effective_to=None,
    )
    ag2 = SimpleNamespace(
        id=2,
        tenant_id=2,
        event_type_id=8,
        provider=SimpleNamespace(is_ignite_managed=True),
        contracted_demo_fee=Decimal("350.00"),
        included_hours=Decimal("4.00"),
        extra_hour_rate=Decimal("60.00"),
        admin_fee_percent=Decimal("0"),
        admin_fee_bases=[],
        effective_from=None,
        effective_to=None,
    )

    with (
        patch("billing.schema.unbilled_events_queryset", return_value=[ev1, ev2, ev3]),
        patch("pilot.models.ProviderAgreement.objects", _fake_qs([ag1, ag2])),
        patch(
            "ambassadors.models.AmbassadorEvent.objects",
            _fake_qs([(101, 10), (102, 10), (201, 20)]),
        ),
        patch("ambassadors.attendance_hours.clock_facts", return_value={}),
    ):
        rollup = compute_unbilled_revenue_rollup(date(2026, 12, 1), date(2026, 12, 31))

    assert rollup.total_unbilled_events == 3
    assert rollup.total_estimated_revenue == 1150.0
    assert len(rollup.rows) == 2
    assert rollup.rows[0].tenant_name == "Torch"
    assert rollup.rows[0].unbilled_events_count == 2
    assert rollup.rows[0].estimated_revenue == 800.0
    assert rollup.rows[0].earliest_date == "2026-12-02"
    assert rollup.rows[0].latest_date == "2026-12-08"
    assert rollup.rows[1].tenant_name == "Liquid Death"
    assert rollup.rows[1].unbilled_events_count == 1
    assert rollup.rows[1].estimated_revenue == 350.0

    # Resolver handles invalid date range gracefully
    empty = asyncio.run(
        BillingQueryClient().unbilled_revenue_rollup(
            MagicMock(), start_date="2026-12-31", end_date="2026-12-01"
        )
    )
    assert empty.total_unbilled_events == 0
    assert empty.rows == []


# ===========================================================================
# 5. PostgreSQL CI Integration Tests (skipped under local SQLite-in-memory)
# ===========================================================================

if not _IS_SQLITE:
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase

    @pytest.mark.django_db(transaction=True)
    class TestPostgresConfirmationRescuePayrollMargin(AmbassadorsGraphQLTestCase):
        """End-to-end PostgreSQL CI smoke tests using real ORM queries."""

        def test_postgres_cascade_guard_and_unbilled_rollup_and_pnl_end_to_end(self):
            roles = self.setup_default_roles()
            sys_user = self.get_system_user()
            tenant = self.create_tenant(name="W4 Integration Brand")
            ba_user = self.create_user(
                username="w4-ba",
                email="w4-ba@realdomain.io",
                role=roles["ambassador"],
            )
            ba = self.create_ambassador(user=ba_user, phone="5125550199")
            self.create_tenanted_user(ba_user, tenant)

            now = datetime.now(dt_tz.utc)
            ev_soon = self.create_event(
                name="Soon Unasked Shift",
                tenant=tenant,
                date=now + timedelta(minutes=60),
                start_time=now + timedelta(minutes=60),
                end_time=now + timedelta(hours=5),
            )
            ae_unasked = AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev_soon,
                tenant=tenant,
                is_approved=True,
                confirmation_requested_at=None,
                created_by=sys_user,
            )

            # Never asked to confirm -> cascade guard must NOT flag
            res_before = evaluate_noshow_cascades(
                now=now, dry_run=True, tenant_id=tenant.id
            )
            assert res_before["checked_unconfirmed"] == 0

            # Once confirmation_requested_at is stamped -> cascade DOES flag
            AmbassadorEvent.objects.filter(id=ae_unasked.id).update(
                confirmation_requested_at=now - timedelta(hours=12)
            )
            res_after = evaluate_noshow_cascades(
                now=now, dry_run=True, tenant_id=tenant.id
            )
            assert res_after["checked_unconfirmed"] == 1
            assert res_after["flagged"] == 1

            # Past shift with InvoiceLineItem appears as billed in event_pnl_rows
            past_start = now - timedelta(days=2)
            ev_past = self.create_event(
                name="Past Billed Shift",
                tenant=tenant,
                date=past_start,
                start_time=past_start,
                end_time=past_start + timedelta(hours=4),
            )
            AmbassadorEvent.objects.create(
                ambassador=ba,
                event=ev_past,
                tenant=tenant,
                is_approved=True,
                created_by=sys_user,
            )
            inv = Invoice.objects.create(
                tenant=tenant,
                status=Invoice.STATUS_SENT,
                created_by=sys_user,
            )
            InvoiceLineItem.objects.create(
                invoice=inv,
                description="Retail Demo",
                quantity=Decimal("1.00"),
                unit_price=Decimal("425.00"),
                amount=Decimal("425.00"),
                event=ev_past,
            )
            pnl = event_pnl_rows(
                tenant.id, (past_start - timedelta(days=1)).date(), now.date()
            )
            by_ev = {r["event_id"]: r for r in pnl}
            assert by_ev[ev_past.id]["is_billed"] is True
            assert by_ev[ev_past.id]["invoiced_revenue"] == 425.0
            assert by_ev[ev_past.id]["billable_revenue"] == 425.0

            # And billed event is excluded from unbilled_events_queryset
            rollup = compute_unbilled_revenue_rollup(
                (past_start - timedelta(days=1)).date(), now.date(), now=now
            )
            assert all(r.tenant_name != tenant.name for r in rollup.rows)
