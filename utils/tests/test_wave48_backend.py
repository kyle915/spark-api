"""Unit tests for Wave 48 Track 1 (batched RecapFlag lookup, cross-tenant sanitization,
staff-only operational flags, async REST wrappers, and CI/deploy workflow hardening)."""

from __future__ import annotations

import hashlib
import inspect
import json
from datetime import date, datetime, timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import RequestFactory

from pilot import finance as pilot_finance
from pilot import views as pilot_views
from pilot.models import CanonicalVisit, FinanceException
from recaps.models import RecapFlag
from utils import admin_ops_views, ops_triage_views

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_visit(vid: int, event_id: int | None, label: str = "FreshMart #1") -> SimpleNamespace:
    return SimpleNamespace(
        id=vid,
        event_id=event_id,
        status=CanonicalVisit.STATUS_NEEDS_REVIEW,
        primary_provider_id=None,
        store_label=label,
        visit_date=date(2026, 12, 1),
    )


def _mock_empty_queryset(items=()):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.exclude.return_value = qs
    qs.select_related.return_value = qs
    qs.prefetch_related.return_value = qs
    qs.order_by.return_value = qs
    qs.values_list.return_value = []
    qs.iterator.return_value = iter(())
    qs.__iter__.return_value = iter(items)
    qs.__getitem__.return_value = list(items)
    return qs


def test_evaluate_finance_exceptions_batches_recap_flags_and_sanitizes_cross_tenant():
    tenant: Any = SimpleNamespace(id=101, name="Brand A")
    v1 = _make_visit(1, 501, "Store 1")
    v2 = _make_visit(2, 502, "Store 2")
    v3 = _make_visit(3, None, "Store 3")

    cross_flag = SimpleNamespace(
        id=9001,
        custom_recap=SimpleNamespace(event_id=501),
        explanation="Same receipt as one on the Secret Rival Brand Event recap (Rival Liquor #777).",
        details={
            "fileId": 33,
            "otherFileId": 88,
            "otherRecap": {
                "tenantId": 999,
                "eventName": "Secret Rival Brand Event",
            },
        },
    )
    missing_meta_flag = SimpleNamespace(
        id=9002,
        custom_recap=SimpleNamespace(event_id=502),
        explanation="Same receipt as one on Unknown Tenant Event (Mystery Store #12).",
        details={},
    )
    same_tenant_flag = SimpleNamespace(
        id=9003,
        custom_recap=SimpleNamespace(event_id=502),
        explanation="Same receipt as one on the Brand A Weekend Tasting recap (Total Wine #102).",
        details={
            "fileId": 44,
            "otherRecap": {
                "tenantId": 101,
                "eventName": "Brand A Weekend Tasting",
            },
        },
    )

    recap_flag_qs = _mock_empty_queryset([cross_flag, missing_meta_flag, same_tenant_flag])
    created_payloads: list[dict] = []

    def _capture_create(**kwargs):
        created_payloads.append(kwargs)
        return SimpleNamespace(id=len(created_payloads), **kwargs)

    with (
        patch("pilot.finance.CanonicalVisit.objects.select_related", return_value=_mock_empty_queryset([v1, v2, v3])),
        patch("pilot.finance.CostEvidenceLink.objects.filter", return_value=_mock_empty_queryset()),
        patch("pilot.finance.ReceiptReading.objects.select_related", return_value=_mock_empty_queryset()),
        patch("pilot.finance.BrandCostLine.objects.select_related", return_value=_mock_empty_queryset()),
        patch("pilot.finance.BrandCostLine.objects.filter", return_value=_mock_empty_queryset()),
        patch("pilot.finance.InvoiceLineItem.objects.select_related", return_value=_mock_empty_queryset()),
        patch("pilot.finance.FinanceException.objects.filter", return_value=_mock_empty_queryset()),
        patch("pilot.finance.FinanceException.objects.create", side_effect=_capture_create),
        patch("pilot.finance._record_audit"),
        patch("pilot.finance._snapshot_exc", return_value={}),
        patch("pilot.finance.RecapFlag.objects.select_related", return_value=recap_flag_qs) as m_sel,
    ):
        getattr(pilot_finance.evaluate_finance_exceptions, "__wrapped__")(tenant)

    # Batched ONCE with event_id__in=[501, 502] — zero per-visit RecapFlag query loop!
    m_sel.assert_called_once_with("custom_recap")
    recap_flag_qs.filter.assert_called_once_with(
        tenant=tenant,
        kind=RecapFlag.KIND_DUPLICATE_RECEIPT,
        resolved_at__isnull=True,
        custom_recap__event_id__in=[501, 502],
    )

    by_key = {p["dedupe_key"]: p for p in created_payloads}
    assert set(by_key.keys()) == {
        "recap-dup-receipt:9001",
        "recap-dup-receipt:9002",
        "recap-dup-receipt:9003",
    }

    # Cross-tenant duplicate is strictly sanitized in explanation AND fingerprint!
    cross = by_key["recap-dup-receipt:9001"]
    assert cross["exception_type"] == FinanceException.TYPE_SUSPECTED_DUPLICATE
    assert cross["explanation"] == "Receipt matches another filed receipt."
    assert "Secret Rival" not in cross["explanation"]
    assert "Rival Liquor" not in cross["explanation"]
    assert cross["recap_file_id"] == 33
    expected_fp_cross = hashlib.sha256(
        json.dumps(
            {"flag_id": 9001, "explanation": "Receipt matches another filed receipt."},
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    assert cross["evidence_fingerprint"] == expected_fp_cross

    # Missing otherRecap.tenantId fails closed to sanitized explanation!
    missing = by_key["recap-dup-receipt:9002"]
    assert missing["explanation"] == "Receipt matches another filed receipt."
    assert "Unknown Tenant" not in missing["explanation"]

    # Same-tenant duplicate preserves detail and camelCase fileId!
    same = by_key["recap-dup-receipt:9003"]
    assert same["explanation"] == same_tenant_flag.explanation
    assert same["recap_file_id"] == 44


def test_list_operational_field_notices_hides_late_staff_filing_and_sanitizes_cross_tenant():
    created_at = datetime(2026, 12, 1, 12, 0, tzinfo=dt_timezone.utc)
    tenant = SimpleNamespace(id=101, name="Brand A")
    brand_access: Any = SimpleNamespace(
        tenant=tenant,
        can_view_brand_consolidated=True,
        is_ignite_admin=False,
    )
    staff_access: Any = SimpleNamespace(
        tenant=tenant,
        can_view_brand_consolidated=True,
        is_ignite_admin=True,
    )

    f_short = SimpleNamespace(
        id=1,
        kind=RecapFlag.KIND_SHORT_CLOCK,
        resolved_at=None,
        explanation="On the clock for 10 minutes.",
        details={},
        custom_recap_id=11,
        custom_recap=SimpleNamespace(event_id=501),
        created_at=created_at,
    )
    f_late = SimpleNamespace(
        id=2,
        kind=RecapFlag.KIND_LATE_STAFF_FILING,
        resolved_at=None,
        explanation="Filed 9 days late by staff.",
        details={},
        custom_recap_id=12,
        custom_recap=SimpleNamespace(event_id=501),
        created_at=created_at,
    )
    f_dup_photo_cross = SimpleNamespace(
        id=3,
        kind=RecapFlag.KIND_DUPLICATE_PHOTO,
        resolved_at=None,
        explanation="Photo is the same file as one on the Rival Brand Event recap.",
        details={"otherRecap": {"tenantId": 999, "eventName": "Rival Brand Event"}},
        custom_recap_id=13,
        custom_recap=SimpleNamespace(event_id=501),
        created_at=created_at,
    )
    f_dup_photo_within = SimpleNamespace(
        id=4,
        kind=RecapFlag.KIND_DUPLICATE_PHOTO,
        resolved_at=None,
        explanation="The same photo is attached 2 times in this recap.",
        details={"within": True, "fileIds": [1, 2]},
        custom_recap_id=14,
        custom_recap=SimpleNamespace(event_id=501),
        created_at=created_at,
    )
    f_store_cross = SimpleNamespace(
        id=5,
        kind=RecapFlag.KIND_STORE_MISMATCH,
        resolved_at=None,
        explanation="Ticket 55 printed at Rival Liquor #77 per the Rival Brand Event recap.",
        details={"otherRecap": {"tenantId": 999, "eventName": "Rival Brand Event"}},
        custom_recap_id=15,
        custom_recap=SimpleNamespace(event_id=501),
        created_at=created_at,
    )
    f_store_own = SimpleNamespace(
        id=6,
        kind=RecapFlag.KIND_STORE_MISMATCH,
        resolved_at=None,
        explanation="Receipt is from Total Wine #903; this event was at Total Wine #101.",
        details={"fileId": 55},
        custom_recap_id=16,
        custom_recap=SimpleNamespace(event_id=501),
        created_at=created_at,
    )

    brand_qs = _mock_empty_queryset([f_short, f_dup_photo_cross, f_dup_photo_within, f_store_cross, f_store_own])
    with patch("pilot.finance.RecapFlag.objects.select_related", return_value=brand_qs):
        brand_notices = pilot_finance.list_operational_field_notices(brand_access)

    brand_qs.exclude.assert_called_once_with(kind=RecapFlag.KIND_LATE_STAFF_FILING)
    by_id = {n["id"]: n for n in brand_notices}
    assert set(by_id.keys()) == {1, 3, 4, 5, 6}
    assert by_id[1]["detail"] == "On the clock for 10 minutes."
    assert by_id[3]["detail"] == "Photo matches another filed recap."
    assert "Rival Brand" not in by_id[3]["detail"]
    assert by_id[4]["detail"] == "The same photo is attached 2 times in this recap."
    assert by_id[5]["detail"] == "Receipt store does not match this event."
    assert "Rival" not in by_id[5]["detail"]
    assert by_id[6]["detail"] == "Receipt is from Total Wine #903; this event was at Total Wine #101."

    staff_qs = _mock_empty_queryset([f_short, f_late, f_dup_photo_cross, f_store_cross])
    with patch("pilot.finance.RecapFlag.objects.select_related", return_value=staff_qs):
        staff_notices = pilot_finance.list_operational_field_notices(staff_access)

    staff_qs.exclude.assert_not_called()
    staff_by_id = {n["id"]: n for n in staff_notices}
    assert 2 in staff_by_id
    assert staff_by_id[3]["detail"] == f_dup_photo_cross.explanation
    assert staff_by_id[5]["detail"] == f_store_cross.explanation


def test_converted_rest_views_are_async_and_return_expected_responses():
    async_views: list[Any] = [
        pilot_views.stripe_billing_webhook_view,
        pilot_views.public_pos_feed_drop_view,
        pilot_views.public_pos_feed_inbound_email_view,
        pilot_views.public_sandbox_brand_view,
        pilot_views.workspace_share_links_view,
        pilot_views.revoke_workspace_share_link_view,
        admin_ops_views.admin_workspace_preview_view,
        admin_ops_views.admin_field_markets_view,
        admin_ops_views.admin_system_ops_summary_view,
        admin_ops_views.admin_ba_reliability_view,
        ops_triage_views.admin_ops_triage_view,
    ]
    for fn in async_views:
        assert inspect.iscoroutinefunction(fn), f"{fn.__qualname__} must be async def"

    rf = RequestFactory()

    # Sandbox GET / 405
    r_ok = async_to_sync(pilot_views.public_sandbox_brand_view)(rf.get("/api/public/sandbox-brand"))
    assert r_ok.status_code == 200
    assert json.loads(r_ok.content)["brand"]["name"] == "Meadowlark Botanicals"
    r_405 = async_to_sync(pilot_views.public_sandbox_brand_view)(rf.post("/api/public/sandbox-brand"))
    assert r_405.status_code == 405

    # Stripe webhook error path
    with patch("pilot.views.process_stripe_webhook", side_effect=ValueError("bad sig")):
        r_stripe = async_to_sync(pilot_views.stripe_billing_webhook_view)(
            rf.post("/api/public/stripe-billing/webhook", data="{}", content_type="application/json")
        )
    assert r_stripe.status_code == 400
    assert json.loads(r_stripe.content)["error"] == "invalid_webhook"

    # Admin ops triage 401
    triage_view: Any = ops_triage_views.admin_ops_triage_view
    with patch("utils.ops_triage_views._authenticated_user", return_value=None):
        r_triage = async_to_sync(triage_view)(rf.get("/api/admin/ops-triage"))
    assert r_triage.status_code == 401
    assert "no-store" in r_triage["Cache-Control"]

    # Admin ops views 401
    admin_cases: tuple[tuple[Any, Any], ...] = (
        (admin_ops_views.admin_workspace_preview_view, rf.post("/api/admin/ops/workspace-preview")),
        (admin_ops_views.admin_field_markets_view, rf.get("/api/admin/ops/field-markets")),
        (admin_ops_views.admin_system_ops_summary_view, rf.get("/api/admin/ops/system-ops-summary")),
        (admin_ops_views.admin_ba_reliability_view, rf.get("/api/admin/ba-reliability")),
    )
    with patch("utils.admin_ops_views._authenticated_user", return_value=None):
        for view, req in admin_cases:
            r = async_to_sync(view)(req)
            assert r.status_code == 401

    # Share links 401
    with patch("tenants.brand_kit_studio._authenticated_user", return_value=None):
        r_list = async_to_sync(pilot_views.workspace_share_links_view)(
            rf.get("/api/pilot/workspace-share-links")
        )
        r_rev = async_to_sync(pilot_views.revoke_workspace_share_link_view)(
            rf.post("/api/pilot/workspace-share-links/1/revoke"), "1"
        )
    assert r_list.status_code == 401
    assert r_rev.status_code == 401

    # POS feed drop invalid token 403
    with patch("pilot.models.PosFeedConfig.objects.filter", return_value=SimpleNamespace(first=lambda: None)):
        r_drop = async_to_sync(pilot_views.public_pos_feed_drop_view)(
            rf.get("/api/public/pos-feed/bad"), "bad"
        )
    assert r_drop.status_code == 403


def test_workflows_enable_receipt_flags_and_harden_ci_timeouts():
    deploy_yml = (REPO_ROOT / ".github" / "workflows" / "deploy-cloud-run.yml").read_text(
        encoding="utf-8"
    )
    assert '"RECEIPT_FLAGS_ENABLED": "true"' in deploy_yml

    tests_yml = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    assert "timeout-minutes: 35" in tests_yml
    assert "timeout-minutes: 45" not in tests_yml
    assert 'PYTHONFAULTHANDLER: "1"' in tests_yml
    assert "timeout --signal=TERM --kill-after=30 1800 xargs uv run pytest" in tests_yml
    assert "--durations=25" in tests_yml
