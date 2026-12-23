"""``scripts/sync_cloud_scheduler.py``: named jobs only, previews, no key."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from digest.cron_google_auth import GOOGLE_SIGNED_ENDPOINTS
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


def _minutes(field: str) -> list[int]:
    out: list[int] = []
    for part in field.split(","):
        span, _, step = part.partition("/")
        low, _, high = ("0-59" if span == "*" else span).partition("-")
        out += range(int(low), int(high or low) + 1, int(step or 1))
    return sorted(out)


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
    proc, changes = run(flag)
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
    (call,) = changes
    assert call[:5] == ["scheduler", "jobs", "create", "http", "auto-clock-out"]
    assert "--schedule=14 * * * *" in call
    assert "--attempt-deadline=120s" in call
    assert "--max-retry-attempts=1" in call
    assert f"--oidc-service-account-email={sync.DEFAULT_SERVICE_ACCOUNT}" in call
    assert f"--oidc-token-audience={sync.DEFAULT_BASE_URL}" in call
    assert not any("header" in arg.lower() for arg in call)


@pytest.mark.parametrize(
    "name",
    [
        "daily-admin-digest",
        "daily-new-gig-digest",
        "daily-recap-reminders",
        "check-cron-health",
        "send-overdue-invoice-reminders",
        "shift-ops-tick",
        "shift-confirmations",
        "tag-recap-photos",
        "sheet-staffing-sync",
        "no-such-job",
    ],
)
def test_one_refused_name_refuses_the_whole_request(run, name):
    proc, changes = run("--jobs", f"auto-clock-out,{name}", "--apply")
    assert proc.returncode == 1
    assert f"{name}: " in proc.stderr
    assert changes == []


def test_a_waiting_job_needs_its_release(run):
    proc, changes = run(
        "--jobs", "sheet-staffing-sync", "--release", "sheet-staffing-sync", "--apply"
    )
    assert proc.returncode == 0, proc.stderr
    assert len(changes) == 1
    # Release never smuggles in a job that was not named, or one with no plan.
    assert run("--jobs", "auto-clock-out", "--release", "sheet-staffing-sync")[0].returncode == 1
    assert (
        run("--jobs", "tag-recap-photos", "--release", "tag-recap-photos", "--apply")[1] == []
    )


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


def test_pausing_a_waiting_job_needs_no_release(run):
    _, changes = run(
        "--jobs",
        "sheet-staffing-sync",
        "--pause",
        "--apply",
        existing={"sheet-staffing-sync": "ENABLED"},
    )
    assert len(changes) == 1


def test_stops_at_the_first_failure(run):
    proc, changes = run(
        "--jobs", "auto-clock-out,read-recap-receipts", "--apply", fail_on="auto-clock-out"
    )
    assert proc.returncode == 1
    assert "quota" in proc.stderr
    assert len(changes) == 1


def test_start_minutes_are_at_least_two_apart():
    starts: list[int] = []
    for plan in sync.GOOGLE_JOBS.values():
        minute, *rest = plan.schedule.split()
        assert rest == ["*", "*", "*", "*"]
        starts += _minutes(minute)
    starts.sort()
    gaps = [b - a for a, b in zip(starts, [*starts[1:], starts[0] + 60])]
    assert min(gaps) >= 2


def test_every_attempt_ends_before_the_next_run_starts():
    for job_id, plan in sync.GOOGLE_JOBS.items():
        starts = _minutes(plan.schedule.split()[0])
        gap_s = min(b - a for a, b in zip(starts, [*starts[1:], starts[0] + 60])) * 60
        attempts = plan.retries + 1
        worst_s = attempts * plan.attempt_deadline_s + plan.retries * sync.RETRY_WAIT_S
        assert worst_s < gap_s, job_id


def test_plans_and_server_allow_list_match():
    known = sync._catalogue()
    assert {known[job_id].slug for job_id in sync.GOOGLE_JOBS} == set(GOOGLE_SIGNED_ENDPOINTS)
    for job_id in sync.GOOGLE_JOBS:
        params = dict(known[job_id].query_params)
        required = GOOGLE_SIGNED_ENDPOINTS[known[job_id].slug]
        assert required.items() <= params.items(), job_id


def test_deploy_accepts_the_account_and_audience_the_script_uses():
    deploy = (BASE_DIR / ".github/workflows/deploy-cloud-run.yml").read_text()
    assert f'"CRON_GOOGLE_SERVICE_ACCOUNT": "{sync.DEFAULT_SERVICE_ACCOUNT}"' in deploy
    assert f'"CRON_GOOGLE_AUDIENCE": "{sync.DEFAULT_BASE_URL}"' in deploy


def test_every_frequent_job_has_a_plan_or_a_reason():
    planned_or_explained = sync.GOOGLE_JOBS.keys() | sync.LEFT_ON_GITHUB.keys()
    for spec in sync.SCHEDULED_JOBS:
        hour = spec.schedule.split()[1]
        runs_often = hour == "*" or (hour.startswith("*/") and int(hour[2:]) < 6)
        if runs_often:
            assert spec.job_id in planned_or_explained, spec.job_id
    assert not set(sync.GOOGLE_JOBS) & set(sync.LEFT_ON_GITHUB)
