"""Wave 15 security, public-surface hygiene, JWT fast-path, and async off-thread tests."""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import contextmanager
from datetime import datetime, timezone as dt_tz
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.test import RequestFactory, override_settings
import pytest
from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError, anon_user
from gqlauth.core.types_ import GQLAuthErrors

from academy import training_views
from ambassadors.views import ExtensionApprovalView
from billing import views as billing_views
from billing.pdf import InvoicePdfError
from billing.tokens import make_invoice_token
from digest import cron_views, rollup_cron_views
from digest.cron_core import mark_checked
from digest.urls import _heartbeat
from events import case_drop_proof
from events import views as event_views
from pilot import cron_views as pilot_cron_views
from recaps import bi_export_views, report_views, share_views
from recaps.recap_tokens import make_recap_token
from recaps.report_pdf import CampaignReportPdfError
from recaps.report_tokens import make_report_token
from receipts import views as receipts_views
from spark_mcp import transport as mcp_transport
from staffing import cron as staffing_cron
from tasks import views as task_views
from utils import jwt_middleware, media_views

_IS_SQLITE = connection.vendor == "sqlite"


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests(request):
    """Avoid forcing Postgres ArrayField migrations on SQLite for fast unit tests."""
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


# ===========================================================================
# 1. Case Drop Proof upload_bytes arg order + pre-read size guard
# ===========================================================================


def test_case_drop_upload_bytes_argument_order_and_pre_read_size_guard():
    rf = RequestFactory()
    token = case_drop_proof.make_case_drop_token(42)

    # 1) Oversized multipart upload MUST be rejected with 413 BEFORE .read() is called.
    class _ExplodingHugeFile:
        content_type = "image/jpeg"
        size = case_drop_proof._MAX_PHOTO_BYTES + 1024

        def read(self):
            raise AssertionError("photo_file.read() must not be called when size > limit")

    fake_req_obj = SimpleNamespace(
        content_type="multipart/form-data; boundary=abc",
        POST={"recipientName": "Sam", "note": "Huge"},
        FILES={"photo": _ExplodingHugeFile()},
    )
    extracted = case_drop_proof._extract_upload_from_request(fake_req_obj)
    assert isinstance(extracted, HttpResponse)
    assert extracted.status_code == 413
    assert json.loads(extracted.content)["error"] == "too_large"

    # 2) Oversized JSON base64 payload rejected before b64decode.
    huge_b64 = "A" * ((case_drop_proof._MAX_PHOTO_BYTES * 4) // 3 + 200)
    req_huge_json = SimpleNamespace(
        content_type="application/json",
        body=json.dumps({"imageBase64": huge_b64, "contentType": "image/jpeg"}).encode("utf-8"),
    )
    with patch("events.case_drop_proof.base64.b64decode", side_effect=AssertionError("must not decode")):
        extracted_json = case_drop_proof._extract_upload_from_request(req_huge_json)
    assert isinstance(extracted_json, HttpResponse)
    assert extracted_json.status_code == 413

    # 3) upload_bytes receives (blob_name: str, data: bytes, content_type=...)
    captured: list[tuple[object, object, str]] = []

    def _spy_upload(blob_name: str, data: bytes, content_type: str = "application/octet-stream"):
        assert isinstance(blob_name, str)
        assert isinstance(data, (bytes, bytearray))
        captured.append((blob_name, data, content_type))

    fake_seeding = SimpleNamespace(
        id=42,
        uuid="00000000-0000-0000-0000-000000000042",
        tenant_id=7,
        tenant=SimpleNamespace(name="Liquid Death"),
        notes="",
        status=None,
        reviewed=False,
        scheduling_status=None,
        retailer=None,
        retailer_id=None,
        retailer_name="Venice Market",
        name="Venice Case Drop",
        address="100 Main St",
        onsite_poc="Jamie",
        cases_to_be_shipped="2",
        date=None,
        request_product=SimpleNamespace(all=lambda: []),
        save=MagicMock(),
    )
    import base64

    small_b64 = base64.b64encode(b"\xff\xd8\xff\xe0tiny").decode("ascii")
    req_ok = rf.post(
        f"/api/public/case-drop/{token}/confirm",
        data=json.dumps({"imageBase64": small_b64, "contentType": "image/jpeg"}),
        content_type="application/json",
    )
    with (
        patch.object(case_drop_proof, "_load_seeding_request_or_404", return_value=fake_seeding),
        patch.object(case_drop_proof, "upload_bytes", side_effect=_spy_upload),
        patch.object(case_drop_proof, "public_url", side_effect=lambda b: f"https://gcs/{b}"),
        patch.object(case_drop_proof.models.RequestStatus.objects, "filter") as mock_st,
        patch("inventory.service.decrement_stock_for_case_drop"),
        patch("pilot.webhooks.dispatch_webhook_event"),
    ):
        mock_st.return_value.first.return_value = None
        resp = case_drop_proof.public_case_drop_confirm_view(req_ok, token)
    assert resp.status_code == 200
    assert len(captured) == 1
    blob_arg, data_arg, ct_arg = captured[0]
    assert isinstance(blob_arg, str) and blob_arg.startswith("case-drops/7/42/")
    assert data_arg == b"\xff\xd8\xff\xe0tiny"
    assert ct_arg == "image/jpeg"


# ===========================================================================
# 2. Spoofable X-Forwarded-For fixes (training_views + pilot/schema)
# ===========================================================================


def test_training_client_ip_and_pilot_schema_use_trusted_rightmost_hop():
    rf = RequestFactory()
    spoofed_req = rf.post(
        "/api/public/training/ABC/question",
        HTTP_X_FORWARDED_FOR="1.1.1.1, 2.2.2.2, 198.51.100.77",
        REMOTE_ADDR="10.0.0.1",
    )
    with override_settings(ABUSE_TRUSTED_PROXY_COUNT=1):
        assert training_views._client_ip(spoofed_req) == "198.51.100.77"
    with override_settings(ABUSE_TRUSTED_PROXY_COUNT=2):
        assert training_views._client_ip(spoofed_req) == "2.2.2.2"

    # Verify pilot/schema.py delegates to utils.abuse.identity.client_ip (no left-most XFF split).
    import pilot.schema as pilot_schema

    src = inspect.getsource(pilot_schema)
    assert 'req.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0]' not in src
    assert "from utils.abuse.identity import client_ip as _abuse_client_ip" in src


# ===========================================================================
# 3. Public endpoint rate limiting (recap comments/signoff + BI CSV export)
# ===========================================================================


def test_public_recap_comment_and_signoff_enforce_rate_limits():
    cache.clear()
    rf = RequestFactory()
    token = make_recap_token("legacy", 88)
    fake_recap = SimpleNamespace(id=88, approved=True, archived_at=None)

    with (
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=True,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            PUBLIC_RECAP_COMMENT_IP_PER_MINUTE=2,
            PUBLIC_RECAP_COMMENT_IP_PER_HOUR=20,
            PUBLIC_RECAP_COMMENT_TOKEN_PER_MINUTE=10,
            PUBLIC_RECAP_COMMENT_TOKEN_PER_HOUR=50,
            PUBLIC_RECAP_SIGNOFF_IP_PER_MINUTE=10,
            PUBLIC_RECAP_SIGNOFF_IP_PER_HOUR=50,
            PUBLIC_RECAP_SIGNOFF_TOKEN_PER_MINUTE=2,
            PUBLIC_RECAP_SIGNOFF_TOKEN_PER_HOUR=20,
        ),
        patch.object(share_views, "load_shared_recap", return_value=fake_recap),
        patch.object(share_views, "recap_to_public_dict", return_value={"id": 88}),
        patch("recaps.recap_comments.create_comment", return_value=SimpleNamespace(id=1)),
        patch("recaps.recap_comments.notify_ops_comment"),
        patch("recaps.client_signoff.apply_signoff"),
        patch("recaps.client_signoff.notify_ops_signoff"),
    ):
        # Comment per-IP throttle trips on 3rd POST
        for _ in range(2):
            req = rf.post(
                f"/api/public/recap/{token}/comments",
                data=json.dumps({"body": "Great display!"}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.51",
            )
            assert share_views.public_recap_comment_view(req, token).status_code == 201
        blocked_comment = share_views.public_recap_comment_view(
            rf.post(
                f"/api/public/recap/{token}/comments",
                data=json.dumps({"body": "Spam"}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.51",
            ),
            token,
        )
        assert blocked_comment.status_code == 429
        assert int(blocked_comment["Retry-After"]) >= 1
        assert blocked_comment["Cache-Control"] == "no-store"

        # Signoff per-token throttle trips even across rotating IPs
        for idx in range(2):
            req = rf.post(
                f"/api/public/recap/{token}/signoff",
                data=json.dumps({"status": "looks_good"}),
                content_type="application/json",
                REMOTE_ADDR=f"203.0.113.{60 + idx}",
            )
            assert share_views.public_recap_signoff_view(req, token).status_code == 200
        blocked_signoff = share_views.public_recap_signoff_view(
            rf.post(
                f"/api/public/recap/{token}/signoff",
                data=json.dumps({"status": "looks_good"}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.99",
            ),
            token,
        )
        assert blocked_signoff.status_code == 429
        assert int(blocked_signoff["Retry-After"]) >= 1


def test_bi_csv_export_enforces_ip_and_token_rate_limits():
    cache.clear()
    rf = RequestFactory()
    fake_tenant = SimpleNamespace(id=19, slug="acme")

    with (
        override_settings(
            ABUSE_GUARDRAILS_ENABLED=True,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            BI_EXPORT_IP_PER_MINUTE=10,
            BI_EXPORT_IP_PER_HOUR=50,
            BI_EXPORT_TOKEN_PER_MINUTE=2,
            BI_EXPORT_TOKEN_PER_HOUR=20,
        ),
        patch.object(
            bi_export_views,
            "_resolve_tenant_for_bi_request",
            return_value=(fake_tenant, None),
        ),
        patch("recaps.report_cache.cached_tenant_report", return_value="col1\nval1\n"),
    ):
        for idx in range(2):
            req = rf.get(
                "/api/exports/v1/recaps.csv?token=bi-secret-tok",
                REMOTE_ADDR=f"198.51.100.{10 + idx}",
            )
            resp = asyncio.run(bi_export_views.bi_csv_export_view(req, "recaps"))
            assert resp.status_code == 200
        blocked = asyncio.run(
            bi_export_views.bi_csv_export_view(
                rf.get(
                    "/api/exports/v1/recaps.csv?token=bi-secret-tok",
                    REMOTE_ADDR="198.51.100.99",
                ),
                "recaps",
            )
        )
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1
        assert blocked["Cache-Control"] == "no-store"


# ===========================================================================
# 4. Zero HTTP 500 exception leakage + atomic approval select_for_update lock
# ===========================================================================


def test_public_500_responses_never_leak_exception_text_and_approval_locks_row():
    rf = RequestFactory()
    secret_exc = "SECRET_SQL_TRACE_password=supersecret_table_xyz"

    # 1) events/views.py: public_approval_view (approve + decline)
    tok = event_views.make_approval_token(123, "buyer@brand.com")
    fake_req = SimpleNamespace(id=123, status_id=10, refresh_from_db=MagicMock())
    locked_req = SimpleNamespace(id=123, status_id=10)

    @contextmanager
    def _fake_atomic():
        yield

    mock_select_for_update = MagicMock()
    mock_select_for_update.return_value.filter.return_value.first.return_value = locked_req

    with (
        patch.object(event_views, "_load_request_or_404", return_value=fake_req),
        patch.object(event_views.transaction, "atomic", _fake_atomic),
        patch.object(event_views.models.Request.objects, "select_for_update", mock_select_for_update),
        patch.object(event_views.models.RequestStatus.objects, "filter") as mock_st,
        patch.object(event_views, "_do_approve", side_effect=RuntimeError(secret_exc)),
        patch.object(event_views, "_do_decline", side_effect=RuntimeError(secret_exc)),
    ):
        mock_st.return_value.values_list.return_value.first.return_value = "pending"

        r_app = event_views.public_approval_view(
            rf.post(
                f"/api/public/approval/{tok}",
                data=json.dumps({"action": "approve"}),
                content_type="application/json",
            ),
            tok,
        )
        assert r_app.status_code == 500
        assert secret_exc not in r_app.content.decode()
        assert mock_select_for_update.call_count == 1

        r_dec = event_views.public_approval_view(
            rf.post(
                f"/api/public/approval/{tok}",
                data=json.dumps({"action": "decline", "reason": "Wrong date"}),
                content_type="application/json",
            ),
            tok,
        )
        assert r_dec.status_code == 500
        assert secret_exc not in r_dec.content.decode()
        assert mock_select_for_update.call_count == 2

    # 1b) Concurrent double-click: initial read saw pending, locked row sees approved -> 200 alreadyResolved
    with (
        patch.object(event_views, "_load_request_or_404", return_value=fake_req),
        patch.object(event_views, "_serialize_request_for_public", return_value={"id": 123}),
        patch.object(event_views.transaction, "atomic", _fake_atomic),
        patch.object(event_views.models.Request.objects, "select_for_update", mock_select_for_update),
        patch.object(event_views.models.RequestStatus.objects, "filter") as mock_st,
        patch.object(event_views, "_do_approve") as mock_approve,
    ):
        mock_st.return_value.values_list.return_value.first.side_effect = ["pending", "approved"]
        r_race = event_views.public_approval_view(
            rf.post(
                f"/api/public/approval/{tok}",
                data=json.dumps({"action": "approve"}),
                content_type="application/json",
            ),
            tok,
        )
        assert r_race.status_code == 200
        assert json.loads(r_race.content)["alreadyResolved"] is True
        mock_approve.assert_not_called()

    # 2) billing/views.py: public_invoice_pdf_view
    cache.clear()
    inv_tok = make_invoice_token(505)
    inv_obj = SimpleNamespace(
        id=505,
        uuid="00000000-0000-0000-0000-000000000505",
        number="INV-505",
        status="sent",
        total=Decimal("100.00"),
        updated_at=datetime(2026, 12, 10, 0, 0, tzinfo=dt_tz.utc),
        line_items=SimpleNamespace(all=lambda: []),
    )
    with (
        patch.object(billing_views, "_check_pdf_rate_limit", return_value=None),
        patch.object(billing_views, "_load_invoice_or_404", return_value=inv_obj),
        patch.object(
            billing_views, "generate_invoice_pdf", side_effect=InvoicePdfError(secret_exc)
        ),
    ):
        r_inv = asyncio.run(
            billing_views.public_invoice_pdf_view(
                rf.get(f"/api/public/invoice/{inv_tok}/pdf"), inv_tok
            )
        )
        assert r_inv.status_code == 500
        assert secret_exc not in r_inv.content.decode()

    # 3) recaps/report_views.py: public_report_pdf_view
    cache.clear()
    rep_tok = make_report_token(606)
    with (
        patch.object(report_views, "_check_pdf_rate_limit", return_value=None),
        patch.object(
            report_views,
            "_load_report_request_meta",
            return_value={"uuid": "u-606", "updated_at": None, "tenant_id": None},
        ),
        patch.object(
            report_views,
            "generate_campaign_report_pdf",
            side_effect=CampaignReportPdfError(secret_exc),
        ),
    ):
        r_rep = asyncio.run(
            report_views.public_report_pdf_view(
                rf.get(f"/api/public/report/{rep_tok}/pdf"), rep_tok
            )
        )
        assert r_rep.status_code == 500
        assert secret_exc not in r_rep.content.decode()

    # 4) ambassadors/views.py: ExtensionApprovalView
    fake_ext = SimpleNamespace(
        id=77,
        status="pending",
        minutes_requested=30,
        reason="Busy store",
        decision_reason="",
        event=SimpleNamespace(name="Whole Foods"),
        ambassador=SimpleNamespace(user=SimpleNamespace(first_name="Alex", last_name="R")),
    )
    with (
        patch.object(ExtensionApprovalView, "_load", return_value=fake_ext),
        patch("ambassadors.views.resolve_extension", side_effect=RuntimeError(secret_exc)),
    ):
        r_ext = ExtensionApprovalView.as_view()(
            rf.post(
                "/api/public/extension/tok",
                data={"action": "approve", "reason": "Go ahead"},
            ),
            token="tok",
        )
        assert r_ext.status_code == 500
        assert secret_exc not in r_ext.content.decode()


# ===========================================================================
# 5. Global django_jwt_middleware fast-path + run_offthread on JWT requests
# ===========================================================================


def test_jwt_middleware_fast_paths_non_jwt_and_uses_run_offthread_for_jwt():
    rf = RequestFactory()

    async def _async_ok(req):
        return JsonResponse({"ok": True, "has_key": hasattr(req, USER_OR_ERROR_KEY)})

    mw = jwt_middleware.django_jwt_middleware(_async_ok)

    # 1) Non-JWT requests stay 100% on the event loop: zero sync_to_async / run_offthread / DB calls.
    for req in (
        rf.get("/api/public/media/o/tok/photo.jpg"),
        rf.post("/mcp", HTTP_AUTHORIZATION="Bearer mcp-tok"),
        rf.get("/api/v615204/graphql/clients", HTTP_AUTHORIZATION="JWT   "),
    ):
        with (
            patch("asgiref.sync.sync_to_async", side_effect=AssertionError("no sync_to_async")),
            patch.object(
                jwt_middleware,
                "run_offthread",
                side_effect=AssertionError("no run_offthread"),
            ),
            patch.object(
                jwt_middleware,
                "_get_user_or_error_resilient",
                side_effect=AssertionError("no DB user lookup"),
            ),
        ):
            resp = asyncio.run(mw(req))
        assert resp.status_code == 200
        uoe = getattr(req, USER_OR_ERROR_KEY)
        assert uoe.user is anon_user
        assert uoe.error.message == GQLAuthErrors.MISSING_TOKEN.value

    # 2) JWT request dispatches through run_offthread (NOT thread_sensitive sync_to_async).
    jwt_req = rf.post(
        "/api/v615204/graphql/clients",
        HTTP_AUTHORIZATION="JWT eyJhbGciOiJIUzI1NiJ9.payload.sig",
    )
    ok_uoe = UserOrError(user=SimpleNamespace(pk=99, is_authenticated=True), error=None)
    offthread_calls: list[str] = []

    async def _spy_offthread(fn, *args, **kwargs):
        offthread_calls.append(getattr(fn, "__name__", repr(fn)))
        return fn(*args, **kwargs)

    with (
        patch.object(jwt_middleware, "run_offthread", side_effect=_spy_offthread),
        patch.object(jwt_middleware, "_get_user_or_error_resilient", return_value=ok_uoe),
        patch.object(jwt_middleware, "_release_ephemeral_connections") as mock_release,
    ):
        resp = asyncio.run(mw(jwt_req))
    assert resp.status_code == 200
    assert getattr(jwt_req, USER_OR_ERROR_KEY) is ok_uoe
    assert len(offthread_calls) == 2
    assert offthread_calls[0] == "logic"
    mock_release.assert_called_once_with()


# ===========================================================================
# 6. Converted heavy sync views are async coroutines + async _heartbeat + locks
# ===========================================================================


def test_converted_heavy_views_are_async_coroutines():
    async_function_views = [
        # Public PDFs
        report_views.public_report_pdf_view,
        billing_views.public_invoice_pdf_view,
        share_views.public_recap_pdf_view,
        # Remaining 7 Cloud Tasks views
        task_views.sheets_mirror_request_view,
        task_views.generate_thumbs_view,
        task_views.webhook_deliver_view,
        task_views.regional_alert_dispatch_view,
        task_views.calendar_sync_ambassador_view,
        task_views.notify_nearby_bas_view,
        task_views.send_push_view,
        # Public Training Hub views
        training_views.public_training_hub,
        training_views.public_training_question,
        training_views.public_training_status,
        training_views.public_training_quiz_submit,
        training_views.public_training_credential_upload,
        training_views.public_training_realtime_token,
        # Public Receipts views
        receipts_views.public_receipt_event_view,
        receipts_views.public_receipt_submit_view,
        receipts_views.public_campaign_view,
        receipts_views.public_campaign_precheck_view,
        receipts_views.public_campaign_submit_view,
        receipts_views.public_campaign_claim_status_view,
        # Media & MCP
        media_views.media_object,
        mcp_transport.mcp_view,
    ]
    for fn in async_function_views:
        assert inspect.iscoroutinefunction(fn), f"{fn} must be async def"

    async_cbvs = [
        rollup_cron_views.SendDailyRetailRollupView,
        rollup_cron_views.SetDailyRetailRollupView,
        staffing_cron.NoShowCascadeCronView,
        pilot_cron_views.SendWeeklyBuyerDigestView,
        pilot_cron_views.ProcessPosFeedDropsView,
        pilot_cron_views.SendSavedViewDigestsView,
        pilot_cron_views.SendMonthlyExecutiveSnapshotsView,
        cron_views.SendShiftSmsView,
        cron_views.SendWalkupDraftRemindersView,
        cron_views.ShiftOpsTickView,
        cron_views.ReadRecapReceiptsView,
        cron_views.ReadShelfPhotosView,
        cron_views.BuildRecapDecksView,
        cron_views.ScoreRecapPhotosView,
        cron_views.RegenerateRecapPdfsView,
        cron_views.SyncSheetStaffingView,
        cron_views.PrebuildFeedbackThemesView,
        cron_views.GeocodeEventsView,
        cron_views.GeocodeAccountMapView,
    ]
    for cls in async_cbvs:
        view_fn = cls.as_view()
        assert inspect.iscoroutinefunction(view_fn), f"{cls.__name__}.as_view() must be async"


def test_digest_heartbeat_handles_async_views_and_cron_locks():
    rf = RequestFactory()
    recorded: list[tuple[str, int]] = []

    async def _async_200(req):
        mark_checked(req)  # what the key check does for a caller it lets in
        return JsonResponse({"ok": True}, status=200)

    async def _async_401(_req):
        return JsonResponse({"ok": False}, status=401)

    wrapped_ok = _heartbeat("shift-sms", _async_200)
    wrapped_deny = _heartbeat("shift-sms", _async_401)
    assert inspect.iscoroutinefunction(wrapped_ok)
    assert inspect.iscoroutinefunction(wrapped_deny)

    with patch("digest.urls.record_cron_run", side_effect=lambda name, status=0: recorded.append((name, status))):
        r1 = asyncio.run(wrapped_ok(rf.post("/internal/cron/shift-sms")))
        r2 = asyncio.run(wrapped_deny(rf.post("/internal/cron/shift-sms")))
    assert r1.status_code == 200
    assert r2.status_code == 401
    assert recorded == [("shift-sms", 200)]

    # Verify SendShiftSmsView and SendWalkupDraftRemindersView skip cleanly when advisory lock is held.
    @contextmanager
    def _locked(_name: str):
        yield False

    with (
        override_settings(INTERNAL_CRON_SECRET="cron-sec"),
        patch.object(cron_views, "cron_advisory_lock", _locked),
        patch.object(cron_views, "call_command", side_effect=AssertionError("must not run when locked")),
    ):
        for cls, path in (
            (cron_views.SendShiftSmsView, "/internal/cron/shift-sms"),
            (cron_views.SendWalkupDraftRemindersView, "/internal/cron/walkup-draft-reminders"),
        ):
            resp = asyncio.run(
                cls.as_view()(rf.post(path, HTTP_X_CRON_SECRET="cron-sec"))
            )
            assert resp.status_code == 200
            assert json.loads(resp.content) == {"ok": True, "skipped": "locked"}
