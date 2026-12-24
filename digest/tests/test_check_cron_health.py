"""Tests for the cron staleness watchdog (`check_cron_health`).

Covers the decision logic (overdue / errored / healthy / never-seen),
the per-cron throttle, dry-run safety and the email staff get. The mailer +
Ignite-recipient resolver are patched so no real email is smoked.
"""

from __future__ import annotations

import datetime
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import Client, RequestFactory
from django.utils import timezone

from digest.cron_core import locked_answer
from digest.management.commands.check_cron_health import (
    EXPECTED_MAX_HOURS,
    failed_sheet_copies,
)
from digest.models import CronRun
from digest.stopped_jobs import JOB_NAMES
from digest.urls import _heartbeat
from tenants.models import Role, Tenant
from utils.send_once import NotAccepted


@pytest.fixture
def capture_alert(monkeypatch):
    """Patch the alert rails: fake Ignite recipients + a send_now spy.
    Returns the emails that were handed over (one per digest email)."""
    import tenants.support
    from utils.mailer import Mailer

    calls: list = []

    def send_now(mailer):
        calls.append(mailer.envelope())
        return True

    monkeypatch.setattr(
        tenants.support,
        "_resolve_ignite_recipients",
        lambda: ["ops@igniteproductions.co", "someone@a-client.example"],
    )
    monkeypatch.setattr(Mailer, "send_now", send_now)
    return calls


@pytest.fixture
def clock(monkeypatch):
    """Noon Pacific on a Tuesday. ``clock(hours)`` moves it on."""
    time = {"now": datetime.datetime(2026, 12, 22, 20, 0, tzinfo=datetime.timezone.utc)}
    monkeypatch.setattr(timezone, "now", lambda: time["now"])

    def later(hours):
        time["now"] += datetime.timedelta(hours=hours)

    return later


def _run(**flags) -> str:
    out = StringIO()
    args = []
    if flags.get("dry_run"):
        args.append("--dry-run")
    if flags.get("alert_never_seen"):
        args.append("--alert-never-seen")
    if "throttle_hours" in flags:
        args += ["--throttle-hours", str(flags["throttle_hours"])]
    call_command("check_cron_health", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
class TestCheckCronHealth:
    def _seed(self, name, *, hours_ago, ok, alerted_hours_ago=None):
        now = timezone.now()
        return CronRun.objects.create(
            name=name,
            last_run_at=now - datetime.timedelta(hours=hours_ago),
            last_status=200 if ok else 500,
            last_ok=ok,
            run_count=1,
            last_alerted_at=(
                now - datetime.timedelta(hours=alerted_hours_ago)
                if alerted_hours_ago is not None
                else None
            ),
        )

    def test_overdue_and_errored_alert_healthy_ignored(self, capture_alert):
        # shift-sms cadence is 1h → 5h ago is overdue.
        overdue = self._seed("shift-sms", hours_ago=5, ok=True)
        # shift-confirmations recent but last run errored (non-2xx).
        errored = self._seed("shift-confirmations", hours_ago=0.2, ok=False)
        # export-ld-summary cadence 25h → 2h ago is healthy.
        healthy = self._seed("export-ld-summary", hours_ago=2, ok=True)

        out = _run()

        assert len(capture_alert) == 1  # one digest email dispatched
        overdue.refresh_from_db()
        errored.refresh_from_db()
        healthy.refresh_from_db()
        assert overdue.last_alerted_at is not None
        assert errored.last_alerted_at is not None
        assert healthy.last_alerted_at is None  # healthy never stamped
        assert "shift-sms" in out
        assert "shift-confirmations" in out

    def test_dry_run_sends_nothing(self, capture_alert):
        row = self._seed("shift-sms", hours_ago=10, ok=True)
        out = _run(dry_run=True)
        assert len(capture_alert) == 0
        row.refresh_from_db()
        assert row.last_alerted_at is None
        assert "DRY-RUN" in out

    def test_throttle_suppresses_repeat(self, capture_alert):
        # Overdue, but alerted 1h ago and throttle is 12h → suppressed.
        self._seed(
            "shift-sms", hours_ago=10, ok=True, alerted_hours_ago=1
        )
        _run(throttle_hours=12)
        assert len(capture_alert) == 0

    def test_throttle_window_elapsed_realerts(self, capture_alert):
        # Overdue and last alert was 20h ago (> 12h throttle) → re-alerts.
        self._seed(
            "shift-sms", hours_ago=10, ok=True, alerted_hours_ago=20
        )
        _run(throttle_hours=12)
        assert len(capture_alert) == 1

    def test_never_seen_not_alerted_by_default(self, capture_alert):
        # No CronRun rows at all → nothing to alert on by default.
        out = _run()
        assert len(capture_alert) == 0
        assert "never-seen" in out  # reported, just not alerted

    def test_never_seen_alerts_when_opted_in(self, capture_alert):
        _run(alert_never_seen=True)
        # Every watched cron is missing → one digest with all of them.
        assert len(capture_alert) == 1

    # ---------- What the email says ----------

    def test_the_email_names_the_job_and_its_times_in_plain_words(self, capture_alert, clock):
        self._seed("shift-sms", hours_ago=5, ok=True)
        self._seed("shift-confirmations", hours_ago=1, ok=False)
        _run()
        [mail] = capture_alert
        assert mail.to_emails == ["ops@igniteproductions.co"]  # the company's own only
        assert mail.subject == "[Spark] 2 scheduled jobs are not working"
        for text in (
            "<b>Shift reminder texts and missing-recap texts</b>",
            "Last ran Tue, Dec 22, 7:00 AM. Should have run again by Tue, Dec 22, 8:00 AM.",
            "<b>Asking ambassadors to confirm tomorrow&#x27;s shift</b>",
            "Last ran Tue, Dec 22, 11:00 AM, and that run failed."
            " Runs again by Tue, Dec 22, 2:00 PM.",
            "/system-health'",
        ):
            assert text in mail.html

    def test_every_watched_job_has_a_plain_name(self):
        assert JOB_NAMES.keys() == EXPECTED_MAX_HOURS.keys()

    # ---------- One email a day ----------

    def test_staff_get_one_email_a_day_while_something_is_wrong(self, capture_alert, clock):
        self._seed("shift-sms", hours_ago=5, ok=True)
        _run(throttle_hours=0)
        self._seed("clock-links", hours_ago=5, ok=True)
        clock(6)
        assert "Staff already got today's email" in _run(throttle_hours=0)
        assert len(capture_alert) == 1
        clock(18)
        _run()
        assert [m.subject for m in capture_alert[1:]] == [
            "[Spark] 2 scheduled jobs are not working"
        ]

    def test_staff_hear_once_that_a_job_works_again(self, capture_alert, clock):
        row = self._seed("shift-sms", hours_ago=5, ok=True)
        _run()
        clock(24)
        CronRun.objects.filter(pk=row.pk).update(last_run_at=timezone.now())
        _run()
        mail = capture_alert[1]
        assert mail.subject == "[Spark] 1 job works again"
        assert "Last ran Wed, Dec 23, 12:00 PM." in mail.html
        assert "What to do" not in mail.html
        clock(0.5)
        _run()
        clock(23.5)
        CronRun.objects.filter(pk=row.pk).update(last_run_at=timezone.now())
        _run()
        assert len(capture_alert) == 2

    def test_a_job_that_came_back_long_ago_is_not_news(self, capture_alert):
        self._seed("shift-sms", hours_ago=0.1, ok=True, alerted_hours_ago=24 * 8)
        _run()
        assert capture_alert == []

    # ---------- What is not a failure, and what is ----------

    def test_a_run_that_stood_down_is_not_a_failure(self, capture_alert):
        row = self._seed("shift-sms", hours_ago=0.1, ok=True)
        _heartbeat("shift-sms", lambda request: locked_answer())(RequestFactory().post("/"))
        _run()
        row.refresh_from_db()
        assert row.last_ok and capture_alert == []

    def test_a_refused_email_fails_the_run_and_is_sent_by_the_next(
        self, capture_alert, monkeypatch, settings
    ):
        from utils.mailer import Mailer

        settings.INTERNAL_CRON_SECRET = "key"
        row = self._seed("shift-sms", hours_ago=5, ok=True)
        with monkeypatch.context() as refused:
            refused.setattr(Mailer, "send_now", lambda self: False)
            with pytest.raises(NotAccepted):
                _run()
            answer = Client().post(
                "/internal/cron/check-cron-health", headers={"X-Cron-Secret": "key"}
            )
        assert answer.status_code == 500
        row.refresh_from_db()
        assert row.last_alerted_at is None
        _run()
        assert len(capture_alert) == 1

    def test_an_email_with_nobody_to_go_to_fails_the_run(self, monkeypatch):
        monkeypatch.setattr(
            "tenants.support._resolve_ignite_recipients", lambda: ["someone@a-client.example"]
        )
        self._seed("shift-sms", hours_ago=5, ok=True)
        with pytest.raises(CommandError, match="No company address"):
            _run()


# ---------- Copies to a brand's Google Sheet ----------


@pytest.mark.django_db(transaction=True)
def test_a_failed_sheet_copy_is_named_while_it_is_new(capture_alert, clock):
    owner = get_user_model().objects.create(
        username="owner", role=Role.objects.create(name="Staff", slug="staff")
    )

    def brand(name, *, hours_ago, error="Quota exceeded for user 12345"):
        Tenant.objects.create(
            name=name,
            created_by=owner,
            linked_sheet_last_sync_at=timezone.now() - datetime.timedelta(hours=hours_ago),
            linked_sheet_last_sync_error=error,
        )

    brand("Sample <Tea>", hours_ago=2)
    brand("Old Failure", hours_ago=48)
    brand("Fine Again", hours_ago=2, error="")
    brand("[ARCHIVED] Gone", hours_ago=2)
    _run()
    [mail] = capture_alert
    assert mail.subject == "[Spark] 1 sheet copy failed"
    assert "Sample &lt;Tea&gt;, Tue, Dec 22, 10:00 AM" in mail.html
    for left_out in ("Old Failure", "Fine Again", "Gone", "Quota"):
        assert left_out not in mail.html


def test_the_sheet_copy_query_compiles():
    sql, _ = failed_sheet_copies(timezone.now()).query.get_compiler("default").as_sql()
    assert "linked_sheet_last_sync_at" in sql
