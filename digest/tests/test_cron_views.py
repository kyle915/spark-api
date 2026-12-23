"""
Tests for the digest cron endpoints.

Covers the security boundary (secret-gating + fail-closed when the
secret env var is missing) and the management-command pass-through
(--dry-run, --skip-empty, window/days flags get plumbed correctly).

These run with Django's test Client + override_settings; no live
mailer / no Cloud Run. The send command itself is mocked at the
call_command level so we don't smoke a real email.
"""

import pytest
from unittest.mock import patch
from django.test import Client, override_settings
from django.urls import reverse


# Endpoint paths — pinned here so a future URL refactor surfaces as
# a single point of failure instead of a swarm of broken tests.
ADMIN_DIGEST_URL = "/internal/cron/send-admin-digest"
EXEC_SUMMARY_URL = "/internal/cron/send-executive-summary"
SCHEDULED_REPORTS_URL = "/internal/cron/send-scheduled-client-reports"
REPAIR_EVENT_STATUS_URL = "/internal/cron/repair-approved-event-status"
REPAIR_MISSING_EVENTS_URL = (
    "/internal/cron/repair-missing-events-for-approved-requests"
)
REPAIR_EVENT_DATES_URL = "/internal/cron/repair-event-dates"
BACKFILL_EVENT_COORDS_URL = "/internal/cron/backfill-event-coordinates"
BACKFILL_AMBASSADOR_COORDS_URL = "/internal/cron/backfill-ambassador-coordinates"
DUMP_RECAP_FIELDS_URL = "/internal/cron/dump-recap-fields"
SET_CHECKIN_RESOURCES_URL = "/internal/cron/set-checkin-resources"
OFFBOARD_CLIENT_USERS_URL = "/internal/cron/offboard-client-users"

VALID_SECRET = "test-cron-secret-value-only-for-tests"


@pytest.mark.django_db
class TestSendAdminDigestCronView:
    """Coverage for `/internal/cron/send-admin-digest`."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    def _post(self, **kwargs):
        return self.client.post(ADMIN_DIGEST_URL, **kwargs)

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_valid_secret_fires_command(self, mock_call):
        mock_call.return_value = None
        resp = self._post(
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["window"] == "daily"  # default
        # call_command got invoked with the management command name.
        mock_call.assert_called_once()
        args, _kwargs = mock_call.call_args
        assert args[0] == "send_admin_digest"
        # --skip-empty default is ON.
        assert "--skip-empty" in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self._post(HTTP_X_CRON_SECRET="wrong-secret")
        assert resp.status_code == 401
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "unauthorized"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        # No X-Cron-Secret header at all → constant-time compare
        # against "" still fails (we compare to the configured
        # value), so the endpoint denies.
        resp = self._post()
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        # Even with a "valid" caller header, an unconfigured secret
        # env var means the endpoint won't run anything — protects
        # against accidentally shipping the endpoint open.
        resp = self._post(HTTP_X_CRON_SECRET=VALID_SECRET)
        assert resp.status_code == 503
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "internal-cron-secret-not-configured"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_dry_run_query_param_plumbed(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            f"{ADMIN_DIGEST_URL}?dry_run=true",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["dry_run"] is True
        args, _ = mock_call.call_args
        assert "--dry-run" in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_window_weekly_param_plumbed(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            f"{ADMIN_DIGEST_URL}?window=weekly",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["window"] == "weekly"
        args, _ = mock_call.call_args
        assert args[0] == "send_admin_digest"
        # Window flag passed through positionally to call_command.
        assert "--window" in args
        idx = list(args).index("--window")
        assert args[idx + 1] == "weekly"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_invalid_window_returns_400(self):
        resp = self.client.post(
            f"{ADMIN_DIGEST_URL}?window=hourly",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch(
        "digest.cron_views.call_command", side_effect=RuntimeError("boom"),
    )
    def test_command_failure_surfaces_500_with_detail(self, _mock_call):
        resp = self._post(HTTP_X_CRON_SECRET=VALID_SECRET)
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "boom" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        # GET still requires the secret, but returns a benign
        # "endpoint exists" payload without running the command.
        bad = self.client.get(ADMIN_DIGEST_URL)
        assert bad.status_code == 401

        ok = self.client.get(
            ADMIN_DIGEST_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert ok.json()["endpoint"] == "send-admin-digest"


@pytest.mark.django_db
class TestSendExecutiveSummaryCronView:
    """Sibling coverage for `/internal/cron/send-executive-summary`.

    Less exhaustive than the admin-digest tests — same code path,
    different command + different params. We only verify the
    happy path + the parameter plumbing that differs (`days`).
    """

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_valid_secret_fires_exec_summary_command(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            EXEC_SUMMARY_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["days"] == 7  # default
        args, _ = mock_call.call_args
        assert args[0] == "send_executive_summary"
        assert "--skip-empty" in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_days_param_plumbed(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            f"{EXEC_SUMMARY_URL}?days=14",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["days"] == 14
        args, _ = mock_call.call_args
        assert "--days" in args
        idx = list(args).index("--days")
        assert args[idx + 1] == "14"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_bad_days_param_returns_400(self):
        resp = self.client.post(
            f"{EXEC_SUMMARY_URL}?days=abc",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(
            EXEC_SUMMARY_URL, HTTP_X_CRON_SECRET="wrong"
        )
        assert resp.status_code == 401
        mock_call.assert_not_called()


@pytest.mark.django_db
class TestSendScheduledClientReportsCronView:
    """Sibling coverage for `/internal/cron/send-scheduled-client-reports`.

    Same secret-gated code path as the other crons; verifies the security
    boundary (missing/wrong secret denied, command never invoked) and that a
    valid secret fires `send_scheduled_client_reports`. The send command is
    mocked at the call_command level — no PDF render, no real email.

    Default (no params) is intentionally argless so the command falls through
    to its own "prior complete month" + opt-in-only behaviour.
    """

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_valid_secret_fires_scheduled_reports_command(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            SCHEDULED_REPORTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["dry_run"] is False  # default
        mock_call.assert_called_once()
        args, _kwargs = mock_call.call_args
        assert args[0] == "send_scheduled_client_reports"
        # No args by default -> command picks the prior complete month and
        # only emails opted-in tenants.
        assert "--dry-run" not in args
        assert "--month" not in args
        assert "--tenant" not in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        resp = self.client.post(SCHEDULED_REPORTS_URL)
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(
            SCHEDULED_REPORTS_URL, HTTP_X_CRON_SECRET="wrong"
        )
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        resp = self.client.post(
            SCHEDULED_REPORTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 503
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "internal-cron-secret-not-configured"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_dry_run_and_month_params_plumbed(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            f"{SCHEDULED_REPORTS_URL}?dry_run=true&month=2026-05",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["dry_run"] is True
        assert body["month"] == "2026-05"
        args, _ = mock_call.call_args
        assert args[0] == "send_scheduled_client_reports"
        assert "--dry-run" in args
        assert "--month" in args
        idx = list(args).index("--month")
        assert args[idx + 1] == "2026-05"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tenant_param_plumbed(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            f"{SCHEDULED_REPORTS_URL}?tenant=12",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, _ = mock_call.call_args
        assert "--tenant" in args
        idx = list(args).index("--tenant")
        assert args[idx + 1] == "12"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_bad_tenant_param_returns_400(self):
        resp = self.client.post(
            f"{SCHEDULED_REPORTS_URL}?tenant=abc",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch(
        "digest.cron_views.call_command", side_effect=RuntimeError("boom"),
    )
    def test_command_failure_surfaces_500_with_detail(self, _mock_call):
        resp = self.client.post(
            SCHEDULED_REPORTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "boom" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        bad = self.client.get(SCHEDULED_REPORTS_URL)
        assert bad.status_code == 401

        ok = self.client.get(
            SCHEDULED_REPORTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert ok.json()["endpoint"] == "send-scheduled-client-reports"


@pytest.mark.django_db
class TestRepairApprovedEventStatusCronView:
    """Coverage for `/internal/cron/repair-approved-event-status`.

    Same secret-gated code path as the other crons; verifies the security
    boundary (missing/wrong/unconfigured secret denied, command never invoked)
    and — the safety-critical bit — that the backfill defaults to DRY-RUN
    (`dry_run=True`, NO writes) unless `execute=true` is explicitly passed. The
    command is mocked at the call_command level: no DB writes, and the mock
    writes a sentinel to the captured stdout buffer so we can assert the report
    is returned verbatim in the response.

    Unlike the siblings (which pass positional --flags), this view calls
    call_command with KWARGS (dry_run=, tenant=, stdout=), so the assertions
    inspect kwargs.
    """

    REPORT_SENTINEL = "Summary\n  Updated: 3 event(s) -> approved\n"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @staticmethod
    def _write_report(*_args, **kwargs):
        """Mimic the command writing to the stdout buffer it was handed."""
        buf = kwargs.get("stdout")
        if buf is not None:
            buf.write(TestRepairApprovedEventStatusCronView.REPORT_SENTINEL)

    # ── Default is DRY-RUN (no writes) ──────────────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_default_is_dry_run_and_returns_report(self, mock_call):
        # No `execute` param → must run the backfill in DRY-RUN.
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            REPAIR_EVENT_STATUS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        # Response contract: executed / tenant / report.
        assert body["executed"] is False
        assert body["tenant"] is None
        # Captured command stdout is returned verbatim.
        assert body["report"] == self.REPORT_SENTINEL

        mock_call.assert_called_once()
        args, kwargs = mock_call.call_args
        assert args[0] == "repair_approved_event_status"
        # DEFAULT MUST BE DRY-RUN: dry_run=True, no tenant scope.
        assert kwargs["dry_run"] is True
        assert kwargs["tenant"] is None
        # stdout is a captured buffer, not the real stdout.
        assert kwargs["stdout"] is not None

    # ── execute=true flips to a real (write) run ────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_true_runs_for_real(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{REPAIR_EVENT_STATUS_URL}?execute=true",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is True
        assert body["report"] == self.REPORT_SENTINEL
        args, kwargs = mock_call.call_args
        assert args[0] == "repair_approved_event_status"
        # execute=true => dry_run=False (writes allowed).
        assert kwargs["dry_run"] is False

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_falsey_values_stay_dry_run(self, mock_call):
        # Anything that isn't an explicit truthy token must remain DRY-RUN.
        for falsey in ("false", "0", "no", "", "maybe"):
            mock_call.reset_mock()
            resp = self.client.post(
                f"{REPAIR_EVENT_STATUS_URL}?execute={falsey}",
                HTTP_X_CRON_SECRET=VALID_SECRET,
            )
            assert resp.status_code == 200
            assert resp.json()["executed"] is False
            _args, kwargs = mock_call.call_args
            assert kwargs["dry_run"] is True, f"execute={falsey!r} must stay dry-run"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tenant_param_plumbed_as_kwarg(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{REPAIR_EVENT_STATUS_URL}?tenant=liquid-death",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["tenant"] == "liquid-death"
        _args, kwargs = mock_call.call_args
        assert kwargs["tenant"] == "liquid-death"
        # tenant scoping must not change the dry-run default.
        assert kwargs["dry_run"] is True

    # ── Security boundary ───────────────────────────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        resp = self.client.post(REPAIR_EVENT_STATUS_URL)
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(
            REPAIR_EVENT_STATUS_URL, HTTP_X_CRON_SECRET="wrong"
        )
        assert resp.status_code == 401
        body = resp.json()
        assert body["error"] == "unauthorized"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        resp = self.client.post(
            REPAIR_EVENT_STATUS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 503
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "internal-cron-secret-not-configured"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch(
        "digest.cron_views.call_command", side_effect=RuntimeError("boom"),
    )
    def test_command_failure_surfaces_500_with_detail(self, _mock_call):
        resp = self.client.post(
            REPAIR_EVENT_STATUS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "boom" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        bad = self.client.get(REPAIR_EVENT_STATUS_URL)
        assert bad.status_code == 401

        ok = self.client.get(
            REPAIR_EVENT_STATUS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert ok.json()["endpoint"] == "repair-approved-event-status"


@pytest.mark.django_db
class TestRepairMissingEventsForApprovedRequestsCronView:
    """Coverage for `/internal/cron/repair-missing-events-for-approved-requests`.

    Same secret-gated code path as its siblings; verifies the security
    boundary and — the safety-critical bit — that the backfill defaults to
    DRY-RUN (NO writes) unless `execute=true` is explicitly passed. The command
    is mocked at the call_command level: no DB writes, and the mock writes a
    sentinel to the captured stdout buffer so we assert the report comes back
    verbatim.

    Unlike repair-approved-event-status (which passes dry_run= kwarg), this
    command opts in to writes via --execute, so the view passes execute= and
    the assertions inspect that kwarg.
    """

    REPORT_SENTINEL = "Summary\n  Created: 3 event(s)\n"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @staticmethod
    def _write_report(*_args, **kwargs):
        """Mimic the command writing to the stdout buffer it was handed."""
        buf = kwargs.get("stdout")
        if buf is not None:
            buf.write(
                TestRepairMissingEventsForApprovedRequestsCronView.REPORT_SENTINEL
            )

    # ── Default is DRY-RUN (no writes) ──────────────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_default_is_dry_run_and_returns_report(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            REPAIR_MISSING_EVENTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is False
        assert body["tenant"] is None
        assert body["report"] == self.REPORT_SENTINEL

        mock_call.assert_called_once()
        args, kwargs = mock_call.call_args
        assert args[0] == "repair_missing_events_for_approved_requests"
        # DEFAULT MUST BE DRY-RUN: execute=False, no tenant scope.
        assert kwargs["execute"] is False
        assert kwargs["tenant"] is None
        assert kwargs["stdout"] is not None

    # ── execute=true flips to a real (write) run ────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_true_runs_for_real(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{REPAIR_MISSING_EVENTS_URL}?execute=true",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is True
        assert body["report"] == self.REPORT_SENTINEL
        args, kwargs = mock_call.call_args
        assert args[0] == "repair_missing_events_for_approved_requests"
        assert kwargs["execute"] is True

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_falsey_values_stay_dry_run(self, mock_call):
        for falsey in ("false", "0", "no", "", "maybe"):
            mock_call.reset_mock()
            resp = self.client.post(
                f"{REPAIR_MISSING_EVENTS_URL}?execute={falsey}",
                HTTP_X_CRON_SECRET=VALID_SECRET,
            )
            assert resp.status_code == 200
            assert resp.json()["executed"] is False
            _args, kwargs = mock_call.call_args
            assert kwargs["execute"] is False, (
                f"execute={falsey!r} must stay dry-run"
            )

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tenant_param_plumbed_as_kwarg(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{REPAIR_MISSING_EVENTS_URL}?tenant=liquid-death",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["tenant"] == "liquid-death"
        _args, kwargs = mock_call.call_args
        assert kwargs["tenant"] == "liquid-death"
        # tenant scoping must not change the dry-run default.
        assert kwargs["execute"] is False

    # ── Security boundary ───────────────────────────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        resp = self.client.post(REPAIR_MISSING_EVENTS_URL)
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(
            REPAIR_MISSING_EVENTS_URL, HTTP_X_CRON_SECRET="wrong"
        )
        assert resp.status_code == 401
        assert resp.json()["error"] == "unauthorized"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        resp = self.client.post(
            REPAIR_MISSING_EVENTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 503
        assert resp.json()["error"] == "internal-cron-secret-not-configured"
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch(
        "digest.cron_views.call_command", side_effect=RuntimeError("boom"),
    )
    def test_command_failure_surfaces_500_with_detail(self, _mock_call):
        resp = self.client.post(
            REPAIR_MISSING_EVENTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "boom" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        bad = self.client.get(REPAIR_MISSING_EVENTS_URL)
        assert bad.status_code == 401

        ok = self.client.get(
            REPAIR_MISSING_EVENTS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert (
            ok.json()["endpoint"]
            == "repair-missing-events-for-approved-requests"
        )


@pytest.mark.django_db
class TestRepairEventDatesCronView:
    """Coverage for `/internal/cron/repair-event-dates`.

    Same secret-gated code path as its siblings; verifies the security boundary
    and — the safety-critical bit — that the backfill defaults to DRY-RUN (NO
    writes) unless `execute=true` is explicitly passed. The command is mocked
    at the call_command level: no DB writes, and the mock writes a sentinel to
    the captured stdout buffer so we assert the report comes back verbatim.
    """

    REPORT_SENTINEL = "Summary\n  Updated: 3 event(s)\n"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @staticmethod
    def _write_report(*_args, **kwargs):
        buf = kwargs.get("stdout")
        if buf is not None:
            buf.write(TestRepairEventDatesCronView.REPORT_SENTINEL)

    # ── Default is DRY-RUN (no writes) ──────────────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_default_is_dry_run_and_returns_report(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            REPAIR_EVENT_DATES_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is False
        assert body["tenant"] is None
        assert body["report"] == self.REPORT_SENTINEL

        mock_call.assert_called_once()
        args, kwargs = mock_call.call_args
        assert args[0] == "repair_event_dates"
        assert kwargs["execute"] is False
        assert kwargs["tenant"] is None
        assert kwargs["stdout"] is not None

    # ── execute=true flips to a real (write) run ────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_true_runs_for_real(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{REPAIR_EVENT_DATES_URL}?execute=true",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is True
        assert body["report"] == self.REPORT_SENTINEL
        args, kwargs = mock_call.call_args
        assert args[0] == "repair_event_dates"
        assert kwargs["execute"] is True

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_falsey_values_stay_dry_run(self, mock_call):
        for falsey in ("false", "0", "no", "", "maybe"):
            mock_call.reset_mock()
            mock_call.side_effect = self._write_report
            resp = self.client.post(
                f"{REPAIR_EVENT_DATES_URL}?execute={falsey}",
                HTTP_X_CRON_SECRET=VALID_SECRET,
            )
            assert resp.status_code == 200
            assert resp.json()["executed"] is False
            _args, kwargs = mock_call.call_args
            assert kwargs["execute"] is False, (
                f"execute={falsey!r} must stay dry-run"
            )

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tenant_param_plumbed_as_kwarg(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{REPAIR_EVENT_DATES_URL}?tenant=liquid-death",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["tenant"] == "liquid-death"
        _args, kwargs = mock_call.call_args
        assert kwargs["tenant"] == "liquid-death"
        assert kwargs["execute"] is False

    # ── Security boundary ───────────────────────────────────────────

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        resp = self.client.post(REPAIR_EVENT_DATES_URL)
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(
            REPAIR_EVENT_DATES_URL, HTTP_X_CRON_SECRET="wrong"
        )
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        resp = self.client.post(
            REPAIR_EVENT_DATES_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 503
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch(
        "digest.cron_views.call_command", side_effect=RuntimeError("boom"),
    )
    def test_command_failure_surfaces_500_with_detail(self, _mock_call):
        resp = self.client.post(
            REPAIR_EVENT_DATES_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "boom" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        bad = self.client.get(REPAIR_EVENT_DATES_URL)
        assert bad.status_code == 401

        ok = self.client.get(
            REPAIR_EVENT_DATES_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert ok.json()["endpoint"] == "repair-event-dates"


@pytest.mark.django_db
class TestBackfillEventCoordinatesCronView:
    """Coverage for `/internal/cron/backfill-event-coordinates`.

    Same secret-gated path as the repair siblings; verifies the security
    boundary and that the backfill defaults to DRY-RUN (NO writes / NO real
    geocoding) unless `execute=true` is explicitly passed. call_command is
    mocked: no DB writes, no network — the mock writes a sentinel to the
    captured stdout so we assert the report comes back verbatim.
    """

    REPORT_SENTINEL = "Summary\n  Updated: 2 event(s)\n"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @staticmethod
    def _write_report(*_args, **kwargs):
        buf = kwargs.get("stdout")
        if buf is not None:
            buf.write(TestBackfillEventCoordinatesCronView.REPORT_SENTINEL)

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_default_is_dry_run_and_returns_report(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            BACKFILL_EVENT_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is False
        assert body["tenant"] is None
        assert body["report"] == self.REPORT_SENTINEL
        mock_call.assert_called_once()
        args, kwargs = mock_call.call_args
        assert args[0] == "backfill_event_coordinates"
        assert kwargs["execute"] is False
        assert kwargs["tenant"] is None
        assert kwargs["stdout"] is not None

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_true_runs_for_real(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{BACKFILL_EVENT_COORDS_URL}?execute=true",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["executed"] is True
        _args, kwargs = mock_call.call_args
        assert kwargs["execute"] is True

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_falsey_values_stay_dry_run(self, mock_call):
        for falsey in ("false", "0", "no", "", "maybe"):
            mock_call.reset_mock()
            mock_call.side_effect = self._write_report
            resp = self.client.post(
                f"{BACKFILL_EVENT_COORDS_URL}?execute={falsey}",
                HTTP_X_CRON_SECRET=VALID_SECRET,
            )
            assert resp.status_code == 200
            assert resp.json()["executed"] is False
            _args, kwargs = mock_call.call_args
            assert kwargs["execute"] is False, (
                f"execute={falsey!r} must stay dry-run"
            )

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tenant_param_plumbed_as_kwarg(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{BACKFILL_EVENT_COORDS_URL}?tenant=liquid-death",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["tenant"] == "liquid-death"
        _args, kwargs = mock_call.call_args
        assert kwargs["tenant"] == "liquid-death"
        assert kwargs["execute"] is False

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        resp = self.client.post(BACKFILL_EVENT_COORDS_URL)
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(
            BACKFILL_EVENT_COORDS_URL, HTTP_X_CRON_SECRET="wrong"
        )
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        resp = self.client.post(
            BACKFILL_EVENT_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 503
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch(
        "digest.cron_views.call_command", side_effect=RuntimeError("boom"),
    )
    def test_command_failure_surfaces_500_with_detail(self, _mock_call):
        resp = self.client.post(
            BACKFILL_EVENT_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "boom" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        assert self.client.get(BACKFILL_EVENT_COORDS_URL).status_code == 401
        ok = self.client.get(
            BACKFILL_EVENT_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert ok.json()["endpoint"] == "backfill-event-coordinates"


@pytest.mark.django_db
class TestBackfillAmbassadorCoordinatesCronView:
    """Coverage for `/internal/cron/backfill-ambassador-coordinates`.

    Mirrors the event-coordinates endpoint: secret-gated, DRY-RUN by default,
    execute/tenant plumbed through to the mocked command.
    """

    REPORT_SENTINEL = "Summary\n  Updated: 4 ambassador(s)\n"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @staticmethod
    def _write_report(*_args, **kwargs):
        buf = kwargs.get("stdout")
        if buf is not None:
            buf.write(TestBackfillAmbassadorCoordinatesCronView.REPORT_SENTINEL)

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_default_is_dry_run_and_returns_report(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            BACKFILL_AMBASSADOR_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["executed"] is False
        assert body["tenant"] is None
        assert body["report"] == self.REPORT_SENTINEL
        args, kwargs = mock_call.call_args
        assert args[0] == "backfill_ambassador_coordinates"
        assert kwargs["execute"] is False
        assert kwargs["tenant"] is None
        assert kwargs["stdout"] is not None

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_true_runs_for_real(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{BACKFILL_AMBASSADOR_COORDS_URL}?execute=1",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["executed"] is True
        _args, kwargs = mock_call.call_args
        assert kwargs["execute"] is True

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tenant_param_plumbed_as_kwarg(self, mock_call):
        mock_call.side_effect = self._write_report
        resp = self.client.post(
            f"{BACKFILL_AMBASSADOR_COORDS_URL}?tenant=42",
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        _args, kwargs = mock_call.call_args
        assert kwargs["tenant"] == "42"
        assert kwargs["execute"] is False

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_secret_header_returns_401(self, mock_call):
        resp = self.client.post(BACKFILL_AMBASSADOR_COORDS_URL)
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET="")
    @patch("digest.cron_views.call_command")
    def test_unconfigured_secret_fails_closed_503(self, mock_call):
        resp = self.client.post(
            BACKFILL_AMBASSADOR_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert resp.status_code == 503
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_get_is_secret_gated_liveness(self):
        assert self.client.get(
            BACKFILL_AMBASSADOR_COORDS_URL
        ).status_code == 401
        ok = self.client.get(
            BACKFILL_AMBASSADOR_COORDS_URL, HTTP_X_CRON_SECRET=VALID_SECRET
        )
        assert ok.status_code == 200
        assert ok.json()["endpoint"] == "backfill-ambassador-coordinates"


@pytest.mark.django_db
class TestCronEndpointsAreCsrfExempt:
    """Regression: the CronRun heartbeat wrapper in digest/urls.py must not
    strip the csrf_exempt attribute off the wrapped view. If it does, EVERY
    cron POST 403s on CSRF (prod incident: all scheduled jobs went dark).
    The default test Client doesn't enforce CSRF, so this uses
    enforce_csrf_checks=True to actually catch it."""

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_post_is_csrf_exempt(self):
        csrf_client = Client(enforce_csrf_checks=True)
        # No CSRF token + no secret: a csrf-exempt view reaches the secret
        # gate and returns 401 (unauthorized). A NON-exempt view would 403
        # on CSRF before ever running. So 401 (not 403) proves exemption.
        resp = csrf_client.post(ADMIN_DIGEST_URL)
        assert resp.status_code == 401, (
            f"expected 401 (csrf-exempt, secret gate), got {resp.status_code} "
            "— the heartbeat wrapper likely dropped csrf_exempt"
        )

    def test_resolved_view_carries_csrf_exempt_attr(self):
        from django.urls import resolve

        for url in (ADMIN_DIGEST_URL, EXEC_SUMMARY_URL, SCHEDULED_REPORTS_URL):
            match = resolve(url)
            assert getattr(match.func, "csrf_exempt", False) is True, (
                f"{url} view is not csrf_exempt"
            )


RESEND_RECAP_APPROVED_URL = "/internal/cron/resend-recap-approved-since"


@pytest.mark.django_db
class TestResendRecapApprovedSinceCronView:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_dry_run_default_passes_since(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            RESEND_RECAP_APPROVED_URL,
            {"since": "2026-07-04"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["execute"] is False
        assert body["html_only"] is False
        args, _kwargs = mock_call.call_args
        assert args[0] == "resend_recap_approved_since"
        assert "--since" in args
        assert "2026-07-04" in args
        assert "--dry-run" in args
        assert "--html-only" not in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_execute_html_only(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            RESEND_RECAP_APPROVED_URL,
            {"since": "2026-07-04", "execute": "true", "html_only": "true"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, _kwargs = mock_call.call_args
        assert "--dry-run" not in args
        assert "--html-only" in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_resume_batch_params(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            RESEND_RECAP_APPROVED_URL,
            {
                "since": "2026-07-04",
                "execute": "true",
                "html_only": "true",
                "kind": "custom",
                "after_id": "406",
                "exclude_id": "727",
                "limit": "25",
            },
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, _kwargs = mock_call.call_args
        assert "--dry-run" not in args
        assert "--html-only" in args
        assert "--kind" in args
        assert "custom" in args
        assert "--after-id" in args
        assert "406" in args
        assert "--exclude-id" in args
        assert "727" in args
        assert "--limit" in args
        assert "25" in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_mark_girl_beer_param(self, mock_call):
        mock_call.return_value = None
        resp = self.client.post(
            RESEND_RECAP_APPROVED_URL,
            {
                "since": "2026-07-04",
                "execute": "true",
                "mark_girl_beer": "true",
            },
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, _kwargs = mock_call.call_args
        assert "--mark-girl-beer" in args
        assert "--dry-run" not in args

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_since_returns_400(self, mock_call):
        resp = self.client.post(
            RESEND_RECAP_APPROVED_URL,
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "since-required"
        mock_call.assert_not_called()


@pytest.mark.django_db
class TestDumpRecapFieldsCronView:
    """`/internal/cron/dump-recap-fields` must not 500 on a missing tenant.

    The hourly scheduler passes tenant slug (`torch-thc`). A CommandError
    used to become HTTP 500 + an error-monitor email every hour. 400 still
    fails GitHub Actions without pretending the export ran.
    """

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_tenant_is_400_not_500(self, mock_call):
        from django.core.management.base import CommandError

        mock_call.side_effect = CommandError("No tenant matches 'torch-thc'.")
        resp = self.client.post(
            DUMP_RECAP_FIELDS_URL,
            {"tenant": "torch-thc"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "torch-thc" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_date_is_400_not_500(self, mock_call):
        from django.core.management.base import CommandError

        mock_call.side_effect = CommandError("bad date (expected YYYY-MM-DD): nope")
        resp = self.client.post(
            DUMP_RECAP_FIELDS_URL,
            {"tenant": "torch-thc", "start": "nope"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        assert resp.json()["ok"] is False

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_programming_error_names_the_exception_in_detail(self, mock_call):
        from django.db.utils import ProgrammingError

        mock_call.side_effect = ProgrammingError(
            'column "account_spend_amount" does not exist'
        )
        resp = self.client.post(
            DUMP_RECAP_FIELDS_URL,
            {"tenant": "torch-thc", "dry_run": "1"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 500
        body = resp.json()
        assert body["ok"] is False
        assert "ProgrammingError" in body["detail"]
        assert "account_spend_amount" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_success_returns_payload(self, mock_call):
        def _write(*args, **kwargs):
            kwargs["stdout"].write(
                "Girl Beer — field-level recap export\n"
                "RECAPFIELDS_JSON_START\n"
                '{"meta": {"row_count": 1}}\n'
                "RECAPFIELDS_JSON_END\n"
            )

        mock_call.side_effect = _write
        resp = self.client.post(
            DUMP_RECAP_FIELDS_URL,
            {"tenant": "torch-thc"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["data"]["meta"]["row_count"] == 1
        assert "skipped" not in body

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_missing_tenant_param_returns_400(self, mock_call):
        resp = self.client.post(
            DUMP_RECAP_FIELDS_URL,
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        assert resp.json()["error"].startswith("tenant-required")
        mock_call.assert_not_called()

@pytest.mark.django_db
class TestSetCheckinResourcesCronView:
    """`/internal/cron/set-checkin-resources` must not 500 on CommandError.

    A wrong Torch needle (keee-torch-thc public-form slug vs torch-thc DB
    slug) used to return HTTP 500 and page Spark alerts
    (CommandError:digest.cron_views:_run + django.request:log_response).
    400 still fails the GitHub Action without a false Internal Server Error.
    """

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_unknown_tenant_is_400_not_500(self, mock_call):
        from django.core.management.base import CommandError

        mock_call.side_effect = CommandError(
            "No tenant matches 'keee-torch-thc'."
        )
        resp = self.client.post(
            SET_CHECKIN_RESOURCES_URL,
            {"tenant": "keee-torch-thc", "apply": "true"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "command-failed"
        assert "keee-torch-thc" in body["detail"]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_programming_error_still_500(self, mock_call):
        mock_call.side_effect = RuntimeError("boom")
        resp = self.client.post(
            SET_CHECKIN_RESOURCES_URL,
            {"tenant": "torch-thc"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 500
        assert resp.json()["ok"] is False


@pytest.mark.django_db
class TestOffboardClientUsersCronView:
    """`/internal/cron/offboard-client-users` — secret-gated, dry-run default."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_requires_secret(self, mock_call):
        resp = self.client.post(OFFBOARD_CLIENT_USERS_URL, HTTP_X_CRON_SECRET="wrong")
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_defaults_to_dry_run(self, mock_call):
        resp = self.client.post(
            OFFBOARD_CLIENT_USERS_URL,
            {
                "tenant_slug": "ighn-liquid-death",
                "emails": "k.williams@liquiddeath.com",
                "reassign_to": "l.giaccio@liquiddeath.com",
            },
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["applied"] is False
        args, kwargs = mock_call.call_args
        assert args[0] == "offboard_client_users"
        assert kwargs["apply"] is False
        assert kwargs["tenant_slug"] == "ighn-liquid-death"
        assert kwargs["emails"] == "k.williams@liquiddeath.com"
        assert kwargs["reassign_to"] == "l.giaccio@liquiddeath.com"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_unknown_tenant_is_400(self, mock_call):
        from django.core.management.base import CommandError

        mock_call.side_effect = CommandError("tenant-not-found: no-such-tenant")
        resp = self.client.post(
            OFFBOARD_CLIENT_USERS_URL,
            {"tenant_slug": "no-such-tenant", "emails": "a@b.com", "apply": "true"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["ok"] is False
        assert body["error"] == "bad-input"
        assert "no-such-tenant" in body["detail"]


@pytest.mark.django_db
class TestAuditTorchRecapsCronView:
    """`/internal/cron/audit-torch-recaps` — secret-gated, read-only."""

    URL = "/internal/cron/audit-torch-recaps"

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_requires_secret(self, mock_call):
        resp = self.client.post(self.URL, HTTP_X_CRON_SECRET="wrong")
        assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_blank_dates_mean_all_time(self, mock_call):
        resp = self.client.post(
            self.URL,
            {"since": "", "until": "", "focus_since": "2026-09-30"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, kwargs = mock_call.call_args
        assert args[0] == "audit_torch_recaps"
        assert kwargs["tenant"] == "keee-torch-thc"
        assert "since" not in kwargs and "until" not in kwargs
        assert kwargs["focus_since"] == "2026-09-30"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_command_error_is_400(self, mock_call):
        from django.core.management.base import CommandError

        mock_call.side_effect = CommandError("tenant-not-found: x")
        resp = self.client.post(self.URL, {"tenant": "x"}, HTTP_X_CRON_SECRET=VALID_SECRET)
        assert resp.status_code == 400
        assert resp.json()["error"] == "bad-input"


class TestTorchDryDemoCronViews:
    """`add-torch-dry-demo-fields` + `tag-torch-dry-demos` — secret-gated, dry-run default."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_requires_secret(self, mock_call):
        for url in ("/internal/cron/add-torch-dry-demo-fields", "/internal/cron/tag-torch-dry-demos"):
            resp = self.client.post(url, {"apply": "true"}, HTTP_X_CRON_SECRET="wrong")
            assert resp.status_code == 401
        mock_call.assert_not_called()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_fields_dry_run_by_default(self, mock_call):
        resp = self.client.post(
            "/internal/cron/add-torch-dry-demo-fields",
            {"apply": "false", "tenant": "torch-thc"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, kwargs = mock_call.call_args
        assert args[0] == "add_torch_dry_demo_fields"
        assert "apply" not in kwargs
        assert kwargs["tenant"] == "torch-thc"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tag_passes_ids_and_apply(self, mock_call):
        resp = self.client.post(
            "/internal/cron/tag-torch-dry-demos",
            {"ids": "1152,1156", "apply": "true"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        args, kwargs = mock_call.call_args
        assert args[0] == "tag_torch_dry_demos"
        assert kwargs["ids"] == "1152,1156"
        assert kwargs["apply"] is True

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_tag_command_error_is_400(self, mock_call):
        from django.core.management.base import CommandError

        mock_call.side_effect = CommandError("--ids is required")
        resp = self.client.post("/internal/cron/tag-torch-dry-demos", HTTP_X_CRON_SECRET=VALID_SECRET)
        assert resp.status_code == 400
        assert resp.json()["error"] == "bad-request"


CLIENT_WEEKLY_DIGEST_URL = "/internal/cron/send-client-weekly-digest"


@pytest.mark.django_db
class TestSendClientWeeklyDigestOnlyEmail:
    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_only_email_defaults_to_dry_run(self, mock_call):
        resp = Client().post(
            f"{CLIENT_WEEKLY_DIGEST_URL}?tenant=17",
            {"only_email": "collin@torchenterprise.com", "as_of": "2026-10-05T14:42:28Z"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 200
        assert resp.json()["dry_run"] is True
        args = mock_call.call_args[0]
        assert "--dry-run" in args
        assert args[args.index("--only-email") + 1] == "collin@torchenterprise.com"
        assert args[args.index("--as-of") + 1] == "2026-10-05T14:42:28Z"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_only_email_explicit_send(self, mock_call):
        resp = Client().post(
            f"{CLIENT_WEEKLY_DIGEST_URL}?tenant=17&dry_run=false",
            {"only_email": "collin@torchenterprise.com"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.json()["dry_run"] is False
        assert "--dry-run" not in mock_call.call_args[0]

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_only_email_requires_tenant(self, mock_call):
        resp = Client().post(
            CLIENT_WEEKLY_DIGEST_URL,
            {"only_email": "collin@torchenterprise.com"},
            HTTP_X_CRON_SECRET=VALID_SECRET,
        )
        assert resp.status_code == 400
        mock_call.assert_not_called()


@pytest.mark.django_db
class TestResendRecentSendsView:
    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_lists_only_matching_recipient_across_pages(self):
        pages = [
            {
                "data": [
                    {"id": "a1", "to": ["Collin@TorchEnterprise.com"], "subject": "Torch THC: week of Sep 28 – Oct 5",
                     "created_at": "2026-10-07 15:05:00", "last_event": "delivered"},
                    {"id": "a2", "to": ["john@torchdrinks.com"], "subject": "other", "created_at": "x", "last_event": "sent"},
                ],
                "has_more": True,
            },
            {"data": [{"id": "a3", "to": ["nobody@x.com"], "subject": "s", "created_at": "y", "last_event": "sent"}],
             "has_more": False},
        ]
        with patch("digest.management.commands.resend_recent_sends.resend.Emails.list", side_effect=pages) as lst:
            resp = Client().post(
                "/internal/cron/resend-recent-sends",
                {"recipient": "collin@torchenterprise.com", "pages": "3"},
                HTTP_X_CRON_SECRET=VALID_SECRET,
            )
        assert resp.status_code == 200
        log = resp.json()["log"]
        assert "id=a1" in log and "last_event=delivered" in log
        assert "a2" not in log and "a3" not in log
        assert "Scanned 3 recent emails; 1 to collin@torchenterprise.com." in log
        assert lst.call_args_list[1][0][0]["after"] == "a2"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_requires_secret(self):
        resp = Client().post("/internal/cron/resend-recent-sends", {"recipient": "a@b.com"})
        assert resp.status_code == 401


CATCH_UPS = {
    "read-missed-recap-comments": ("read_missed_recap_comments", ("--max-seconds", "600")),
    "read-tagged-shelf-photos": ("read_tagged_shelf_photos", ()),
}


@pytest.mark.django_db
@pytest.mark.parametrize("slug", CATCH_UPS)
class TestManualCatchUps:
    """Paid catch-ups that somebody starts by hand."""

    @pytest.fixture(autouse=True)
    def _secret(self, settings):
        settings.INTERNAL_CRON_SECRET = VALID_SECRET

    def _post(self, slug, data=None, secret=VALID_SECRET):
        with patch("digest.cron_views.call_command") as call:
            resp = Client(enforce_csrf_checks=True).post(
                f"/internal/cron/{slug}", data or {}, HTTP_X_CRON_SECRET=secret
            )
        return resp, [c.args for c in call.call_args_list]

    def test_needs_the_secret(self, slug):
        resp, calls = self._post(slug, {"apply": "true"}, secret="wrong")
        assert resp.status_code == 401 and calls == []

    @pytest.mark.parametrize("apply", [None, "", "1", "yes", "True", "false", "on"])
    def test_only_counts_unless_apply_is_exactly_true(self, slug, apply):
        resp, calls = self._post(slug, {} if apply is None else {"apply": apply})
        assert resp.status_code == 200 and resp.json()["applied"] is False
        assert len(calls) == 1 and "--apply" not in calls[0]

    def test_apply_runs_a_small_batch_for_one_brand(self, slug):
        command, extra = CATCH_UPS[slug]
        resp, calls = self._post(slug, {"apply": "true", "tenant": "12", "limit": "9999"})
        assert resp.status_code == 200 and resp.json()["applied"] is True
        assert calls == [(command, "--limit", "50", "--tenant", "12", "--apply", *extra)]

        _resp, calls = self._post(slug, {"apply": "true"})
        assert calls == [(command, "--limit", "20", "--apply", *extra)]

    @pytest.mark.parametrize("bad", [{"tenant": "acme"}, {"tenant": "0"}, {"limit": "-5"}])
    def test_a_typing_mistake_reads_nothing(self, slug, bad):
        resp, calls = self._post(slug, {"apply": "true", **bad})
        assert resp.status_code == 400 and calls == []

    def test_nothing_starts_it_on_a_schedule(self, slug):
        from pathlib import Path

        from django.conf import settings

        from digest.management.commands.check_cron_health import EXPECTED_MAX_HOURS

        root = Path(settings.BASE_DIR)
        workflow = (root / ".github" / "workflows" / f"{slug}.yml").read_text()
        assert "workflow_dispatch:" in workflow
        assert "schedule:" not in workflow and "cron:" not in workflow
        assert slug not in (root / "scripts" / "sync_cloud_scheduler.py").read_text()
        assert slug not in EXPECTED_MAX_HOURS


@pytest.mark.django_db
@override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
def test_comment_catch_up_reads_empty_ones_again_only_when_asked():
    with patch("digest.cron_views.call_command") as call:
        for value in ("1", "true"):
            Client().post(
                "/internal/cron/read-missed-recap-comments",
                {"retry_empty": value},
                HTTP_X_CRON_SECRET=VALID_SECRET,
            )
    first, second = (c.args for c in call.call_args_list)
    assert "--retry-empty" not in first and "--retry-empty" in second
