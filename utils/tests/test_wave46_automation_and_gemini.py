"""Unit & SQL-compilation tests for Wave 46 Gemini lane, batch jobs, crons, buyer digest, and scoped portfolio."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from digest import cron_views
from photo_library import batch_tag
from pilot import buyer_digest, portfolio
from scripts import sync_cloud_scheduler
from utils import ai_telemetry, ai_text, batch_jobs, gemini_text

BASE_DIR = Path(__file__).resolve().parents[2]
CRON_SECRET = "wave46-test-cron-secret"


# ---------------------------------------------------------------------------
# 1. Opt-in Gemini credit lane (settings, isolation, schema, fallback)
# ---------------------------------------------------------------------------


def test_gemini_and_receipt_flags_default_off():
    assert settings.GEMINI_API_KEY == ""
    assert settings.GEMINI_MODEL == "gemini-2.5-flash"
    assert settings.GEMINI_MODEL_PRO == "gemini-2.5-pro"
    assert settings.AI_BATCH_VISION_PROVIDER == "openai"
    assert settings.AI_LONG_CONTEXT_PROVIDER == "openai"
    assert settings.AI_GEMINI_DAILY_CREDIT_USD == 0.0
    assert settings.RECEIPT_FLAGS_ENABLED is False
    assert gemini_text.should_use_gemini_for_batch_vision() is False
    assert gemini_text.should_use_gemini_for_long_context() is False


@override_settings(
    GEMINI_API_KEY="gm-test-key",
    AI_BATCH_VISION_PROVIDER="gemini",
    AI_LONG_CONTEXT_PROVIDER="auto",
    OPENAI_DAILY_SPEND_CAP_USD=10.0,
)
def test_gemini_text_and_json_keep_telemetry_separate_from_openai(monkeypatch):
    cache.clear()
    assert gemini_text.should_use_gemini_for_batch_vision() is True
    assert gemini_text.should_use_gemini_for_long_context() is True

    captured: list[tuple[str, dict, dict]] = []

    def _fake_post(url, payload, headers, timeout=30.0):
        captured.append((url, payload, headers))
        # Ensure API key stays in header, never leaked into URL query string.
        assert "gm-test-key" not in url
        assert headers["x-goog-api-key"] == "gm-test-key"
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": '{"summary": "Great lift", "count": 4}'}]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 200,
                "cachedContentTokenCount": 100,
            },
        }

    monkeypatch.setattr(ai_text, "_post_json", _fake_post)
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "count"],
        "properties": {
            "summary": {"type": "string"},
            "count": {"type": ["integer", "null"]},
        },
    }
    res = gemini_text.gemini_generate_json(
        "Be concise.",
        "Summarize recap.",
        schema=schema,
        images=[(b"\xff\xd8jpeg", "image/jpeg")],
    )
    assert res == {"summary": "Great lift", "count": 4}
    assert len(captured) == 1
    gen_cfg = captured[0][1]["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    assert "additionalProperties" not in gen_cfg["responseSchema"]
    assert gen_cfg["responseSchema"]["properties"]["count"]["nullable"] is True
    assert captured[0][1]["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/jpeg"

    # Separate Gemini telemetry bucket; OpenAI spend cap bucket untouched.
    g_snap = gemini_text.get_gemini_telemetry_snapshot(hours=24)
    assert g_snap["provider"] == "gemini"
    assert g_snap["calls"] == 1
    assert g_snap["inputTokens"] == 1000
    assert g_snap["outputTokens"] == 200
    assert g_snap["windowSpendUsd"] > 0

    o_snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
    assert o_snap["calls"] == 0
    assert o_snap["windowSpendUsd"] == 0.0


@override_settings(GEMINI_API_KEY="gm-test-key", AI_GEMINI_DAILY_CREDIT_USD=1.0)
def test_gemini_auto_fallback_on_429_empty_and_schema_mismatch(monkeypatch):
    cache.clear()
    schema = {
        "type": "object",
        "required": ["summary"],
        "properties": {"summary": {"type": "string"}},
    }

    # 1. HTTP 429 triggers fallback_fn
    monkeypatch.setattr(
        ai_text,
        "_post_json",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            ai_text.AiUnavailable("rate limited", status_code=429)
        ),
    )
    out = gemini_text.gemini_generate_json(
        "sys", "usr", schema=schema, fallback_fn=lambda: {"summary": "openai-fallback-429"}
    )
    assert out == {"summary": "openai-fallback-429"}

    # 2. Empty candidate text triggers fallback_fn
    monkeypatch.setattr(ai_text, "_post_json", lambda *_a, **_kw: {"candidates": []})
    out2 = gemini_text.gemini_generate_text(
        "sys", "usr", fallback_fn=lambda: "openai-fallback-empty"
    )
    assert out2 == "openai-fallback-empty"

    # 3. Missing required schema key triggers fallback_fn
    monkeypatch.setattr(
        ai_text,
        "_post_json",
        lambda *_a, **_kw: {"candidates": [{"content": {"parts": [{"text": '{"wrong": 1}'}]}}]},
    )
    out3 = gemini_text.gemini_generate_json(
        "sys", "usr", schema=schema, fallback_fn=lambda: {"summary": "openai-fallback-schema"}
    )
    assert out3 == {"summary": "openai-fallback-schema"}

    snap = gemini_text.get_gemini_telemetry_snapshot(hours=24)
    assert snap["fallbacks"] == 3
    assert snap["calls"] == 0


# ---------------------------------------------------------------------------
# 2. Shared overnight Batch API helper + photo_library cache wrappers
# ---------------------------------------------------------------------------


def test_batch_jobs_submit_cache_and_collect_roundtrip():
    cache.clear()
    reqs = [
        {
            "custom_id": "item-1",
            "method": "POST",
            "url": "/v1/chat/completions",
            "body": {"model": "gpt-6.1-terra", "messages": []},
        }
    ]
    dry = batch_jobs.submit_overnight_json_batch("receipt_reader", reqs, apply=False)
    assert dry["dry_run"] is True
    assert dry["status"] == "dry_run"
    assert dry["queued"] == 1
    assert dry["jsonl_bytes"] > 0
    assert batch_jobs.get_active_batch_id("receipt_reader") == ""

    with (
        patch("utils.batch_jobs.upload_batch_file", return_value="file-abc") as m_up,
        patch(
            "utils.batch_jobs.create_batch",
            return_value={"id": "batch-xyz", "status": "validating"},
        ) as m_cr,
    ):
        live = batch_jobs.submit_overnight_json_batch(
            "photo_library_tag", reqs, tenant_id=7, apply=True
        )
    assert live["batch_id"] == "batch-xyz"
    assert live["input_file_id"] == "file-abc"
    m_up.assert_called_once()
    m_cr.assert_called_once()
    assert batch_tag.get_cached_photo_tag_batch_id(tenant_id=7) == "batch-xyz"

    output_jsonl = (
        json.dumps(
            {
                "custom_id": "item-1",
                "response": {
                    "status_code": 200,
                    "body": {
                        "model": "gpt-6.1-terra",
                        "choices": [{"message": {"content": '{"total": 12.5}'}}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                    },
                },
            }
        )
        + "\n"
        + json.dumps({"custom_id": "item-2", "response": {"status_code": 500, "body": {}}})
        + "\n"
    ).encode("utf-8")

    with (
        patch(
            "utils.batch_jobs.get_batch",
            return_value={"status": "completed", "output_file_id": "file-out"},
        ),
        patch("utils.batch_jobs.download_file_content", return_value=output_jsonl),
    ):
        collected = batch_jobs.collect_overnight_json_batch(
            "photo_library_tag", tenant_id=7, apply=True
        )
    assert collected["status"] == "completed"
    assert len(collected["records"]) == 2
    assert collected["records"][0]["ok"] is True
    assert collected["records"][0]["parsed"] == {"total": 12.5}
    assert collected["records"][1]["ok"] is False
    # Cleared automatically on terminal status when apply=True
    assert batch_tag.get_cached_photo_tag_batch_id(tenant_id=7) == ""


# ---------------------------------------------------------------------------
# 3. Cron views: tag-recap-photos-batch, reconcile-wingspan-payroll, digest exceptions
# ---------------------------------------------------------------------------


@override_settings(INTERNAL_CRON_SECRET=CRON_SECRET)
def test_tag_recap_photos_batch_cron_submit_and_collect():
    cache.clear()
    rf = RequestFactory()
    view = cron_views.TagRecapPhotosBatchView.as_view()

    # Auth guard
    deny = view(rf.post("/internal/cron/tag-recap-photos-batch"))
    assert deny.status_code == 401

    # Invalid mode
    bad = view(
        rf.post(
            "/internal/cron/tag-recap-photos-batch?mode=bogus",
            HTTP_X_CRON_SECRET=CRON_SECRET,
        )
    )
    assert bad.status_code == 400

    # Submit live caches batch_id
    with patch(
        "photo_library.batch_tag.submit_photo_tag_batch",
        return_value={"dry_run": False, "batch_id": "batch-123", "status": "validating"},
    ) as m_sub:
        resp = view(
            rf.post(
                "/internal/cron/tag-recap-photos-batch?mode=submit&apply=true",
                HTTP_X_CRON_SECRET=CRON_SECRET,
            )
        )
    assert resp.status_code == 200
    assert isinstance(resp, HttpResponse)
    assert json.loads(resp.content)["batch_id"] == "batch-123"
    m_sub.assert_called_once()
    assert batch_jobs.get_active_batch_id("photo_library_tag") == "batch-123"

    # Collect reads cached batch_id and clears on completion
    with patch(
        "photo_library.batch_tag.collect_photo_tag_batch",
        return_value={"dry_run": False, "batch_id": "batch-123", "status": "completed", "tagged": 5},
    ) as m_col:
        resp2 = view(
            rf.post(
                "/internal/cron/tag-recap-photos-batch?mode=collect&apply=true",
                HTTP_X_CRON_SECRET=CRON_SECRET,
            )
        )
    assert resp2.status_code == 200
    assert isinstance(resp2, HttpResponse)
    assert json.loads(resp2.content)["tagged"] == 5
    m_col.assert_called_once_with("batch-123", apply=True)
    assert batch_jobs.get_active_batch_id("photo_library_tag") == ""


@override_settings(INTERNAL_CRON_SECRET=CRON_SECRET)
def test_reconcile_wingspan_payroll_cron_dry_run_and_ops_alert():
    rf = RequestFactory()
    view = cron_views.ReconcileWingspanPayrollView.as_view()

    async def _fake_reconcile_drift(_start, _end, dry_run=False):
        return {
            "success": True,
            "connected": True,
            "dry_run": dry_run,
            "checked_approvals": 2,
            "checked_payments": 2,
            "matched_count": 1,
            "updated_count": 0 if dry_run else 1,
            "unmatched_approvals": 1,
            "matches": [
                {
                    "ambassador_email": "ba@example.com",
                    "tenant_name": "Demo Brand",
                    "payment_id": "pay-1",
                    "amount": 102.50,
                    "expected_amount": 100.00,
                }
            ],
        }

    # Default dry_run=True (apply=false) MUST NOT send ops email
    with (
        patch("events.payroll.reconcile_wingspan_payroll_approvals", side_effect=_fake_reconcile_drift),
        patch("digest.cron_views._send_wingspan_reconcile_ops_alert") as m_alert,
    ):
        resp_dry = view(
            rf.post(
                "/internal/cron/reconcile-wingspan-payroll?start_date=2026-11-01&end_date=2026-11-30",
                HTTP_X_CRON_SECRET=CRON_SECRET,
            )
        )
    assert resp_dry.status_code == 200
    assert isinstance(resp_dry, HttpResponse)
    body_dry = json.loads(resp_dry.content)
    assert body_dry["apply"] is False
    assert body_dry["dry_run"] is True
    assert body_dry["ops_alert_sent"] is False
    m_alert.assert_not_called()

    # apply=true with unmatched/drift sends ops alert
    with (
        patch("events.payroll.reconcile_wingspan_payroll_approvals", side_effect=_fake_reconcile_drift),
        patch("digest.cron_views._send_wingspan_reconcile_ops_alert", return_value=True) as m_alert,
    ):
        resp_live = view(
            rf.post(
                "/internal/cron/reconcile-wingspan-payroll?apply=true&start_date=2026-11-01&end_date=2026-11-30",
                HTTP_X_CRON_SECRET=CRON_SECRET,
            )
        )
    assert resp_live.status_code == 200
    assert isinstance(resp_live, HttpResponse)
    body_live = json.loads(resp_live.content)
    assert body_live["apply"] is True
    assert body_live["amount_drift_count"] == 1
    assert body_live["ops_alert_sent"] is True
    m_alert.assert_called_once()


def test_format_exceptions_block_and_workflow_yaml_and_optional_scheduler():
    block = cron_views._format_exceptions_block(
        {
            "hours_check_high": 3,
            "receipt_flags": {"enabled": True, "open_total": 4, "high": 1, "medium": 2, "low": 1},
            "overdue_ar": {
                "over_15d_count": 2,
                "over_15d_total": "500.00",
                "over_30d_count": 1,
                "over_30d_total": "250.00",
                "over_60d_count": 0,
                "over_60d_total": "0.00",
            },
            "pos_missing_baseline": 7,
        }
    )
    assert "Yesterday's exceptions:" in block
    assert "Hours check HIGH flags (unreviewed): 3" in block
    assert "Open receipt flags: 4" in block
    assert ">15d=2 ($500.00)" in block
    assert "missing baseline_units: 7" in block

    # Workflow file exists, has valid structure, and is manual dispatch only
    wf_path = BASE_DIR / ".github" / "workflows" / "send-overdue-invoice-reminders.yml"
    assert wf_path.exists()
    wf_text = wf_path.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in wf_text
    assert "\n  schedule:" not in wf_text
    assert "INTERNAL_CRON_SECRET" in wf_text
    assert "X-Cron-Secret" in wf_text
    assert "/internal/cron/send-overdue-invoice-reminders" in wf_text
    assert "default: \"true\"" in wf_text

    # Optional Cloud Scheduler jobs stay dry-run-safe and do not alter SCHEDULED_JOBS count
    assert len(sync_cloud_scheduler.SCHEDULED_JOBS) == 48
    opt_by_id = {j.job_id: j for j in sync_cloud_scheduler.OPTIONAL_SCHEDULED_JOBS}
    assert "tag-recap-photos-batch-submit" in opt_by_id
    assert "tag-recap-photos-batch-collect" in opt_by_id
    assert "reconcile-wingspan-payroll" in opt_by_id
    for spec in sync_cloud_scheduler.OPTIONAL_SCHEDULED_JOBS:
        assert dict(spec.query_params).get("apply") == "false"

    # Routes registered in digest/cron_views.py
    reg = cron_views._registered_views()
    assert "tag-recap-photos-batch" in reg
    assert "reconcile-wingspan-payroll" in reg
    assert reg["send-admin-digest"] is cron_views.SendAdminDigestWithExceptionsView


# ---------------------------------------------------------------------------
# 4. Buyer digest bridge (approved weekly summary excerpt + /buyer-report link)
# ---------------------------------------------------------------------------


@override_settings(CLIENT_FRONTEND_URL="https://client.igniteproductions.co")
def test_buyer_digest_bridge_excerpt_and_deep_link():
    html_in = '<div style="font-family:Arial"><p>Report table</p></div>'
    url = buyer_digest._buyer_report_url()
    assert url == "https://client.igniteproductions.co/buyer-report"

    out = buyer_digest._inject_summary_bridge_html(
        html_in,
        "Strong weekend demos drove 38% conversion across Austin stores.",
        url,
    )
    assert "Weekly summary highlight" in out
    assert "Strong weekend demos drove 38% conversion" in out
    assert 'href="https://client.igniteproductions.co/buyer-report"' in out

    # Long narrative truncates cleanly without breaking HTML escaping
    fake_row = SimpleNamespace(
        edited_body="Great momentum <script>alert(1)</script> " + ("word " * 120),
        body="",
    )
    with (
        patch("tenants.models.TenantWeeklySummary.objects") as mock_qs,
        patch("recaps.client_text.person_check", return_value=lambda text: False),
    ):
        in_window = mock_qs.filter.return_value.order_by.return_value.filter.return_value
        in_window.__getitem__.return_value = [fake_row]
        excerpt = buyer_digest._approved_weekly_summary_excerpt(
            SimpleNamespace(id=1), date(2026, 11, 1), date(2026, 11, 7), max_chars=80
        )
    assert len(excerpt) <= 82
    assert excerpt.endswith("…")
    escaped_html = buyer_digest._inject_summary_bridge_html(html_in, excerpt, url)
    assert "<script>" not in escaped_html
    assert "&lt;script&gt;" in escaped_html

    # Fail-open when DB query raises
    with patch("tenants.models.TenantWeeklySummary.objects") as mock_qs:
        mock_qs.filter.side_effect = RuntimeError("db down")
        assert (
            buyer_digest._approved_weekly_summary_excerpt(
                SimpleNamespace(id=1), date(2026, 11, 1), date(2026, 11, 7)
            )
            == ""
        )


# ---------------------------------------------------------------------------
# 5. Scoped agency portfolio & staff-only margin/AR SQL compilation checks
# ---------------------------------------------------------------------------


def test_provider_portfolio_scopes_and_staff_margin_guard_and_sql():
    anon = SimpleNamespace(is_authenticated=False)
    assert portfolio.accessible_provider_portfolio_scopes(anon) == []
    assert portfolio.build_provider_scoped_portfolio(anon)["can_access_portfolio"] is False
    assert portfolio.build_staff_margin_ar_summary(anon)["allowed"] is False

    client_user = SimpleNamespace(
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug="client"),
    )
    assert portfolio.build_staff_margin_ar_summary(client_user)["allowed"] is False

    # Confirm ORM queries for CanonicalVisit, Invoice, PayrollApproval, RecapFlag, RetailerSalesRow compile cleanly
    from billing.models import Invoice
    from events.models import PayrollApproval
    from pilot.models import CanonicalVisit, RetailerSalesRow
    from recaps.models import RecapFlag

    for qs in (
        CanonicalVisit.objects.filter(
            tenant_id=1,
            primary_provider_id=9,
            exclude_from_aggregates=False,
            visit_date__gte=date(2026, 11, 1),
            visit_date__lte=date(2026, 11, 30),
        ),
        Invoice.objects.filter(
            deleted_at__isnull=True,
            status=Invoice.STATUS_SENT,
            due_date__lt=date(2026, 11, 1),
        ),
        PayrollApproval.objects.filter(
            period_start__lte=date(2026, 11, 30),
            period_end__gte=date(2026, 11, 1),
        ),
        RecapFlag.objects.filter(resolved_at__isnull=True),
        RetailerSalesRow.objects.filter(
            sales_import__is_active_version=True,
            baseline_units__isnull=True,
        ),
    ):
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()

    # Verify provider-scoped portfolio excludes internal budgets/spend keys
    t1 = SimpleNamespace(id=101, uuid="00000000-0000-0000-0000-000000000101", name="Brand A")
    with (
        patch(
            "pilot.portfolio.accessible_provider_portfolio_scopes",
            return_value=[(t1, 77)],
        ),
        patch("pilot.portfolio.CanonicalVisit.objects") as mock_cv,
    ):
        mock_cv.filter.return_value.values.return_value.annotate.return_value = [
            {"tenant_id": 101, "primary_provider_id": 77, "status": "completed", "cnt": 3},
            {"tenant_id": 101, "primary_provider_id": 77, "status": "scheduled", "cnt": 2},
        ]
        res = portfolio.build_provider_scoped_portfolio(
            client_user,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
        )
    assert res["can_access_portfolio"] is True
    assert res["scope"] == "provider_only"
    assert res["total_visits"] == 5
    assert res["completed_visits"] == 3
    row = res["brands"][0]
    assert "budget_target" not in row
    assert "pacing_pct" not in row
    assert "spend_amount" not in row
    assert Decimal(str(row["completed_visits"])) == Decimal("3")
