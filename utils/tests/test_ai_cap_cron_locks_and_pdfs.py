"""Comprehensive unit tests for Backend Worker 2 hardening:
1. Central AI daily spend circuit breaker in `utils/ai_text.py`
2. 7 offline/batch OpenAI callers switched to `service_tier="flex"`
3. `recaps/recap_quality.py` transient-error anti-poisoning, IntegrityError race
   handling (single AI call), and unused `custom_field_value` prefetch removal
4. Cloud Scheduler sync (`sync_cloud_scheduler.py`), `check_cron_health.py`
   thresholds, Cloud Run `--timeout=900`, `refresh-product-knowledge`
   `action=refresh_all` bounded batch, and `cron_advisory_lock`
5. Bulk `ReceiptReading` prefetch in `recaps/receipt_reader.py`, advisory locks
   on `photo_library/tagging.py` & `billing/email_service.py` (with batch limit +
   tenant recipient memo), and DB-backed `WorkspaceAuditLog` dedupe in
   `pilot/lifecycle.py`
6. Tight per-IP / per-scope rate limits on public receipt upload & WeasyPrint PDF
   views plus 10-minute PDF response caching on `billing/views.py` and
   `recaps/report_views.py`
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError
from django.test import RequestFactory, override_settings

from billing import email_service as billing_email_service
from billing import views as billing_views
from billing.tokens import make_invoice_token
from digest import cron_views
from digest.management.commands.check_cron_health import EXPECTED_MAX_HOURS
from events import recap_store_geocoder, retailer_aliases
from photo_library import cron as photo_cron
from photo_library import tagging as photo_tagging
from pilot import lifecycle as pilot_lifecycle
from pilot.models import WorkspaceAuditLog
from product_knowledge import cron as pk_cron
from recaps import (
    recap_ai,
    recap_location,
    recap_quality,
    receipt_reader,
    report_views,
    retailer_proposals,
    store_automap,
)
from recaps.report_tokens import make_report_token
from receipts import views as receipts_views
from receipts.tokens import make_event_receipt_token
from scripts import sync_cloud_scheduler
from utils import ai_text

BASE_DIR = Path(__file__).resolve().parents[2]


def _chat_reply(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


# ===========================================================================
# 1. Central AI daily spend circuit breaker (utils/ai_text.py)
# ===========================================================================


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_ai_spend_cap_blocks_all_primary_helpers_before_network_call():
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ok"],
        "properties": {"ok": {"type": "boolean"}},
    }
    with (
        patch("utils.ai_telemetry.is_daily_spend_cap_exceeded", return_value=True),
        patch("utils.ai_text._post_json") as mock_post,
        patch("utils.ai_text._http_session") as mock_sess,
    ):
        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_summary("sys", "usr")

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_json("sys", "usr", schema=schema)

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_vision_json(
                "sys",
                "usr",
                image_bytes=b"\xff\xd8\xff",
                content_type="image/jpeg",
                schema=schema,
            )

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_structured_answer("sys", "usr")

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.chat_with_tools(
                [{"role": "user", "content": "hi"}], [], lambda _n, _a: ("{}", True)
            )

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.embed_texts(["hello"])

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_responses_json("sys", "usr", schema=schema)

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_multi_vision_json(
                "sys", "usr", images=[(b"\xff\xd8\xff", "image/jpeg")], schema=schema
            )

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_document_json(
                "sys", "usr", file_bytes=b"%PDF-1.4", schema=schema
            )

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.extract_pdf_text_responses(b"%PDF-1.4")

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.generate_speech_audio("hello world")

        with pytest.raises(ai_text.AiUnavailable, match="Daily AI spend cap exceeded"):
            ai_text.create_realtime_client_secret(instructions="be helpful")

        mock_post.assert_not_called()
        mock_sess.assert_not_called()


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_ai_spend_cap_bypass_flag_and_db_error_fail_open():
    # bypass_cap=True succeeds even when daily spend cap is exceeded.
    with (
        patch("utils.ai_telemetry.is_daily_spend_cap_exceeded", return_value=True),
        patch("utils.ai_text._post_json", return_value=_chat_reply("bypassed")) as mock_post,
    ):
        out = ai_text.generate_summary("sys", "usr", bypass_cap=True)
        assert out == "bypassed"
        assert mock_post.call_count == 1

    # DatabaseError inside is_daily_spend_cap_exceeded fails open cleanly.
    with (
        patch(
            "utils.ai_telemetry.is_daily_spend_cap_exceeded",
            side_effect=DatabaseError("no such table: abuse_usagebucket"),
        ),
        patch("utils.ai_text._post_json", return_value=_chat_reply('{"ok": true}')) as mock_post2,
    ):
        parsed = ai_text.generate_json("sys", "usr", schema={"type": "object"})
        assert parsed == {"ok": True}
        assert mock_post2.call_count == 1


# ===========================================================================
# 2. 7 offline/batch callers use service_tier="flex"
# ===========================================================================


def test_all_seven_batch_openai_callers_pass_flex_service_tier():
    # 1. recaps/recap_quality.py
    with patch(
        "utils.ai_text.generate_json",
        return_value={"low_quality": False, "reason": ""},
    ) as mock_gj:
        definitive, flag = recap_quality._evaluate_ai_feedback(["Detailed consumer reaction."])
        assert definitive is True and flag is None
        assert mock_gj.call_args.kwargs.get("service_tier") == "flex"

    # 2. recaps/retailer_proposals.py
    ev_evidence = retailer_proposals.Evidence(
        items=[("event_name", "Demo at Kroger #412")], address="100 Main St"
    )
    with patch(
        "utils.ai_text.generate_json",
        return_value={"retailer": "Kroger", "confidence": "medium", "reason": "Named Kroger."},
    ) as mock_gj:
        sugg = retailer_proposals.ai_suggestion(ev_evidence, [(1, "Kroger")])
        assert sugg is not None and sugg.name == "Kroger"
        assert mock_gj.call_args.kwargs.get("service_tier") == "flex"

    # 3. events/retailer_aliases.py
    from collections import Counter

    info = retailer_aliases.NameInfo(
        key="whole foods", spellings=Counter({"Whole Foods": 3}), records=3
    )
    with patch("utils.ai_text.generate_json", return_value={"groups": []}) as mock_gj:
        assert retailer_aliases.ai_groups([info], ["Whole Foods Market"]) == []
        assert mock_gj.call_args.kwargs.get("service_tier") == "flex"

    # 4. recaps/recap_location.py
    with patch("utils.ai_text.generate_json", return_value={"recaps": []}) as mock_gj:
        assert recap_location.ask_ai([(1, ["Kroger #12 Houston TX"])]) == {}
        assert mock_gj.call_args.kwargs.get("service_tier") == "flex"

    # 5. recaps/store_automap.py (interactive — omits flex tier)
    catalog = [{"uuid": "u1", "name": "H-E-B", "kind": "chain", "address": "", "isNational": False}]
    with patch("utils.ai_text.generate_json", return_value={"matches": []}) as mock_gj:
        assert store_automap.ai_enrich("HEB #4", "100 Congress Ave", catalog) == []
        assert mock_gj.call_args.kwargs.get("service_tier") is None

    # 6. recaps/recap_ai.py
    fake_facts = SimpleNamespace(exists=True, tenant_id=1)
    with (
        patch.object(recap_ai, "_load_review_facts", return_value=fake_facts),
        patch.object(recap_ai, "_live_flags", return_value=[]),
        patch.object(recap_ai, "_load_extract", return_value={}),
        patch.object(recap_ai, "_load_summary_row", return_value=None),
        patch.object(recap_ai, "_rules_what_happened", return_value="Rules summary."),
        patch.object(recap_ai, "_fact_sheet", return_value="Store: Whole Foods. Sold: 10."),
        patch.object(recap_ai, "_api_key_configured", return_value=True),
        patch.object(
            recap_ai,
            "_run_holistic_visual_qa_and_moderation",
            return_value=([], [], ""),
        ),
        patch.object(recap_ai, "_save_summary"),
        patch.object(
            recap_ai,
            "generate_json",
            return_value={"what_happened": "Solid demo.", "follow_up_question": ""},
        ) as mock_gj,
    ):
        recap_ai._compose_summary(123, is_custom=True, generate=True)
        assert mock_gj.call_args.kwargs.get("service_tier") is None

    # 7. events/recap_store_geocoder.py
    ctx = recap_store_geocoder.StoreContext(
        retailer_name="Whole Foods",
        event_name="Whole Foods Austin",
        recap_name="",
        request_name="",
        raw_address="525 N Lamar Blvd, Austin, TX",
        city_or_location="Austin",
        state_code="TX",
        state_name="Texas",
        street_candidate="525 N Lamar Blvd",
        custom_location_fields=(),
        digest="test-digest",
        has_place_signal=True,
    )
    with patch.object(
        recap_store_geocoder,
        "generate_json",
        return_value={
            "is_physical_store": True,
            "store_name": "Whole Foods Market",
            "city": "Austin",
            "state": "TX",
            "places_query": "Whole Foods Market 525 N Lamar Blvd Austin TX",
        },
    ) as mock_gj:
        norm = recap_store_geocoder._normalize_query_with_openai(ctx)
        assert norm["is_physical_store"] is True
        assert mock_gj.call_args.kwargs.get("service_tier") == "flex"


# ===========================================================================
# 3. recap_quality.py: anti-poisoning, IntegrityError race, unused prefetch
# ===========================================================================


def test_recap_quality_transient_errors_never_poison_snapshot_and_race_reuses_winner():
    facts = recap_quality._RecapFacts()
    facts.exists = True
    facts.feedback_texts = ["Great demo feedback"]

    # Case A: generate_json raises AiUnavailable (e.g. spend cap or timeout) -> NO create!
    snap_mgr = MagicMock()
    snap_mgr.filter.return_value.first.return_value = None
    with (
        patch("recaps.models.RecapQualitySnapshot.objects", snap_mgr),
        patch(
            "utils.ai_text.generate_json",
            side_effect=ai_text.AiUnavailable("Daily AI spend cap exceeded"),
        ),
    ):
        assert recap_quality._maybe_ai_flag(55, True, facts) is None
        snap_mgr.create.assert_not_called()

    # Case B: generate_json returns None (transient HTTP/parse failure) -> NO create!
    snap_mgr.reset_mock()
    snap_mgr.filter.return_value.first.return_value = None
    with (
        patch("recaps.models.RecapQualitySnapshot.objects", snap_mgr),
        patch("utils.ai_text.generate_json", return_value=None),
    ):
        assert recap_quality._maybe_ai_flag(55, True, facts) is None
        snap_mgr.create.assert_not_called()

    # Case C: Definitive clean verdict (low_quality=False) -> DOES persist low_quality=False!
    snap_mgr.reset_mock()
    snap_mgr.filter.return_value.first.return_value = None
    with (
        patch("recaps.models.RecapQualitySnapshot.objects", snap_mgr),
        patch(
            "utils.ai_text.generate_json",
            return_value={"low_quality": False, "reason": "Substantive feedback"},
        ),
    ):
        assert recap_quality._maybe_ai_flag(55, True, facts) is None
        snap_mgr.create.assert_called_once_with(
            recap_id=55, is_custom=True, low_quality=False, label=""
        )

    # Case D: IntegrityError race on insert -> returns winning row WITHOUT a 2nd AI call!
    snap_mgr.reset_mock()
    winner_row = SimpleNamespace(
        low_quality=True, label="Feedback looks thin or low-effort: generic"
    )
    snap_mgr.filter.return_value.first.side_effect = [None, winner_row]
    snap_mgr.create.side_effect = IntegrityError("duplicate key")
    with (
        patch("recaps.models.RecapQualitySnapshot.objects", snap_mgr),
        patch(
            "utils.ai_text.generate_json",
            return_value={"low_quality": False, "reason": ""},
        ) as mock_gj,
    ):
        flag = recap_quality._maybe_ai_flag(55, True, facts)
        assert flag is not None
        assert flag["code"] == "low_feedback_quality"
        assert "generic" in flag["label"]
        mock_gj.assert_called_once()


def test_recap_quality_custom_load_omits_unused_custom_field_value_prefetch():
    mock_qs = MagicMock()
    mock_qs.prefetch_related.return_value.first.return_value = None
    with patch("recaps.models.CustomRecap.objects.filter", return_value=mock_qs):
        recap_quality._load_facts(999, is_custom=True)
    mock_qs.prefetch_related.assert_called_once_with("custom_recap_files")


# ===========================================================================
# 4. Cloud Scheduler, check_cron_health, Cloud Run timeout & advisory locks
# ===========================================================================


def test_cloud_scheduler_check_cron_health_and_cloud_run_timeout():
    by_id = {spec.job_id: spec for spec in sync_cloud_scheduler.SCHEDULED_JOBS}
    assert len(sync_cloud_scheduler.SCHEDULED_JOBS) == 53

    # 3 newly shipped crons registered in both Cloud Scheduler and check_cron_health
    for slug in (
        "send-overdue-invoice-reminders",
        "generate-faq-proposals",
        "check-pilot-lifecycle",
    ):
        assert slug in by_id
        assert by_id[slug].slug == slug
        assert slug in EXPECTED_MAX_HOURS

    assert EXPECTED_MAX_HOURS["send-overdue-invoice-reminders"] >= 72
    assert EXPECTED_MAX_HOURS["check-pilot-lifecycle"] == 30
    assert EXPECTED_MAX_HOURS["generate-faq-proposals"] == 8 * 24

    # refresh-product-knowledge uses action=refresh_all (never action=list)
    rpk_params = dict(by_id["refresh-product-knowledge"].query_params)
    assert rpk_params["action"] == "refresh_all"
    assert int(rpk_params.get("limit", "5")) >= 1

    # sales-assist includes both due-soon and quarterly renewals schedules
    due = by_id["sales-assist-renewals-due"]
    assert due.slug == "sales-assist"
    assert dict(due.query_params) == {
        "action": "renewals",
        "mode": "due",
        "apply": "true",
    }
    qtr = by_id["sales-assist-renewals-quarterly"]
    assert qtr.slug == "sales-assist"
    assert qtr.schedule == "37 15 3 1,4,7,10 *"
    assert dict(qtr.query_params) == {
        "action": "renewals",
        "mode": "quarterly",
        "apply": "true",
    }

    # Cloud Run deploy workflow specifies --timeout=900
    deploy_yml = (BASE_DIR / ".github" / "workflows" / "deploy-cloud-run.yml").read_text()
    assert "--timeout=900" in deploy_yml


def test_cron_advisory_lock_sqlite_fail_open_and_postgres_acquire_unlock():
    # On local sqlite default backend -> fails open cleanly (yields True).
    with cron_views.cron_advisory_lock("test-sqlite-job") as acquired:
        assert acquired is True

    # Simulate PostgreSQL where lock is acquired -> unlocks in finally.
    executed: list[tuple[str, list]] = []

    class _PgCursor:
        def __init__(self, acquire_result: bool):
            self.acquire_result = acquire_result

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            executed.append((sql, list(params)))

        def fetchone(self):
            return (self.acquire_result,)

    fake_pg = SimpleNamespace(
        vendor="postgresql",
        ensure_connection=lambda: None,
        cursor=lambda: _PgCursor(True),
    )
    with patch("django.db.connection", fake_pg):
        with cron_views.cron_advisory_lock("read-recap-receipts") as acquired:
            assert acquired is True
    assert len(executed) == 2
    assert "pg_try_advisory_lock" in executed[0][0]
    assert "pg_advisory_unlock" in executed[1][0]
    assert executed[0][1] == ["spark:cron:read-recap-receipts"]
    assert executed[1][1] == ["spark:cron:read-recap-receipts"]

    # Simulate PostgreSQL where lock is already held -> yields False, never unlocks.
    executed.clear()
    fake_pg_busy = SimpleNamespace(
        vendor="postgresql",
        ensure_connection=lambda: None,
        cursor=lambda: _PgCursor(False),
    )
    with patch("django.db.connection", fake_pg_busy):
        with cron_views.cron_advisory_lock("read-recap-receipts") as acquired:
            assert acquired is False
    assert len(executed) == 1
    assert "pg_try_advisory_lock" in executed[0][0]


@override_settings(INTERNAL_CRON_SECRET="lock-test-secret")
def test_cron_views_return_200_skipped_locked_when_lock_held():
    from contextlib import contextmanager

    @contextmanager
    def _locked(_name: str):
        yield False

    rf = RequestFactory()
    hdrs = {"HTTP_X_CRON_SECRET": "lock-test-secret"}

    with (
        patch("digest.cron_views.cron_advisory_lock", _locked),
        patch("photo_library.cron.cron_advisory_lock", _locked),
        patch("product_knowledge.cron.cron_advisory_lock", _locked),
    ):
        for view_cls, url in (
            (cron_views.ReadRecapReceiptsView, "/internal/cron/read-recap-receipts"),
            (photo_cron.TagRecapPhotosView, "/internal/cron/tag-recap-photos"),
            (
                cron_views.SendOverdueInvoiceRemindersView,
                "/internal/cron/send-overdue-invoice-reminders",
            ),
            (cron_views.GenerateFaqProposalsView, "/internal/cron/generate-faq-proposals"),
            (cron_views.CheckPilotLifecycleView, "/internal/cron/check-pilot-lifecycle"),
            (
                pk_cron.RefreshProductKnowledgeView,
                "/internal/cron/refresh-product-knowledge?action=refresh_all",
            ),
        ):
            view_fn = view_cls.as_view()
            req = rf.post(url, **hdrs)
            resp = view_fn(req)
            if inspect.iscoroutine(resp):
                resp = asyncio.run(resp)
            assert resp.status_code == 200, url
            assert json.loads(resp.content) == {"ok": True, "skipped": "locked"}


@override_settings(INTERNAL_CRON_SECRET="rpk-secret")
def test_refresh_product_knowledge_action_refresh_all_orders_oldest_and_bounds_batch():
    rf = RequestFactory()
    t_old = datetime(2026, 11, 1, tzinfo=dt_tz.utc)
    t_new = datetime(2026, 12, 8, tzinfo=dt_tz.utc)

    # Candidate tenants: 10 (recently refreshed), 20 (never refreshed), 30 (old refresh), 40 (never)
    mock_tenant_qs = MagicMock()
    mock_tenant_qs.exclude.return_value.values_list.return_value = [10, 20, 30, 40]
    mock_kr_qs = MagicMock()
    mock_kr_qs.values.return_value.annotate.return_value = [
        {"tenant_id": 10, "last_started": t_new},
        {"tenant_id": 30, "last_started": t_old},
    ]

    called_tenants: list[str] = []

    def _fake_cmd(name, *args, **_kwargs):
        assert name == "refresh_product_knowledge"
        idx = args.index("--tenant")
        called_tenants.append(args[idx + 1])

    with (
        patch("product_knowledge.refresh.tenants_to_refresh", return_value=[10, 20, 30, 40]),
        patch("tenants.models.Tenant.objects.filter", return_value=mock_tenant_qs),
        patch(
            "product_knowledge.models.KnowledgeRefresh.objects.filter",
            return_value=mock_kr_qs,
        ),
        patch("product_knowledge.cron.call_command", side_effect=_fake_cmd),
    ):
        resp = pk_cron.RefreshProductKnowledgeView.as_view()(
            rf.post(
                "/internal/cron/refresh-product-knowledge?action=refresh_all&limit=3",
                HTTP_X_CRON_SECRET="rpk-secret",
            )
        )
    assert resp.status_code == 200
    body = json.loads(resp.content)
    assert body["ok"] is True
    assert body["action"] == "refresh_all"
    # Never-refreshed (20, 40) first, then oldest refreshed (30); 10 is excluded by limit=3.
    assert called_tenants == ["20", "40", "30"]


# ===========================================================================
# 5. Bulk ReceiptReading prefetch, tagging/billing locks, pilot DB dedupe
# ===========================================================================


def test_receipt_reader_bulk_prefetches_prior_readings_and_honors_advisory_lock():
    from contextlib import contextmanager

    @contextmanager
    def _locked(_name: str):
        yield False

    with (
        patch("digest.cron_views.cron_advisory_lock", _locked),
        patch.object(receipt_reader, "pending_receipt_files") as mock_pending,
    ):
        res = receipt_reader.read_pending_receipts(dry_run=False)
        assert res["locked"] is True
        mock_pending.assert_not_called()

    # Verify bulk ReceiptReading prefetch (1 filter(custom_recap_file_id__in=...) call, 0 per-file .first())
    rf1 = SimpleNamespace(id=101, url="recaps/r1.jpg", custom_recap_id=1, custom_recap=SimpleNamespace(tenant_id=7))
    rf2 = SimpleNamespace(id=102, url="recaps/r2.jpg", custom_recap_id=2, custom_recap=SimpleNamespace(tenant_id=7))
    pending_qs = MagicMock()
    pending_qs.__getitem__.return_value = [rf1, rf2]
    pending_qs.count.return_value = 0

    reading_mgr = MagicMock()
    reading_mgr.filter.return_value.only.return_value = [
        SimpleNamespace(id=1, custom_recap_file_id=101, attempts=2),
    ]
    reading_mgr.update_or_create.return_value = (SimpleNamespace(id=99), True)

    with (
        patch.object(receipt_reader, "pending_receipt_files", return_value=pending_qs),
        patch.object(receipt_reader, "daily_cap", return_value=100),
        patch.object(receipt_reader, "model_calls_today", return_value=0),
        patch.object(receipt_reader, "brand_hint_for_tenant", return_value=("Acme", {"acme"})),
        patch("recaps.models.ReceiptReading.objects", reading_mgr),
        patch("utils.gcs.extract_blob_name_from_url", side_effect=lambda u: u),
        patch("utils.gcs.download_blob_bytes", return_value=b"\xff\xd8\xff" + b"0" * 50),
        patch("recaps.pdf.downscale_image_bytes", side_effect=lambda b, **_kw: b),
        patch.object(receipt_reader, "image_dhash", return_value="abcd"),
        patch.object(
            receipt_reader,
            "read_receipt_image",
            return_value={"status": "read", "total": Decimal("10.00"), "merchant": "HEB"},
        ),
        patch("pilot.finance.sync_auto_match_after_ocr"),
        patch("recaps.receipt_audit.stage_crew_purchase_adjustments_from_reading"),
    ):
        report = receipt_reader.read_pending_receipts(dry_run=False, limit=10)

    assert report["read"] == 2
    reading_mgr.filter.assert_called_once_with(custom_recap_file_id__in=[101, 102])
    # First file had prior attempts=2 -> updated with attempts=3; second had none -> attempts=1.
    attempts_saved = [
        c.kwargs["defaults"]["attempts"]
        for c in reading_mgr.update_or_create.call_args_list
    ]
    assert attempts_saved == [3, 1]


def test_photo_tagging_and_billing_overdue_honor_lock_limit_and_recipient_cache():
    from contextlib import contextmanager

    @contextmanager
    def _locked(_name: str):
        yield False

    with (
        patch("digest.cron_views.cron_advisory_lock", _locked),
        patch.object(photo_tagging, "pending_files") as mock_pf,
    ):
        rep = photo_tagging.tag_pending_photos(dry_run=False)
        assert rep["stopped"] == "locked"
        assert rep["locked"] is True
        mock_pf.assert_not_called()

    with (
        patch("digest.cron_views.cron_advisory_lock", _locked),
        patch("billing.email_service.models.Invoice.objects.filter") as mock_inv_filter,
    ):
        b_rep = billing_email_service.send_overdue_invoice_reminders(dry_run=False)
        assert b_rep["locked"] is True
        mock_inv_filter.assert_not_called()

    # Billing overdue reminders caches resolve_invoice_recipient_emails per tenant_id & caps batch
    cache.clear()
    tenant = SimpleNamespace(id=55, name="Acme")
    invs = [
        SimpleNamespace(
            id=i,
            uuid=f"00000000-0000-0000-0000-0000000000{i:02d}",
            tenant_id=55,
            tenant=tenant,
            number=f"INV-{i}",
            currency="USD",
            total=Decimal("100.00"),
            due_date=date(2026, 11, 1),
        )
        for i in range(1, 6)
    ]

    qs_mock = MagicMock()
    qs_mock.filter.return_value = qs_mock
    qs_mock.exclude.return_value = qs_mock
    qs_mock.select_related.return_value = qs_mock
    qs_mock.order_by.return_value = qs_mock
    qs_mock.__getitem__.side_effect = lambda s: invs[s]

    with (
        patch("billing.email_service.models.Invoice.objects", qs_mock),
        patch(
            "billing.email_service.resolve_invoice_recipient_emails",
            return_value=["ap@acme.test"],
        ) as mock_recip,
        patch(
            "billing.email_service._is_overdue_reminder_throttled",
            return_value=False,
        ),
    ):
        dry = billing_email_service.send_overdue_invoice_reminders(
            dry_run=True, today=date(2026, 12, 9), limit=3
        )
    assert dry["checked"] == 3
    assert mock_recip.call_count == 1  # resolved ONCE for tenant 55 across 3 invoices!


def test_pilot_lifecycle_db_backed_throttle_compiles_sql_and_survives_cache_clear():
    cache.clear()
    now = datetime(2026, 12, 9, 15, 0, tzinfo=dt_tz.utc)
    cutoff = now - timedelta(days=6)

    # Verify the WorkspaceAuditLog ORM filter compiles cleanly on default backend
    qs = WorkspaceAuditLog.objects.filter(
        tenant_id=42,
        category=pilot_lifecycle.LIFECYCLE_AUDIT_CATEGORY,
        action=pilot_lifecycle._throttle_audit_action("onboarding", "stalled_48h"),
        target_type="Tenant",
        target_id="42",
        created_at__gte=cutoff,
    )
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "pilot_workspaceauditlog" in sql.lower()

    # Simulate DB-backed dedupe surviving cache.clear() (Cloud Run scale-to-zero)
    stored: list[dict] = []
    audit_mock = MagicMock()
    audit_mock.objects.filter.return_value.exists.side_effect = lambda: len(stored) > 0
    audit_mock.objects.create.side_effect = lambda **kw: stored.append(kw)

    with patch("pilot.models.WorkspaceAuditLog", audit_mock):
        assert pilot_lifecycle._try_acquire_throttle("onboarding", 42, "stalled_48h", now=now) is True
        assert len(stored) == 1
        # Clear ephemeral LocMemCache (simulating cold restart) -> DB still blocks!
        cache.clear()
        assert pilot_lifecycle._try_acquire_throttle("onboarding", 42, "stalled_48h", now=now) is False
        assert len(stored) == 1

    # When DB is unavailable, falls back to cache cleanly without raising.
    cache.clear()
    failing_audit = MagicMock()
    failing_audit.objects.filter.side_effect = DatabaseError("db down")
    with patch("pilot.models.WorkspaceAuditLog", failing_audit):
        assert pilot_lifecycle._try_acquire_throttle("pilot_expiry", 99, "pilot_7d", now=now) is True
        assert pilot_lifecycle._try_acquire_throttle("pilot_expiry", 99, "pilot_7d", now=now) is False


# ===========================================================================
# 6. Public Receipt Submit & Public WeasyPrint PDF Rate Limits + Caching
# ===========================================================================


def test_public_receipt_submit_and_campaign_submit_enforce_rate_limits():
    cache.clear()
    rf = RequestFactory()
    token = make_event_receipt_token(77)
    png_b64 = base64.b64encode(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
            "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
    ).decode("ascii")
    payload = json.dumps({"image": png_b64, "contentType": "image/png"})
    fake_event = SimpleNamespace(id=77, tenant_id=3, tenant=SimpleNamespace(id=3, name="Acme"))

    with (
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=True,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            PUBLIC_RECEIPT_SUBMIT_IP_PER_MINUTE=2,
            PUBLIC_RECEIPT_SUBMIT_IP_PER_HOUR=10,
            PUBLIC_RECEIPT_SUBMIT_SCOPE_PER_MINUTE=20,
            PUBLIC_RECEIPT_SUBMIT_SCOPE_PER_HOUR=50,
        ),
        patch("receipts.views._load_event_or_404", return_value=fake_event),
        patch("receipts.views.upload_bytes"),
        patch("receipts.views.precheck.run_upload_precheck", return_value={}),
        patch(
            "receipts.views.models.ConsumerReceipt.objects.create",
            return_value=SimpleNamespace(id=1),
        ),
        patch("receipts.notifications.notify_receipt_submitted"),
    ):
        for _ in range(2):
            req = rf.post(
                f"/api/public/receipts/{token}/submit",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR="203.0.113.10",
            )
            resp = asyncio.run(receipts_views.public_receipt_submit_view(req, token))
            assert resp.status_code == 200

        req_blocked = rf.post(
            f"/api/public/receipts/{token}/submit",
            data=payload,
            content_type="application/json",
            REMOTE_ADDR="203.0.113.10",
        )
        resp_429 = asyncio.run(
            receipts_views.public_receipt_submit_view(req_blocked, token)
        )
        assert resp_429.status_code == 429
        assert int(resp_429["Retry-After"]) >= 1

    # Campaign submit enforces per-campaign limit even across distinct IPs
    cache.clear()
    fake_campaign = SimpleNamespace(
        id=9,
        slug="summer-rebate",
        tenant_id=3,
        tenant=SimpleNamespace(id=3, name="Acme"),
        is_active=True,
        budget_cap=None,
    )
    with (
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=True,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            PUBLIC_RECEIPT_SUBMIT_IP_PER_MINUTE=10,
            PUBLIC_RECEIPT_SUBMIT_IP_PER_HOUR=40,
            PUBLIC_RECEIPT_SUBMIT_SCOPE_PER_MINUTE=2,
            PUBLIC_RECEIPT_SUBMIT_SCOPE_PER_HOUR=10,
        ),
        patch("receipts.views._load_campaign_or_404", return_value=fake_campaign),
        patch("receipts.views._campaign_budget_exhausted", return_value=False),
        patch("receipts.views.upload_bytes"),
        patch("receipts.views.precheck.run_upload_precheck", return_value={}),
        patch(
            "receipts.views.models.ConsumerReceipt.objects.create",
            return_value=SimpleNamespace(id=2),
        ),
        patch("receipts.notifications.notify_receipt_submitted"),
    ):
        for idx in range(2):
            req = rf.post(
                "/api/public/campaigns/summer-rebate/submit",
                data=payload,
                content_type="application/json",
                REMOTE_ADDR=f"203.0.113.{20 + idx}",
            )
            assert (
                asyncio.run(
                    receipts_views.public_campaign_submit_view(req, "summer-rebate")
                ).status_code
                == 200
            )

        req_blocked = rf.post(
            "/api/public/campaigns/summer-rebate/submit",
            data=payload,
            content_type="application/json",
            REMOTE_ADDR="203.0.113.99",
        )
        resp_429 = asyncio.run(
            receipts_views.public_campaign_submit_view(req_blocked, "summer-rebate")
        )
        assert resp_429.status_code == 429
        assert int(resp_429["Retry-After"]) >= 1


def test_public_invoice_and_report_pdf_views_cache_and_rate_limit():
    cache.clear()
    rf = RequestFactory()

    # 1. Public invoice PDF: caches bytes across repeated GETs, busts on updated_at, and enforces 429
    inv_token = make_invoice_token(501)
    inv_obj = SimpleNamespace(
        id=501,
        uuid="00000000-0000-0000-0000-000000000501",
        number="INV-00501",
        status="sent",
        total=Decimal("250.00"),
        updated_at=datetime(2026, 12, 9, 10, 0, tzinfo=dt_tz.utc),
        line_items=SimpleNamespace(all=lambda: []),
    )
    with (
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=True,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            PUBLIC_PDF_IP_PER_MINUTE=3,
            PUBLIC_PDF_IP_PER_HOUR=20,
        ),
        patch("billing.views._load_invoice_or_404", return_value=inv_obj),
        patch("billing.views.generate_invoice_pdf", return_value=b"%PDF-1.7-INV") as mock_pdf,
    ):
        r1 = asyncio.run(
            billing_views.public_invoice_pdf_view(
                rf.get(f"/api/public/invoice/{inv_token}/pdf", REMOTE_ADDR="198.51.100.1"),
                inv_token,
            )
        )
        r2 = asyncio.run(
            billing_views.public_invoice_pdf_view(
                rf.get(f"/api/public/invoice/{inv_token}/pdf", REMOTE_ADDR="198.51.100.1"),
                inv_token,
            )
        )
        assert r1.status_code == 200 and r1.content == b"%PDF-1.7-INV"
        assert r1["X-PDF-Cache"] == "MISS"
        assert r2.status_code == 200 and r2.content == b"%PDF-1.7-INV"
        assert r2["X-PDF-Cache"] == "HIT"
        assert mock_pdf.call_count == 1

        # Mutation bumps updated_at -> cache bust triggers fresh render
        inv_obj.updated_at = datetime(2026, 12, 9, 10, 5, tzinfo=dt_tz.utc)
        r3 = asyncio.run(
            billing_views.public_invoice_pdf_view(
                rf.get(f"/api/public/invoice/{inv_token}/pdf", REMOTE_ADDR="198.51.100.1"),
                inv_token,
            )
        )
        assert r3.status_code == 200 and r3["X-PDF-Cache"] == "MISS"
        assert mock_pdf.call_count == 2

        # 4th request within 1 minute hits 429 with Retry-After
        r4 = asyncio.run(
            billing_views.public_invoice_pdf_view(
                rf.get(f"/api/public/invoice/{inv_token}/pdf", REMOTE_ADDR="198.51.100.1"),
                inv_token,
            )
        )
        assert r4.status_code == 429
        assert int(r4["Retry-After"]) >= 1

    # 2. Public campaign report PDF: caches bytes across repeated GETs, busts on updated_at, and enforces 429
    cache.clear()
    rep_token = make_report_token(601)
    req_obj = SimpleNamespace(
        id=601,
        uuid="00000000-0000-0000-0000-000000000601",
        updated_at=datetime(2026, 12, 9, 11, 0, tzinfo=dt_tz.utc),
    )
    with (
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=True,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            PUBLIC_PDF_IP_PER_MINUTE=3,
            PUBLIC_PDF_IP_PER_HOUR=20,
        ),
        patch("recaps.report_views.report_service.get_report_request", return_value=req_obj),
        patch(
            "recaps.report_views.generate_campaign_report_pdf",
            return_value=b"%PDF-1.7-REP",
        ) as mock_rep_pdf,
    ):
        p1 = asyncio.run(
            report_views.public_report_pdf_view(
                rf.get(f"/api/public/report/{rep_token}/pdf", REMOTE_ADDR="198.51.100.2"),
                rep_token,
            )
        )
        p2 = asyncio.run(
            report_views.public_report_pdf_view(
                rf.get(f"/api/public/report/{rep_token}/pdf", REMOTE_ADDR="198.51.100.2"),
                rep_token,
            )
        )
        assert p1.status_code == 200 and p1.content == b"%PDF-1.7-REP"
        assert p1["X-PDF-Cache"] == "MISS"
        assert p2.status_code == 200 and p2.content == b"%PDF-1.7-REP"
        assert p2["X-PDF-Cache"] == "HIT"
        assert mock_rep_pdf.call_count == 1

        req_obj.updated_at = datetime(2026, 12, 9, 11, 5, tzinfo=dt_tz.utc)
        p3 = asyncio.run(
            report_views.public_report_pdf_view(
                rf.get(f"/api/public/report/{rep_token}/pdf", REMOTE_ADDR="198.51.100.2"),
                rep_token,
            )
        )
        assert p3.status_code == 200 and p3["X-PDF-Cache"] == "MISS"
        assert mock_rep_pdf.call_count == 2

        p4 = asyncio.run(
            report_views.public_report_pdf_view(
                rf.get(f"/api/public/report/{rep_token}/pdf", REMOTE_ADDR="198.51.100.2"),
                rep_token,
            )
        )
        assert p4.status_code == 429
        assert int(p4["Retry-After"]) >= 1
