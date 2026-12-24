"""``scripts/sync_cloud_scheduler.py``: named jobs only, previews, no key."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings

from digest.cron_google_auth import GOOGLE_SIGNED_ENDPOINTS
from digest.management.commands.check_cron_health import EXPECTED_MAX_HOURS
from recaps.management.commands.prebuild_feedback_themes import MAX_BUILDS
from scripts import sync_cloud_scheduler as sync

BASE_DIR = Path(__file__).resolve().parents[2]
SCRIPT = BASE_DIR / "scripts" / "sync_cloud_scheduler.py"
JOB_PATH = "projects/p/locations/l/jobs/"


@pytest.fixture
def run(tmp_path):
    """Run the script against a stand-in ``gcloud`` that records its calls."""
    log = tmp_path / "calls.jsonl"

    def _run(*args, existing=None, list_fails=False, fail_on=""):
        log.write_text("")
        listing = json.dumps(
            [{"name": JOB_PATH + n, "state": st} for n, st in (existing or {}).items()]
        )
        fake = tmp_path / "gcloud"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            f"open({str(log)!r}, 'a').write(json.dumps(args) + '\\n')\n"
            "if args[:3] == ['scheduler', 'jobs', 'list']:\n"
            f"    if {list_fails!r}:\n"
            "        sys.exit('ERROR: not signed in')\n"
            f"    print({listing!r})\n"
            f"elif {fail_on!r} and {fail_on!r} in args:\n"
            "    sys.exit('ERROR: quota')\n"
        )
        fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
        env["INTERNAL_CRON_SECRET"] = "the-all-purpose-key"
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        assert "the-all-purpose-key" not in proc.stdout + proc.stderr + str(calls)
        assert not any(c[0] == "secrets" for c in calls)
        changes = [c for c in calls if c[:3] != ["scheduler", "jobs", "list"]]
        return proc, changes

    return _run


def _values(field: str, last: int) -> set[int]:
    out: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        low, _, high = (f"0-{last}" if span == "*" else span).partition("-")
        out.update(range(int(low), int(high or low) + 1, int(step or 1)))
    return out


def _starts(schedule: str, number_of_days: int = 8) -> list[datetime]:
    """Every start from a day that is a Monday and the 1st, so weekly and
    monthly jobs are in the first eight days too."""
    minutes, hours, days, _, weekdays = schedule.split()
    first = datetime(2027, 2, 1)
    assert first.weekday() == 0
    return [
        day + timedelta(hours=hour, minutes=minute)
        for day in (first + timedelta(days=n) for n in range(number_of_days))
        if day.day in _values(days, 31) and day.isoweekday() % 7 in _values(weekdays, 6)
        for hour in sorted(_values(hours, 23))
        for minute in sorted(_values(minutes, 59))
    ]


def test_no_names_prints_an_overview_and_calls_nothing(run):
    proc, changes = run()
    assert proc.returncode == 0, proc.stderr
    assert changes == []
    ready, _, staying = proc.stdout.partition("Staying where they are:")
    assert "auto-clock-out" in ready and "auto-clock-out" not in staying
    assert "daily-admin-digest" in staying and "stopped on purpose" in staying
    assert proc.stdout.rstrip().endswith("Nothing was changed.")


@pytest.mark.parametrize("flag", ["--apply", "--pause", "--resume", "--delete"])
def test_acting_without_names_is_refused(run, flag):
    for args in ((flag,), (flag, "--group", "all"), (flag, "--group", "first", "--jobs", "x")):
        proc, changes = run(*args)
        assert proc.returncode != 0
        assert changes == []


def test_preview_shows_the_exact_commands_and_changes_nothing(run):
    names = "auto-clock-out,read-recap-receipts"
    preview, changes = run("--jobs", names, existing={"auto-clock-out": "PAUSED"})
    assert preview.returncode == 0, preview.stderr
    assert changes == []
    assert "[UPDATE] auto-clock-out (now PAUSED)" in preview.stdout
    assert "[CREATE] read-recap-receipts" in preview.stdout

    _, changes = run("--jobs", names, "--apply", existing={"auto-clock-out": "PAUSED"})
    shown = [ln for ln in preview.stdout.splitlines() if ln.startswith("  + ")]
    assert shown == [f"  + {sync.shlex.join(['gcloud', *c])}" for c in changes]


def test_preview_works_signed_out_but_apply_does_not(run):
    proc, _ = run("--jobs", "auto-clock-out", list_fails=True)
    assert proc.returncode == 0
    assert "Could not read which jobs exist" in proc.stdout
    proc, changes = run("--jobs", "auto-clock-out", "--apply", list_fails=True)
    assert proc.returncode == 1
    assert changes == []


def test_apply_touches_only_the_named_job(run):
    proc, changes = run("--jobs", "auto-clock-out", "--apply")
    assert proc.returncode == 0, proc.stderr
    call, paused = changes
    assert paused[:4] == ["scheduler", "jobs", "pause", "auto-clock-out"]
    assert call[:5] == ["scheduler", "jobs", "create", "http", "auto-clock-out"]
    assert "--schedule=14 * * * *" in call
    assert "--attempt-deadline=120s" in call
    assert "--max-retry-attempts=1" in call
    assert f"--oidc-service-account-email={sync.DEFAULT_SERVICE_ACCOUNT}" in call
    assert f"--oidc-token-audience={sync.DEFAULT_BASE_URL}" in call
    assert not any("header" in arg.lower() for arg in call)


def test_a_new_job_starts_only_when_told_to(run):
    """Created paused; an update leaves it as it is; a failed pause says so."""
    _, changes = run("--jobs", "auto-clock-out", "--apply", existing={"auto-clock-out": "PAUSED"})
    assert [c[2] for c in changes] == ["update"]
    _, changes = run(
        "--jobs", "auto-clock-out", "--resume", "--apply", existing={"auto-clock-out": "PAUSED"}
    )
    assert [c[2] for c in changes] == ["resume"]
    proc, changes = run(
        "--jobs", "auto-clock-out,build-recap-decks", "--apply", fail_on="pause"
    )
    assert proc.returncode == 1
    assert "auto-clock-out was created but NOT paused" in proc.stderr
    assert [c[2] for c in changes] == ["create", "pause"]


def test_a_group_takes_its_own_jobs_and_never_restarts_a_replaced_one(run):
    for group in sync.group_names():
        jobs = {j: p for j, p in sync.GOOGLE_JOBS.items() if p.group == group}
        replaced = [j for j, p in jobs.items() if p.replaced_by]
        proc, changes = run("--group", group, "--apply")
        named = [c[4] for c in changes if c[2] == "create"]
        assert named == [j for j in jobs if j not in replaced]
        assert [c[3] for c in changes if c[2] == "pause"] == named
        assert all(f"[REPLACED] {j}" in proc.stdout for j in replaced)

        _, changes = run("--group", group, "--resume", "--apply", existing=dict.fromkeys(jobs, "PAUSED"))
        assert [c[3] for c in changes] == named
        _, changes = run("--group", group, "--pause", "--apply", existing=dict.fromkeys(jobs, "ENABLED"))
        assert [c[3] for c in changes] == list(jobs)


def test_the_ten_minute_job_takes_over_from_the_clock_links_job(run):
    """Both may run for a while: same minutes, one lock (see the switch-over
    test in digest/tests/test_scheduler_double_runs.py)."""
    old, new = sync.GOOGLE_JOBS["clock-links-sync"], sync.GOOGLE_JOBS["shift-ops-tick"]
    assert old.replaced_by == "shift-ops-tick"
    assert _starts(old.schedule) == _starts(new.schedule)
    # By name it still starts: that is the way back.
    proc, changes = run(
        "--jobs", "clock-links-sync", "--resume", "--apply", existing={"clock-links-sync": "PAUSED"}
    )
    assert proc.returncode == 0 and [c[2] for c in changes] == ["resume"]


@pytest.mark.parametrize("args", [("--group", "shifts"), ("--jobs", "shift-ops-tick")])
@pytest.mark.parametrize("action", ["--pause", "--delete"])
def test_stopping_the_ten_minute_job_says_how_to_start_the_old_one(run, args, action):
    way_back = "--jobs clock-links-sync --resume --apply"
    for old in ({}, {"clock-links-sync": "PAUSED"}):
        for apply in ((), ("--apply",)):
            proc, _ = run(*args, action, *apply, existing={"shift-ops-tick": "ENABLED", **old})
            assert proc.returncode == 0
            assert way_back in proc.stdout.splitlines()[-1]
            assert ("--jobs clock-links-sync --apply" in proc.stdout) == (not old)
    proc, _ = run(
        *args, action, "--apply",
        existing={"shift-ops-tick": "ENABLED", "clock-links-sync": "ENABLED"},
    )
    assert way_back not in proc.stdout


def test_the_ten_minute_job_has_time_to_finish():
    """The last step it may start still ends before Google stops waiting."""
    from ambassadors.management.commands.send_open_shift_alerts import MAX_SECONDS
    from digest.cron_views import (
        TICK_LAST_START_OFFERS_SECONDS,
        TICK_LAST_START_SECONDS,
    )

    deadline = sync.GOOGLE_JOBS["shift-ops-tick"].attempt_deadline_s
    assert TICK_LAST_START_OFFERS_SECONDS + MAX_SECONDS < deadline
    assert TICK_LAST_START_SECONDS < deadline


@pytest.mark.parametrize(
    "name",
    [
        "daily-admin-digest",
        "daily-retail-rollup",
        "send-overdue-invoice-reminders",
        "sales-assist",
        "ai-batch-overnight",
        "no-such-job",
    ],
)
def test_one_refused_name_refuses_the_whole_request(run, name):
    proc, changes = run("--jobs", f"auto-clock-out,{name}", "--apply")
    assert proc.returncode == 1
    assert f"{name}: " in proc.stderr
    assert changes == []


@pytest.mark.parametrize("action", ["pause", "resume", "delete"])
def test_pause_resume_delete_only_named_jobs_that_exist(run, action):
    existing = {"auto-clock-out": "ENABLED", "build-recap-decks": "ENABLED"}
    args = ("--jobs", "auto-clock-out,read-recap-receipts", f"--{action}")
    proc, changes = run(*args, existing=existing)
    assert proc.returncode == 0 and changes == []
    proc, changes = run(*args, "--apply", existing=existing)
    assert proc.returncode == 0, proc.stderr
    assert "[SKIP] read-recap-receipts: not on Google" in proc.stdout
    (call,) = changes
    assert call[:4] == ["scheduler", "jobs", action, "auto-clock-out"]


def test_stops_at_the_first_failure(run):
    proc, changes = run(
        "--jobs", "auto-clock-out,read-recap-receipts", "--apply", fail_on="auto-clock-out"
    )
    assert proc.returncode == 1
    assert "quota" in proc.stderr
    assert len(changes) == 1


def test_no_two_jobs_start_in_the_same_minute():
    taken: dict[datetime, str] = {}
    for job_id, plan in sync.GOOGLE_JOBS.items():
        if plan.replaced_by:
            continue  # it stops when the other one runs
        for start in _starts(plan.schedule):
            assert start not in taken, f"{job_id} and {taken[start]} at {start:%H:%M}"
            taken[start] = job_id


def test_every_attempt_ends_before_the_next_run_starts():
    for job_id, plan in sync.GOOGLE_JOBS.items():
        starts = _starts(plan.schedule)
        attempts = plan.retries + 1
        worst_s = attempts * plan.attempt_deadline_s + plan.retries * sync.RETRY_WAIT_S
        assert plan.attempt_deadline_s <= 900, job_id  # Cloud Run's own limit
        for start, after in zip(starts, starts[1:]):
            assert worst_s < (after - start).total_seconds(), job_id


def test_ai_jobs_at_their_limits_stay_below_the_daily_pause():
    """High estimates per call, not bills. Receipts: three times the busiest
    day of December 2026. Themes: as many summaries as one run may write."""
    known = sync._catalogue()

    def runs(job_id: str) -> int:
        return len([s for s in _starts(sync.GOOGLE_JOBS[job_id].schedule) if s.day == 1])

    def limit(job_id: str, name: str) -> int:
        return int(dict(known[job_id].query_params)[name])

    day = {
        "tag-recap-photos": limit("tag-recap-photos", "max_calls") * 0.0035,
        "score-recap-photos": limit("score-recap-photos", "max_photos") * 0.0035,
        "read-shelf-photos": limit("read-shelf-photos", "limit") * 0.004,
        "prebuild-feedback-themes": MAX_BUILDS * 0.03,
        "tag-consumer-mentions": limit("tag-consumer-mentions", "max_calls") * 0.011,
        "propose-recap-retailers": limit("propose-recap-retailers", "limit") * 0.0015,
        "geocode-account-map": limit("geocode-account-map", "limit") * 0.0035,
    }
    total = sum(per_run * runs(job_id) for job_id, per_run in day.items())
    total += 54 * 0.006  # receipts
    total += 0.13 + 0.15 + 0.12  # weekly and monthly drafts, insights
    assert total < 0.85 * settings.OPENAI_DAILY_SPEND_WARN_USD, total


def test_plans_and_server_allow_list_match():
    known = sync._catalogue()
    planned: dict[str, list[dict[str, str]]] = {}
    for job_id in sync.GOOGLE_JOBS:
        spec = known[job_id]
        assert len(dict(spec.query_params)) == len(spec.query_params), job_id
        planned.setdefault(spec.slug, []).append(dict(spec.query_params))
    assert planned == {slug: list(s) for slug, s in GOOGLE_SIGNED_ENDPOINTS.items()}


def test_deploy_accepts_the_account_and_audience_the_script_uses():
    deploy = (BASE_DIR / ".github/workflows/deploy-cloud-run.yml").read_text()
    assert f'"CRON_GOOGLE_SERVICE_ACCOUNT": "{sync.DEFAULT_SERVICE_ACCOUNT}"' in deploy
    assert f'"CRON_GOOGLE_AUDIENCE": "{sync.DEFAULT_BASE_URL}"' in deploy


def test_every_job_has_a_plan_or_a_reason():
    assert not sync.GOOGLE_JOBS.keys() & sync.LEFT_ON_GITHUB.keys()
    assert sync.GOOGLE_JOBS.keys() | sync.LEFT_ON_GITHUB.keys() == sync._catalogue().keys()


@pytest.mark.parametrize(
    "job_id",
    [
        "check-pilot-lifecycle",
        "daily-admin-digest",
        "daily-retail-rollup",
        "generate-faq-proposals",
        "send-overdue-invoice-reminders",
    ],
)
def test_a_job_the_owner_keeps_off_cannot_be_started(run, job_id):
    for action in ((), ("--resume",)):
        proc, changes = run("--jobs", job_id, *action, "--apply")
        assert proc.returncode == 1 and changes == []
        assert "the owner keeps it off" in proc.stderr


def _hours_at(schedule: str, zone: str, day: datetime) -> list[str]:
    """Start times on the first run day from ``day`` on, on the clock there."""
    minutes, hours, *_ = schedule.split()
    return [
        f"{datetime(day.year, day.month, day.day, h, m, tzinfo=timezone.utc).astimezone(ZoneInfo(zone)):%H:%M}"
        for h in sorted(_values(hours, 23))
        for m in sorted(_values(minutes, 59))
    ]


def test_what_a_client_does_not_get_today_starts_only_on_its_own_name(run):
    """The monthly emails have never gone out, and a shelf alert goes to a
    brand. Each waits for the owner in a group of its own, and GitHub does not
    send the monthly ones on the 1st either."""
    waiting = {
        "monthly": ["send-scheduled-client-reports", "monthly-executive-snapshot"],
        "shelf": ["read-shelf-photos"],
    }
    for group, jobs in waiting.items():
        assert [j for j, p in sync.GOOGLE_JOBS.items() if p.group == group] == jobs
    _, changes = run("--group", "clients", "--apply")
    assert not {c[4] for c in changes if c[2] == "create"} & set(sum(waiting.values(), []))
    known = sync._catalogue()
    for job_id in waiting["monthly"]:
        workflow = BASE_DIR / ".github/workflows" / known[job_id].workflow_file
        text = workflow.read_text()
        assert "\n  workflow_dispatch:" in text and "cron:" not in text, job_id
        # A click on "Run workflow" practises, unless somebody says otherwise.
        assert "inputs.dry_run || 'true'" in text, job_id
        dry_run = text.split("\n      dry_run:")[1].split("options:")[0]
        assert 'default: "true"' in dry_run, job_id


def test_the_message_jobs_keep_their_time_of_day():
    """The nearest free minute to today's GitHub time, and the same days."""
    known = sync._catalogue()
    for job_id in (
        "abuse-usage-watch", "audit-tenant-onboarding", "client-weekly-digest",
        "daily-document-expiry-reminders", "inventory-ops-alerts",
        "monthly-executive-snapshot", "recap-data-health", "saved-view-digests",
        "send-scheduled-client-reports", "shift-confirmations", "walkup-draft-reminders",
        "weekly-buyer-digest", "weekly-executive-summary", "weekly-mileage-report",
    ):
        old = known[job_id].schedule.split()
        new = sync.GOOGLE_JOBS[job_id].schedule.split()
        assert new[2:] == old[2:], job_id
        first = _values(new[1], 23) if new[1] == "*" else {min(_values(new[1], 23))}
        assert first == _values(old[1], 23), job_id
        assert abs(int(new[0]) - int(old[0])) <= 3, (job_id, new[0], old[0])


def test_staff_hear_about_a_stopped_job_in_the_morning():
    schedule = sync.GOOGLE_JOBS["check-cron-health"].schedule
    assert schedule.endswith(" * * *")
    winter = _hours_at(schedule, "America/Los_Angeles", datetime(2027, 1, 4))
    summer = _hours_at(schedule, "America/Los_Angeles", datetime(2027, 7, 5))
    assert (winter, summer) == (["07:33"], ["08:33"])


def test_the_health_check_watches_every_job_google_starts():
    """No false alarm: each limit is above the job's longest wait in a year.
    Nothing missed: a job that stopped is over its limit within an hour of the
    next start, or after two or three missed starts for the frequent ones."""
    known = sync._catalogue()
    schedules: dict[str, list[str]] = {}
    for job_id, plan in sync.GOOGLE_JOBS.items():
        schedules.setdefault(known[job_id].slug, []).append(plan.schedule)
    # It cannot report itself; the ten-minute job runs these six.
    schedules.pop("check-cron-health")
    for step in (
        "ambassador-job-reminders", "clock-links", "noshow-cascade",
        "send-event-confirmations", "send-open-shift-alerts", "shift-sms",
    ):
        schedules[step] = schedules["shift-ops-tick"]
    still_on_github = {"sales-assist"}
    assert EXPECTED_MAX_HOURS.keys() == schedules.keys() | still_on_github

    for slug, plans in schedules.items():
        starts = sorted(s for plan in plans for s in _starts(plan, 400))
        wait = max(b - a for a, b in zip(starts, starts[1:])).total_seconds() / 3600
        limit = EXPECTED_MAX_HOURS[slug]
        assert wait < limit, f"{slug}: false alarm after {wait:.1f}h, limit {limit}h"
        if slug == "read-shelf-photos":
            # GitHub starts it until the owner says yes to the group "shelf".
            # In December 2026 it left up to 20 hours between two starts.
            assert limit == 36
            continue
        assert limit <= max(wait + 1, 2, 3 * wait if wait < 7 else 0), f"{slug}: {wait:.1f}h, {limit}h"


def test_a_missed_daily_job_shows_the_next_morning():
    """Staff read it at about 7:30 AM; every daily job is over by then."""
    check = sync.GOOGLE_JOBS["check-cron-health"].schedule
    known = sync._catalogue()
    for job_id, plan in sync.GOOGLE_JOBS.items():
        ran, *more = _starts(plan.schedule)
        daily = [s - ran for s in more] == [timedelta(days=n) for n in range(1, 8)]
        if not daily or job_id == "check-cron-health":
            continue
        missed_until = min(c for c in _starts(check) if c > ran + timedelta(days=1))
        waited = (missed_until - ran).total_seconds() / 3600
        assert waited > EXPECTED_MAX_HOURS[known[job_id].slug], (job_id, waited)


def test_a_client_message_survives_one_failed_start():
    """A retry a minute later; the monthly ones also start again that day.
    Sending is recorded for each person, so nobody hears twice."""
    known = sync._catalogue()
    for job_id, plan in sync.GOOGLE_JOBS.items():
        if plan.group not in ("clients", "monthly"):
            continue
        assert plan.retries >= 1, job_id
        if known[job_id].schedule.split()[2] != "*":
            assert len(_starts(plan.schedule)) == 2, job_id
