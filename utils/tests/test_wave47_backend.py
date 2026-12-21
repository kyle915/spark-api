"""Unit & SQL-compilation tests for Wave 47 backend tracks (zero DB migrations, --noconftest SQLite)."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db.models import Avg, Count, Q
from django.test import RequestFactory, override_settings
from django.urls import resolve
from graphql import GraphQLError

from ambassadors import reliability
from ambassadors.models import (
    Ambassador,
    AmbassadorEvent,
    AmbassadorRating,
    Attendance,
    OpenShift,
)
from billing import models as billing_models
from billing import views as billing_views
from billing.mutations import generate_draft_invoices_batch
from billing.tokens import make_invoice_token
from consumer_mentions import tagging as cm_tagging
from pilot import subscriptions as pilot_subs
from pilot import views as pilot_views
from pilot.models import WorkspaceMembership, WorkspaceSharedLink
from recaps import comment_insights, feedback_themes, receipt_reader
from recaps.models import CustomRecap, RecapFlag
from utils import admin_ops_views, batch_jobs


def _admin_user(email: str = "ops@igniteproductions.co"):
    return SimpleNamespace(
        pk=1,
        id=1,
        email=email,
        first_name="Ops",
        last_name="Admin",
        is_authenticated=True,
        is_active=True,
        is_staff=True,
        is_superuser=False,
    )


def _client_user(email: str = "buyer@brand.com"):
    return SimpleNamespace(
        pk=2,
        id=2,
        email=email,
        first_name="Brand",
        last_name="Buyer",
        is_authenticated=True,
        is_active=True,
        is_staff=False,
        is_superuser=False,
    )


def _make_fake_invoice(
    *,
    inv_id: int = 42,
    status: str = "sent",
    total: Decimal = Decimal("250.50"),
    currency: str = "USD",
    tenant_uuid: str | None = None,
    deleted: bool = False,
):
    t_uuid = tenant_uuid or str(uuid4())
    tenant = SimpleNamespace(id=10, uuid=t_uuid, name="Acme Spirits")
    inv = SimpleNamespace(
        id=inv_id,
        uuid=str(uuid4()),
        number=f"INV-{inv_id:05d}",
        status=status,
        total=total,
        currency=currency,
        tenant=tenant,
        tenant_id=10,
        sent_at=None,
        paid_at=None,
        deleted_at=None if not deleted else datetime.now(tz=dt_timezone.utc),
        save=MagicMock(),
    )
    return inv


# ---------------------------------------------------------------------------
# 0. URL resolution & receipt-flags safety invariant
# ---------------------------------------------------------------------------


def test_wave47_url_resolution():
    assert resolve("/api/billing/invoices/batch-draft").func is billing_views.batch_draft_invoices_view
    assert resolve("/api/billing/invoices/batch-draft/").func is billing_views.batch_draft_invoices_view
    assert resolve("/api/public/invoice/abc123/checkout").func is billing_views.public_invoice_checkout_view
    assert resolve("/api/public/invoice/abc123/pdf").func is billing_views.public_invoice_pdf_view
    assert resolve("/api/public/invoice/abc123").func is billing_views.public_invoice_view
    assert resolve("/api/pilot/workspace-share-links").func is pilot_views.workspace_share_links_view
    assert resolve("/api/pilot/workspace-share-links/42/revoke").func is pilot_views.revoke_workspace_share_link_view
    assert resolve("/api/admin/ba-reliability").func is admin_ops_views.admin_ba_reliability_view
    assert settings.RECEIPT_FLAGS_ENABLED is False


# ---------------------------------------------------------------------------
# 1. Server-side batch invoicing
# ---------------------------------------------------------------------------


def test_generate_draft_invoices_batch_partial_failure_isolation():
    inv = _make_fake_invoice(inv_id=77, total=Decimal("410.00"))

    def fake_build(*, tenant_id, start_date, end_date, due_in_days, notes, user):
        if tenant_id == 1:
            raise GraphQLError("No eligible unbilled events.")
        if tenant_id == 2:
            return inv, 3
        raise RuntimeError("Unexpected boom")

    with patch("billing.mutations._build_draft_invoice_from_events_sync", side_effect=fake_build):
        results = generate_draft_invoices_batch(
            [1, 2, 2, "not-an-id", 3],
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
            user=_admin_user(),
        )

    assert len(results) == 4  # duplicate tenant 2 deduplicated
    assert results[0]["tenantId"] == "1" and results[0]["ok"] is False and results[0]["invoiceId"] is None
    assert "No eligible" in results[0]["error"]
    assert results[1]["tenantId"] == "2" and results[1]["ok"] is True and results[1]["invoiceId"] == "77"
    assert results[1]["invoiceNumber"] == "INV-00077" and results[1]["eventCount"] == 3
    assert results[2]["tenantId"] == "not-an-id" and results[2]["ok"] is False
    assert results[3]["tenantId"] == "3" and results[3]["ok"] is False and "Unexpected boom" in results[3]["error"]


def test_batch_draft_invoices_view_auth_and_validation():
    rf = RequestFactory()
    payload = json.dumps(
        {
            "tenantIds": [1, 2],
            "startDate": "2026-11-01",
            "endDate": "2026-11-30",
        }
    )

    # 401 unauthenticated
    req = rf.post("/api/billing/invoices/batch-draft", data=payload, content_type="application/json")
    with patch("tenants.brand_kit_studio._authenticated_user", return_value=None):
        resp = asyncio.run(billing_views.batch_draft_invoices_view(req))
    assert resp.status_code == 401

    # 403 non-admin
    req = rf.post("/api/billing/invoices/batch-draft", data=payload, content_type="application/json")
    with (
        patch("tenants.brand_kit_studio._authenticated_user", return_value=_client_user()),
        patch("utils.graphql.permissions.user_grants_ignite_admin", return_value=False),
    ):
        resp = asyncio.run(billing_views.batch_draft_invoices_view(req))
    assert resp.status_code == 403

    # 400 inverted date range
    bad_req = rf.post(
        "/api/billing/invoices/batch-draft",
        data=json.dumps({"tenantIds": [1], "startDate": "2026-12-01", "endDate": "2026-11-01"}),
        content_type="application/json",
    )
    with (
        patch("tenants.brand_kit_studio._authenticated_user", return_value=_admin_user()),
        patch("utils.graphql.permissions.user_grants_ignite_admin", return_value=True),
    ):
        resp = asyncio.run(billing_views.batch_draft_invoices_view(bad_req))
    assert resp.status_code == 400

    # 200 success
    fake_results = [
        {"tenantId": "1", "ok": True, "invoiceId": "9", "invoiceNumber": "INV-00009", "total": "100.00", "eventCount": 1, "error": None},
        {"tenantId": "2", "ok": False, "invoiceId": None, "invoiceNumber": None, "total": None, "eventCount": 0, "error": "None found"},
    ]
    ok_req = rf.post("/api/billing/invoices/batch-draft", data=payload, content_type="application/json")
    with (
        patch("tenants.brand_kit_studio._authenticated_user", return_value=_admin_user()),
        patch("utils.graphql.permissions.user_grants_ignite_admin", return_value=True),
        patch("billing.mutations.generate_draft_invoices_batch", return_value=fake_results) as m_gen,
    ):
        resp = asyncio.run(billing_views.batch_draft_invoices_view(ok_req))
    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body["ok"] is True
    assert body["createdCount"] == 1
    assert body["failedCount"] == 1
    assert len(body["results"]) == 2
    m_gen.assert_called_once()


# ---------------------------------------------------------------------------
# 2. Stateless Stripe Pay Now checkout + webhook handling
# ---------------------------------------------------------------------------


@override_settings(STRIPE_SECRET_KEY="", STRIPE_BILLING_MODE="test", ABUSE_HTTP_RATE_LIMIT_ENABLED=False)
def test_public_invoice_checkout_unconfigured_returns_payments_not_enabled():
    inv = _make_fake_invoice(inv_id=42, status=billing_models.Invoice.STATUS_SENT, total=Decimal("125.00"))
    token = make_invoice_token(42)
    req = RequestFactory().post(f"/api/public/invoice/{token}/checkout")
    with patch("billing.views._load_invoice_or_404", return_value=inv):
        resp = asyncio.run(billing_views.public_invoice_checkout_view(req, token))
    assert resp.status_code == 200
    assert json.loads(resp.content) == {"ok": False, "reason": "Payments not enabled"}


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy", STRIPE_BILLING_MODE="test", ABUSE_HTTP_RATE_LIMIT_ENABLED=False)
def test_public_invoice_checkout_validation_and_session_creation():
    rf = RequestFactory()
    token = make_invoice_token(42)

    # Paid invoice rejected
    paid_inv = _make_fake_invoice(status=billing_models.Invoice.STATUS_PAID)
    with patch("billing.views._load_invoice_or_404", return_value=paid_inv):
        resp = asyncio.run(billing_views.public_invoice_checkout_view(rf.post("/x"), token))
    assert resp.status_code == 400 and json.loads(resp.content)["ok"] is False

    # Void invoice rejected
    void_inv = _make_fake_invoice(status=billing_models.Invoice.STATUS_VOID)
    with patch("billing.views._load_invoice_or_404", return_value=void_inv):
        resp = asyncio.run(billing_views.public_invoice_checkout_view(rf.post("/x"), token))
    assert resp.status_code == 400 and json.loads(resp.content)["ok"] is False

    # Zero total rejected
    zero_inv = _make_fake_invoice(status=billing_models.Invoice.STATUS_SENT, total=Decimal("0.00"))
    with patch("billing.views._load_invoice_or_404", return_value=zero_inv):
        resp = asyncio.run(billing_views.public_invoice_checkout_view(rf.post("/x"), token))
    assert resp.status_code == 400 and json.loads(resp.content)["ok"] is False

    # Valid sent invoice creates mode=payment session with invoice metadata
    sent_inv = _make_fake_invoice(inv_id=42, status=billing_models.Invoice.STATUS_SENT, total=Decimal("199.95"))
    mock_http_resp = MagicMock()
    mock_http_resp.raise_for_status = MagicMock()
    mock_http_resp.json.return_value = {"id": "cs_test_inv_42", "url": "https://checkout.stripe.com/pay/cs_test_inv_42"}

    with (
        patch("billing.views._load_invoice_or_404", return_value=sent_inv),
        patch("pilot.subscriptions.httpx.post", return_value=mock_http_resp) as m_post,
    ):
        resp = asyncio.run(billing_views.public_invoice_checkout_view(rf.post("/x"), token))

    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body == {
        "ok": True,
        "sessionId": "cs_test_inv_42",
        "url": "https://checkout.stripe.com/pay/cs_test_inv_42",
    }
    sent_form = m_post.call_args.kwargs["data"]
    assert sent_form["mode"] == "payment"
    assert sent_form["line_items[0][price_data][unit_amount]"] == "19995"
    assert sent_form["metadata[spark_kind]"] == "invoice_payment"
    assert sent_form["metadata[invoice_id]"] == "42"
    assert sent_form["payment_intent_data[metadata][spark_kind]"] == "invoice_payment"


@override_settings(
    STRIPE_SECRET_KEY="sk_test_dummy",
    STRIPE_BILLING_MODE="test",
    ABUSE_GUARDRAILS_ENABLED=True,
    ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
    PUBLIC_CHECKOUT_IP_PER_MINUTE=1,
    PUBLIC_CHECKOUT_IP_PER_HOUR=5,
)
def test_public_invoice_checkout_rate_limited():
    cache.clear()
    inv = _make_fake_invoice(inv_id=42, status=billing_models.Invoice.STATUS_SENT, total=Decimal("10.00"))
    token = make_invoice_token(42)
    rf = RequestFactory()
    mock_http_resp = MagicMock()
    mock_http_resp.raise_for_status = MagicMock()
    mock_http_resp.json.return_value = {"id": "cs_1", "url": "https://checkout.stripe.com/1"}
    fake_rl = SimpleNamespace(degraded=True, allowed=True, retry_after=0)
    with (
        patch("billing.views._load_invoice_or_404", return_value=inv),
        patch("billing.views.limiter_hit", return_value=fake_rl),
        patch("pilot.subscriptions.httpx.post", return_value=mock_http_resp),
    ):
        r1 = asyncio.run(billing_views.public_invoice_checkout_view(rf.post("/x"), token))
        r2 = asyncio.run(billing_views.public_invoice_checkout_view(rf.post("/x"), token))
    assert r1.status_code == 200
    assert r2.status_code == 429


@override_settings(STRIPE_BILLING_MODE="test", STRIPE_WEBHOOK_SECRET="whsec_unit_test")
def test_stripe_webhook_invoice_payment_idempotent_and_isolated():
    tenant_uuid = str(uuid4())
    inv = _make_fake_invoice(
        inv_id=42, status=billing_models.Invoice.STATUS_SENT, tenant_uuid=tenant_uuid
    )

    def _make_signed(event_id: str, *, payment_status: str = "paid", inv_tenant_uuid: str = tenant_uuid):
        payload = json.dumps(
            {
                "id": event_id,
                "type": "checkout.session.completed",
                "created": 1765000000,
                "livemode": False,
                "data": {
                    "object": {
                        "id": "cs_test_inv_42",
                        "payment_status": payment_status,
                        "metadata": {
                            "spark_kind": "invoice_payment",
                            "invoice_id": "42",
                            "tenant_uuid": inv_tenant_uuid,
                        },
                    }
                },
            }
        ).encode("utf-8")
        sig = pilot_subs.sign_stripe_webhook_payload(payload, secret="whsec_unit_test")
        return payload, sig

    mock_inv_qs = MagicMock()
    mock_inv_qs.filter.return_value.first.return_value = inv
    mock_wh_filter = MagicMock()
    mock_wh_filter.exists.return_value = False

    webhook_fn = getattr(pilot_subs.process_stripe_webhook, "__wrapped__", pilot_subs.process_stripe_webhook)

    with (
        patch("pilot.subscriptions.StripeWebhookEvent.objects.filter", return_value=mock_wh_filter),
        patch("pilot.subscriptions.StripeWebhookEvent.objects.create") as m_wh_create,
        patch("pilot.subscriptions._resolve_tenant_for_stripe_object", return_value=None),
        patch("billing.models.Invoice.objects.select_for_update", return_value=mock_inv_qs),
    ):
        # 1. Pending ACH (unpaid) leaves invoice sent
        body_u, sig_u = _make_signed("evt_unpaid", payment_status="unpaid")
        res_u = webhook_fn(body_u, sig_u)
        assert res_u["status"] == "ignored_unmatched"
        assert inv.status == billing_models.Invoice.STATUS_SENT

        # 2. Cross-tenant UUID mismatch leaves invoice untouched
        body_x, sig_x = _make_signed("evt_cross", inv_tenant_uuid=str(uuid4()))
        res_x = webhook_fn(body_x, sig_x)
        assert res_x["status"] == "ignored_unmatched"
        assert inv.status == billing_models.Invoice.STATUS_SENT

        # 3. Valid paid event marks invoice paid and stamps sent_at & paid_at
        body_p, sig_p = _make_signed("evt_paid_1")
        res_p = webhook_fn(body_p, sig_p)
        assert res_p["ok"] is True
        assert res_p["status"] == "processed"
        assert res_p["already_paid"] is False
        assert inv.status == billing_models.Invoice.STATUS_PAID
        assert inv.sent_at is not None and inv.paid_at is not None
        inv.save.assert_called_once()

        # 4. Second event for already-paid invoice is idempotent (no double save)
        body_p2, sig_p2 = _make_signed("evt_paid_2")
        res_p2 = webhook_fn(body_p2, sig_p2)
        assert res_p2["already_paid"] is True
        assert inv.save.call_count == 1
        assert m_wh_create.call_count == 4

        # 5. Void invoice is never overwritten
        void_inv = _make_fake_invoice(inv_id=42, status=billing_models.Invoice.STATUS_VOID, tenant_uuid=tenant_uuid)
        mock_inv_qs.filter.return_value.first.return_value = void_inv
        body_v, sig_v = _make_signed("evt_void")
        res_v = webhook_fn(body_v, sig_v)
        assert res_v["status"] == "ignored_unmatched"
        assert void_inv.status == billing_models.Invoice.STATUS_VOID

    # 6. Exact event_id replay returns ignored_duplicate
    mock_wh_dup = MagicMock()
    mock_wh_dup.exists.return_value = True
    with patch("pilot.subscriptions.StripeWebhookEvent.objects.filter", return_value=mock_wh_dup):
        res_dup = webhook_fn(body_p, sig_p)
    assert res_dup["status"] == "ignored_duplicate"


# ---------------------------------------------------------------------------
# 3. Server-backed BrandWorkspace shared links
# ---------------------------------------------------------------------------


def test_workspace_share_links_list_masks_tokens_and_revokes():
    now = datetime.now(tz=dt_timezone.utc)
    tenant = SimpleNamespace(id=5, uuid=str(uuid4()), name="Glow Brand")
    raw_secret = "wsl_super_secret_raw_token_value_1234567890"
    active_link = SimpleNamespace(
        id=11,
        uuid=uuid4(),
        tenant=tenant,
        token=raw_secret,
        resource_type=WorkspaceSharedLink.RESOURCE_VISIT,
        canonical_visit=SimpleNamespace(store_label="Total Wine #101", visit_date=date(2026, 11, 20)),
        report_params={},
        created_by=SimpleNamespace(first_name="Jane", last_name="Doe", email="jane@brand.com"),
        created_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=29),
        revoked_at=None,
        get_resource_type_display=lambda: "Canonical Visit Recap",
    )
    expired_link = SimpleNamespace(
        id=12,
        uuid=uuid4(),
        tenant=tenant,
        token="wsl_expired_token_999999999999",
        resource_type=WorkspaceSharedLink.RESOURCE_BUYER_REPORT,
        canonical_visit=None,
        report_params={"label": "Q4 Buyer Deck"},
        created_by=None,
        created_at=now - timedelta(days=40),
        expires_at=now - timedelta(days=10),
        revoked_at=None,
        get_resource_type_display=lambda: "Weekly Buyer Store Report",
    )
    brand_access = SimpleNamespace(
        can_view_brand_consolidated=True,
        is_brand_admin=True,
        can_edit_brand_ops=True,
    )
    provider_access = SimpleNamespace(
        can_view_brand_consolidated=False,
        is_brand_admin=False,
        can_edit_brand_ops=False,
    )

    rf = RequestFactory()
    # 401 unauthenticated
    with patch("tenants.brand_kit_studio._authenticated_user", return_value=None):
        resp = asyncio.run(
            pilot_views.workspace_share_links_view(rf.get(f"/api/pilot/workspace-share-links?tenantUuid={tenant.uuid}"))
        )
    assert resp.status_code == 401

    # 403 outside provider
    with (
        patch("tenants.brand_kit_studio._authenticated_user", return_value=_client_user()),
        patch("pilot.views._resolve_share_link_tenant", return_value=tenant),
        patch("pilot.permissions.resolve_workspace_access", return_value=provider_access),
    ):
        resp = asyncio.run(
            pilot_views.workspace_share_links_view(rf.get(f"/api/pilot/workspace-share-links?tenantUuid={tenant.uuid}"))
        )
    assert resp.status_code == 403

    # 200 brand member sees masked previews, NEVER raw tokens
    mock_qs = MagicMock()
    mock_qs.filter.return_value.order_by.return_value.__getitem__.return_value = [active_link, expired_link]
    with (
        patch("tenants.brand_kit_studio._authenticated_user", return_value=_client_user()),
        patch("pilot.views._resolve_share_link_tenant", return_value=tenant),
        patch("pilot.permissions.resolve_workspace_access", return_value=brand_access),
        patch("pilot.views.WorkspaceSharedLink.objects.select_related", return_value=mock_qs),
    ):
        resp = asyncio.run(
            pilot_views.workspace_share_links_view(rf.get(f"/api/pilot/workspace-share-links?tenantUuid={tenant.uuid}"))
        )
    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert raw_secret not in resp.content.decode("utf-8")
    assert body["links"][0]["status"] == "active"
    assert body["links"][0]["tokenPreview"] == "wsl_supe…7890"
    assert body["links"][0]["label"] == "Total Wine #101 (2026-11-20)"
    assert body["links"][1]["status"] == "expired"
    assert body["links"][1]["label"] == "Q4 Buyer Deck"

    # Revoke endpoint calls revoke_workspace_shared_link and returns revoked status
    revoked_copy = SimpleNamespace(**{**active_link.__dict__, "revoked_at": now})
    mock_revoke_qs = MagicMock()
    mock_revoke_qs.filter.return_value.first.side_effect = [active_link, revoked_copy]
    with (
        patch("tenants.brand_kit_studio._authenticated_user", return_value=_client_user()),
        patch("pilot.views.WorkspaceSharedLink.objects.select_related", return_value=mock_revoke_qs),
        patch("pilot.permissions.resolve_workspace_access", return_value=brand_access),
        patch("pilot.workspaces.revoke_workspace_shared_link", return_value=revoked_copy) as m_rev,
    ):
        resp_rev = asyncio.run(
            pilot_views.revoke_workspace_share_link_view(rf.post("/api/pilot/workspace-share-links/11/revoke"), "11")
        )
    assert resp_rev.status_code == 200
    assert json.loads(resp_rev.content)["link"]["status"] == "revoked"
    m_rev.assert_called_once_with(brand_access, token=raw_secret)


# ---------------------------------------------------------------------------
# 4. Unified BA Reliability Scorecard + SQL compilation checks
# ---------------------------------------------------------------------------


def test_unified_ba_reliability_sql_compilation():
    cutoff = datetime(2026, 9, 1, tzinfo=dt_timezone.utc)
    now = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)
    queries = [
        AmbassadorEvent.objects.filter(
            is_approved=True,
            event__start_time__gte=cutoff,
            event__start_time__lt=now,
            event__tenant_id=1,
        )
        .values("ambassador_id")
        .annotate(completed_count=Count("id")),
        Attendance.objects.filter(
            event_id__in=[1, 2],
            ambassador_id__in=[10],
            source__name__in=("clock_in", "clock_out"),
        ).values_list("event_id", "ambassador_id", "source__name", "clock_time"),
        CustomRecap.objects.filter(
            event_id__in=[1, 2],
            ambassador_id__in=[10],
            archived_at__isnull=True,
        ).values_list("event_id", "ambassador_id", "created_at"),
        OpenShift.objects.filter(
            event__tenant_id=1,
            released_by_id__in=[5],
            created_at__gte=cutoff,
        )
        .values("released_by_id")
        .annotate(c=Count("id")),
        RecapFlag.objects.filter(
            custom_recap__ambassador_id__in=[10],
            resolved_at__isnull=True,
        )
        .filter(Q(created_at__gte=cutoff) | Q(custom_recap__event__start_time__gte=cutoff))
        .values("custom_recap__ambassador_id")
        .annotate(c=Count("id")),
        AmbassadorRating.objects.filter(ambassador_id__in=[10])
        .values("ambassador_id")
        .annotate(avg_score=Avg("score"), cnt=Count("id")),
        WorkspaceSharedLink.objects.select_related("canonical_visit", "created_by")
        .filter(tenant_id=1)
        .order_by("-created_at", "-id"),
    ]
    for qs in queries:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()


def test_unified_ba_reliability_scorecard_computation_and_endpoint():
    now = datetime(2026, 12, 1, 18, 0, tzinfo=dt_timezone.utc)
    st1 = now - timedelta(days=5)
    et1 = st1 + timedelta(hours=4)
    st2 = now - timedelta(days=2)
    et2 = st2 + timedelta(hours=4)

    # Mock chained querysets cleanly
    ae_qs = MagicMock()
    ae_qs.filter.return_value = ae_qs
    ae_qs.values.return_value.annotate.return_value.order_by.return_value.__getitem__.return_value = [
        {"ambassador_id": 10, "completed_count": 2},
    ]
    ae_qs.values_list.return_value = [
        (100, 10, st1, et1),
        (101, 10, st2, et2),
    ]

    amb_qs = MagicMock()
    amb_qs.values_list.return_value = [
        (10, 50, "Maya", "Lin", "maya@example.com", 4),
    ]

    att_qs = MagicMock()
    att_qs.values_list.return_value.order_by.return_value = [
        # Event 100: clocked in 5m after start (on-time!), clocked out
        (100, 10, "clock_in", st1 + timedelta(minutes=5)),
        (100, 10, "clock_out", et1),
        # Event 101: clocked in 20m after start (late!), missing clock_out -> 1 check-in flag
        (101, 10, "clock_in", st2 + timedelta(minutes=20)),
    ]

    cr_qs = MagicMock()
    cr_qs.filter.return_value = cr_qs
    cr_qs.values_list.return_value.order_by.return_value = [
        # Event 100: recap filed 2h after end (on-time!)
        (100, 10, et1 + timedelta(hours=2)),
        # Event 101: recap filed 48h after end (late!)
        (101, 10, et2 + timedelta(hours=48)),
    ]

    os_qs = MagicMock()
    os_qs.filter.return_value = os_qs
    os_qs.values.return_value.annotate.side_effect = [
        [{"released_by_id": 50, "c": 1}],  # drops
        [{"claimed_by_id": 50, "c": 1}],   # claims
    ]

    rf_qs = MagicMock()
    rf_qs.filter.return_value = rf_qs
    rf_qs.values.return_value.annotate.return_value = [
        {"custom_recap__ambassador_id": 10, "c": 2},
    ]

    rat_qs = MagicMock()
    rat_qs.filter.return_value = rat_qs
    rat_qs.values.return_value.annotate.return_value = [
        {"ambassador_id": 10, "avg_score": 4.75, "cnt": 4},
    ]

    with (
        patch.object(AmbassadorEvent.objects, "filter", return_value=ae_qs),
        patch.object(Ambassador.objects, "filter", return_value=amb_qs),
        patch.object(Attendance.objects, "filter", return_value=att_qs),
        patch.object(CustomRecap.objects, "filter", return_value=cr_qs),
        patch.object(OpenShift.objects, "all", return_value=os_qs),
        patch.object(RecapFlag.objects, "filter", return_value=rf_qs),
        patch.object(AmbassadorRating.objects, "filter", return_value=rat_qs),
    ):
        rows = reliability.build_unified_ba_reliability_scorecard(days=90, limit=50, now=now)

    assert len(rows) == 1
    r = rows[0]
    assert r["name"] == "Maya Lin"
    assert r["completedShifts"] == 2
    assert r["clockedInShifts"] == 2
    assert r["showUpPct"] == 100.0
    assert r["onTimePct"] == 50.0
    assert r["recapsFiled"] == 2
    assert r["recapOnTimePct"] == 50.0
    assert r["drops"] == 1
    assert r["claims"] == 1
    assert r["openRecapFlags"] == 2
    assert r["missingClockOuts"] == 1
    assert r["flags"] == 3
    assert r["avgRating"] == 4.75
    assert r["ratingCount"] == 4
    assert r["reliabilityScore"] == 75  # (2 + 1) / (2 + 1 + 1) = 75%
    assert r["label"] == "Reliable"

    # Admin REST endpoint auth + success
    rf = RequestFactory()
    with patch("utils.admin_ops_views._authenticated_user", return_value=None):
        assert asyncio.run(admin_ops_views.admin_ba_reliability_view(rf.get("/api/admin/ba-reliability"))).status_code == 401
    with (
        patch("utils.admin_ops_views._authenticated_user", return_value=_client_user()),
        patch("utils.admin_ops_views.user_grants_ignite_admin", return_value=False),
    ):
        assert asyncio.run(admin_ops_views.admin_ba_reliability_view(rf.get("/api/admin/ba-reliability"))).status_code == 403
    with (
        patch("utils.admin_ops_views._authenticated_user", return_value=_admin_user()),
        patch("utils.admin_ops_views.user_grants_ignite_admin", return_value=True),
        patch("ambassadors.reliability.build_unified_ba_reliability_scorecard", return_value=rows),
    ):
        ok_resp = asyncio.run(admin_ops_views.admin_ba_reliability_view(rf.get("/api/admin/ba-reliability?days=30")))
    assert ok_resp.status_code == 200
    assert json.loads(ok_resp.content)["count"] == 1


# ---------------------------------------------------------------------------
# 5. Wave 46 batch_jobs helpers expanded to 4 AI callers
# ---------------------------------------------------------------------------


def _batch_jsonl_line(custom_id: str, content_obj: dict) -> bytes:
    return (
        json.dumps(
            {
                "custom_id": custom_id,
                "response": {
                    "status_code": 200,
                    "body": {
                        "model": "gpt-6.1-terra",
                        "choices": [{"message": {"content": json.dumps(content_obj)}}],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 15},
                    },
                },
            }
        ).encode("utf-8")
        + b"\n"
    )


def test_receipt_reader_batch_helpers_roundtrip():
    reqs = receipt_reader.build_receipt_batch_requests(
        [{"file_id": 101, "image_bytes": b"fakejpeg", "brand_hint": "Acme Tonic"}],
        model="gpt-6.1-terra",
    )
    assert len(reqs) == 1
    assert reqs[0]["custom_id"] == f"receipt:101:v{receipt_reader.READER_VERSION}"
    assert reqs[0]["url"] == "/v1/chat/completions"

    jsonl = _batch_jsonl_line(
        reqs[0]["custom_id"],
        {
            "isReceipt": True,
            "totalLegible": True,
            "total": "24.50",
            "merchant": "Total Wine",
            "storeNumber": "903",
            "date": "2026-11-20",
            "lines": [{"amount": "24.50", "kind": "charge"}],
            "address": "123 Main St",
            "city": "Austin",
            "state": "TX",
            "ticketNumber": "778899",
            "register": "2",
            "time": "14:05",
            "items": [{"name": "Acme Tonic 4pk", "qty": "1", "unitPrice": "22.50", "amount": "22.50", "isBrandProduct": True}],
            "subtotal": "22.50",
            "fees": "0.00",
            "tax": "2.00",
            "cardLast4": "4242",
            "confidence": 0.95,
            "receiptCount": 1,
        },
    )
    records = batch_jobs.parse_overnight_json_batch_output(jsonl)
    out = receipt_reader.apply_receipt_batch_results(records, apply=False)
    assert out["dry_run"] is True
    assert out["read"] == 1
    assert out["persisted"] == 0
    assert out["readings"][0]["total"] == Decimal("24.50")


def test_consumer_mentions_batch_helpers_roundtrip():
    comments = [
        cm_tagging.Comment(recap="C1", kind=cm_tagging.KIND_GENERAL, text="Loved the taste, way better than Red Bull!"),
    ]
    themes = [{"key": "taste", "label": "Great taste", "polarity": "praise"}]
    reqs = cm_tagging.build_consumer_mentions_batch_requests(
        [
            {
                "tenant_id": 7,
                "batch_index": 0,
                "comments": comments,
                "themes": themes,
                "brand": "Spark Soda",
                "product_names": ["Citrus Burst"],
            }
        ],
        model="gpt-6.1-terra",
    )
    cid = reqs[0]["custom_id"]
    assert cid == "cm:7:0"
    jsonl = _batch_jsonl_line(
        cid,
        {
            "comments": [
                {
                    "comment": 1,
                    "themes": ["taste"],
                    "other": [],
                    "brands": [
                        {"as_written": "Red Bull", "name": "Red Bull"},
                        {"as_written": "Hallucinated Brand", "name": "Hallucinated Brand"},
                    ],
                }
            ]
        },
    )
    records = batch_jobs.parse_overnight_json_batch_output(jsonl)
    out = cm_tagging.apply_consumer_mentions_batch_results(
        records,
        context_by_custom_id={
            cid: {
                "tenant_id": 7,
                "recap_keys": ["C1"],
                "comments": comments,
                "themes": themes,
                "brand": "Spark Soda",
                "product_names": ["Citrus Burst"],
            }
        },
        apply=False,
    )
    assert out["tagged"] == 1
    assert out["results"][cid]["C1"]["brands"] == [{"key": "redbull", "name": "Red Bull"}]


def test_comment_insights_batch_helpers_roundtrip():
    comments = [
        comment_insights.Comment(recap="C1", kind="general", text="I prefer Spark Soda over White Claw."),
        comment_insights.Comment(recap="C2", kind="general", text="Loved Mango Lime!"),
    ]
    reqs = comment_insights.build_comment_insights_batch_requests(
        [
            {
                "tenant_id": 7,
                "kind": comment_insights.KIND_COMPETITORS,
                "digest": "abcdef01234567890000",
                "comments": comments,
                "brand": "Spark Soda",
                "products": [(1, "Mango Lime")],
            },
            {
                "tenant_id": 7,
                "kind": comment_insights.KIND_PRODUCT_FEELING,
                "digest": "fedcba98765432100000",
                "comments": comments,
                "brand": "Spark Soda",
                "products": [(1, "Mango Lime")],
            },
        ],
        model="gpt-6.1-terra",
    )
    cid_comp, cid_feel = reqs[0]["custom_id"], reqs[1]["custom_id"]
    jsonl = _batch_jsonl_line(
        cid_comp,
        {"mentions": [{"comment": 1, "brand": "White Claw", "name": "White Claw", "stance": "prefers_ours"}]},
    ) + _batch_jsonl_line(
        cid_feel,
        {"mentions": [{"comment": 2, "product": 1, "feeling": "positive"}]},
    )
    records = batch_jobs.parse_overnight_json_batch_output(jsonl)
    out = comment_insights.apply_comment_insights_batch_results(
        records,
        context_by_custom_id={
            cid_comp: {
                "tenant_id": 7,
                "kind": comment_insights.KIND_COMPETITORS,
                "digest": "abcdef01234567890000",
                "comments": comments,
                "brand": "Spark Soda",
                "products": [(1, "Mango Lime")],
            },
            cid_feel: {
                "tenant_id": 7,
                "kind": comment_insights.KIND_PRODUCT_FEELING,
                "digest": "fedcba98765432100000",
                "comments": comments,
                "brand": "Spark Soda",
                "products": [(1, "Mango Lime")],
            },
        },
        apply=False,
    )
    assert out["dry_run"] is True and out["failed"] == 0
    assert out["results"][cid_comp]["brands"][0]["brand"] == "White Claw"
    assert out["results"][cid_feel] == [["C2", "Mango Lime", "positive"]]


def test_feedback_themes_batch_helpers_roundtrip():
    comments = [
        feedback_themes.Comment(recap="C1", kind="general", text="Crisp refreshing finish."),
        feedback_themes.Comment(recap="C2", kind="decline", text="Price felt a bit high."),
    ]
    reqs = feedback_themes.build_feedback_themes_batch_requests(
        [{"tenant_id": 7, "digest": "11223344556677889900", "comments": comments}],
        model="gpt-6.1-terra",
    )
    cid = reqs[0]["custom_id"]
    jsonl = _batch_jsonl_line(
        cid,
        {
            "themes": [
                {"section": "liked", "label": "Refreshing finish", "comments": [1], "quote": 1},
                {"section": "passed", "label": "Price concern", "comments": [2], "quote": 2},
            ],
            "sentences": [
                {"section": "liked", "text": "Crisp refreshing finish."},
                {"section": "passed", "text": "Price felt a bit high."},
            ],
        },
    )
    records = batch_jobs.parse_overnight_json_batch_output(jsonl)
    out = feedback_themes.apply_feedback_themes_batch_results(
        records,
        context_by_custom_id={cid: {"tenant_id": 7, "digest": "11223344556677889900", "comments": comments}},
        apply=False,
    )
    assert out["dry_run"] is True and out["failed"] == 0
    assert len(out["results"][cid]["themes"]) == 2
    assert len(out["results"][cid]["sentences"]) == 2
