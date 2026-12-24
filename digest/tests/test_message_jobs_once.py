"""Jobs that email or text people: a second run stands down while one works."""

from unittest.mock import patch

from django.db import connection
from django.test import Client
import psycopg
import pytest

from digest.models import CronRun

pytestmark = pytest.mark.django_db(transaction=True)

MESSAGE_JOBS = [
    "abuse-usage-watch",
    "ambassador-job-reminders",
    "audit-tenant-onboarding",
    "inventory-ops-alerts",
    "noshow-cascade",
    "recap-data-health",
    "send-client-weekly-digest",
    "send-document-expiry-reminders",
    "send-open-shift-alerts",
    "send-scheduled-client-reports",
    "send-weekly-buyer-digest",
    "shift-confirmations",
    "shift-ops-tick",
    "weekly-mileage-report",
]


DRY = "dry_run=true"
HAND_RUNS = [
    ("abuse-usage-watch", DRY),
    ("ambassador-job-reminders", DRY),
    ("audit-tenant-onboarding", ""),
    ("inventory-ops-alerts", DRY),
    ("noshow-cascade", DRY),
    ("recap-data-health", "email=false"),
    ("recap-data-health", "tenant_slug=one-brand"),
    ("send-client-weekly-digest", DRY),
    ("send-client-weekly-digest", "tenant=1"),
    ("send-document-expiry-reminders", DRY),
    ("send-executive-summary", DRY),
    ("send-open-shift-alerts", DRY),
    ("send-scheduled-client-reports", DRY),
    ("send-scheduled-client-reports", "tenant=1"),
    ("send-weekly-buyer-digest", DRY),
    ("send-weekly-buyer-digest", "tenant=1"),
    ("shift-confirmations", DRY),
    ("shift-ops-tick", DRY),
    ("weekly-mileage-report", DRY),
    ("weekly-mileage-report", "week_ending=2026-12-13"),
]


def _post(job, query):
    return Client().post(
        f"/internal/cron/{job}?{query}", headers={"X-Cron-Secret": "key"}
    )


@pytest.fixture
def other_server(settings):
    settings.INTERNAL_CRON_SECRET = "key"
    params = connection.get_connection_params()
    with psycopg.connect(**params, autocommit=True) as server:
        yield server


@pytest.mark.parametrize("job", MESSAGE_JOBS)
def test_a_second_run_stands_down_and_says_so(job, other_server, settings):
    settings.JOB_ANSWERS_PRIVATE = True
    other_server.execute(
        "SELECT pg_advisory_lock(hashtext(%s))", [f"spark:cron:{job}"]
    )
    response = _post(job, "notify=true")
    assert response.status_code == 409
    assert response.json()["ok"] is False and response.json()["locked"] is True
    # It did nothing, so it is not the job's last run.
    assert not CronRun.objects.filter(name=job).exists()


@pytest.mark.parametrize(("job", "query"), HAND_RUNS)
def test_a_hand_run_does_not_hold_up_the_schedule(job, query, other_server):
    free = []

    def work(*args, **kwargs):
        lock = [f"spark:cron:{job}"]
        free.append(
            other_server.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))", lock
            ).fetchone()[0]
        )
        other_server.execute("SELECT pg_advisory_unlock_all()")
        return {}

    with (
        patch("digest.cron_views.call_command", side_effect=work),
        patch("pilot.cron_views.call_command", side_effect=work),
        patch("timeclock.cron.call_command", side_effect=work),
        patch("staffing.cron.evaluate_noshow_cascades", side_effect=work),
        patch("utils.abuse.detection.detect", side_effect=work),
    ):
        response = _post(job, query)

    assert response.status_code == 200
    assert free and all(free)


def test_a_step_that_stood_down_is_not_recorded_as_a_run(other_server):
    other_server.execute(
        "SELECT pg_advisory_lock(hashtext('spark:cron:send-open-shift-alerts'))"
    )
    with (
        patch("digest.cron_views.call_command"),
        patch("timeclock.cron.call_command"),
        patch("staffing.cron.evaluate_noshow_cascades", return_value={}),
    ):
        response = _post("shift-ops-tick", "")
    assert response.status_code == 500
    assert response.json()["failed"] == ["send-open-shift-alerts"]
    runs = set(CronRun.objects.values_list("name", flat=True))
    assert "send-open-shift-alerts" not in runs
    assert {"shift-ops-tick", "ambassador-job-reminders", "noshow-cascade"} <= runs


@pytest.mark.parametrize(
    ("minutes", "left_out"),
    [
        (0, set()),
        # The offers may take four minutes, so they need the most time.
        (5, {"send-open-shift-alerts"}),
        (8.5, {"send-open-shift-alerts", "no-show-alerts", "clock-links"}),
    ],
)
def test_the_shift_tick_starts_no_step_it_has_no_time_for(
    minutes, left_out, settings, monkeypatch
):
    settings.INTERNAL_CRON_SECRET = "key"
    clock, started = [0.0], []
    monkeypatch.setattr("digest.cron_views.time.monotonic", lambda: clock[0])

    def command(name, *args, **kwargs):
        started.append(name)

    def late_shifts(*args, **kwargs):
        clock[0] += minutes * 60
        return {}

    with (
        patch("digest.cron_views.call_command", side_effect=command),
        patch("timeclock.cron.call_command", side_effect=command),
        patch("staffing.cron.evaluate_noshow_cascades", side_effect=late_shifts),
    ):
        response = _post("shift-ops-tick", "")

    assert response.status_code == 200
    # Texts about a shift that starts soon do not wait for the offers.
    assert started[:3] == [
        "send_ambassador_job_reminders", "send_shift_sms", "send_event_confirmations"
    ]
    assert set(response.json()["not_started"]) == left_out
    # So the health check sees a step that never gets its turn.
    runs = set(CronRun.objects.values_list("name", flat=True))
    assert not runs & left_out
    assert ("clock-links" in runs) == ("clock-links" not in left_out)


def test_the_shift_tick_says_how_many_messages_each_step_sent(settings):
    settings.INTERNAL_CRON_SECRET = "key"
    settings.JOB_ANSWERS_PRIVATE = True
    logs = {
        "send_ambassador_job_reminders": "  Casey B: sent\ndone. total_sent=3",
        "send_open_shift_alerts": "open-shift alerts: alerted 12 BA(s) across 1 open shift(s)",
        "send_shift_sms": "shift sms: sent 2, failed 1 (1 will retry)",
        "send_no_show_alerts": "flagged 1 row(s) as possible no-shows.",
        "clock_links": "sync: 4 rows",
    }

    def command(name, *args, stdout, **kwargs):
        if name == "send_event_confirmations":
            raise RuntimeError("casey@example.com was refused")
        stdout.write(logs[name])

    with (
        patch("digest.cron_views.call_command", side_effect=command),
        patch("timeclock.cron.call_command", side_effect=command),
        patch(
            "staffing.cron.evaluate_noshow_cascades",
            return_value={"messages_sent": 6, "alert_uuids": ["x"]},
        ),
    ):
        response = Client().post(
            "/internal/cron/shift-ops-tick", headers={"X-Cron-Secret": "key"}
        )

    assert response.status_code == 500
    answer = response.json()
    assert answer["sent"] == {
        "ambassador_job_reminders": 3,
        "send_open_shift_alerts": 12,
        "shift_sms": 2,
        "send_event_confirmations": None,
        "noshow_cascade": 6,
        "no_show_alerts": 0,
        "clock_links": 0,
    }
    assert "casey" not in response.content.decode().lower()
