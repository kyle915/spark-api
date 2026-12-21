"""Unit tests for M2: R4 infra (Cloud Scheduler sync, ignore files) and custom domain settings."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from django.test import SimpleTestCase

from scripts import sync_cloud_scheduler

BASE_DIR = Path(__file__).resolve().parents[2]
SYNC_SCRIPT = BASE_DIR / "scripts" / "sync_cloud_scheduler.py"
WORKFLOWS_DIR = BASE_DIR / ".github" / "workflows"


def _strip_yaml_comments(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _discover_scheduled_workflows() -> dict[str, dict]:
    """Return {workflow_filename: {crons, slugs}} for every active GHA schedule."""
    found: dict[str, dict] = {}
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        non_comment = _strip_yaml_comments(path.read_text())
        if not re.search(r"(?m)^  schedule:\s*$", non_comment):
            continue
        crons = re.findall(
            r"""(?m)^\s*-\s*cron:\s*['"]([^'"]+)['"]""",
            non_comment,
        )
        slugs = sorted(set(re.findall(r"/internal/cron/([a-z0-9-]+)", non_comment)))
        found[path.name] = {"crons": crons, "slugs": slugs}
    return found


def _parse_ignore_file(path: Path) -> list[str]:
    patterns: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _match_ignore(rel_path: str, patterns: list[str]) -> bool:
    """Evaluate gitignore/dockerignore style rules with `!` negation support."""
    rel = rel_path[2:] if rel_path.startswith("./") else rel_path.lstrip("/")
    parts = rel.split("/")
    ignored = False
    for raw_pat in patterns:
        negate = raw_pat.startswith("!")
        pat = raw_pat[1:] if negate else raw_pat
        is_dir = pat.endswith("/")
        pat_clean = pat.rstrip("/")
        matched = False

        if pat_clean.startswith("**/"):
            suffix = pat_clean[3:]
            if "/" not in suffix:
                if is_dir:
                    matched = any(fnmatch.fnmatch(p, suffix) for p in parts[:-1])
                else:
                    matched = fnmatch.fnmatch(parts[-1], suffix)
            else:
                matched = fnmatch.fnmatch(rel, pat_clean) or any(
                    fnmatch.fnmatch("/".join(parts[i:]), pat_clean[3:])
                    for i in range(len(parts))
                )
        elif "/" in pat_clean:
            if is_dir:
                matched = rel == pat_clean or rel.startswith(pat_clean + "/")
            else:
                matched = fnmatch.fnmatch(rel, pat_clean)
        else:
            if is_dir:
                matched = any(fnmatch.fnmatch(p, pat_clean) for p in parts[:-1]) or (
                    len(parts) == 1 and fnmatch.fnmatch(parts[0], pat_clean)
                )
            else:
                matched = fnmatch.fnmatch(parts[-1], pat_clean) or fnmatch.fnmatch(
                    rel, pat_clean
                )

        if matched:
            ignored = not negate
    return ignored


class TestCloudSchedulerSyncParity(SimpleTestCase):
    """Verify scheduled-workflow parity, cron expressions, query params, flags, and retry policy."""

    def test_scheduled_jobs_match_all_34_active_github_workflows(self):
        workflows = _discover_scheduled_workflows()
        # Four GHA schedules intentionally paused on main & develop (manual
        # dispatch / Cloud Scheduler specs remain intact).
        paused_gha_workflows = {
            "check-cron-health.yml": "check-cron-health",
            "daily-admin-digest.yml": "send-admin-digest",
            "daily-new-gig-digest.yml": "send-new-gig-digest",
            "daily-recap-reminders.yml": "send-recap-reminders",
        }
        self.assertEqual(len(workflows), 45)
        self.assertTrue(set(workflows.keys()).isdisjoint(paused_gha_workflows.keys()))

        # 54 Cloud Scheduler jobs = 49 workflow-backed (45 active GHA + 4 paused GHA)
        # + 2 additional sales-assist renewal jobs (sharing sales-assist.yml)
        # + 3 Cloud Scheduler-native crons
        # (check-pilot-lifecycle, generate-faq-proposals, send-overdue-invoice-reminders).
        self.assertEqual(len(sync_cloud_scheduler.SCHEDULED_JOBS), 54)
        by_workflow: dict[str, list[sync_cloud_scheduler.CronJobSpec]] = {}
        for job in sync_cloud_scheduler.SCHEDULED_JOBS:
            if job.workflow_file:
                by_workflow.setdefault(job.workflow_file, []).append(job)
        self.assertEqual(
            set(by_workflow.keys()),
            set(workflows.keys()) | set(paused_gha_workflows.keys()),
        )

        # 51 unique /internal/cron/* endpoints (48 from workflows + 3 scheduler-native).
        workflow_slugs = {s for info in workflows.values() for s in info["slugs"]}
        workflow_slugs.update(paused_gha_workflows.values())
        workflow_slugs.add("refresh-product-knowledge")
        scheduler_native_slugs = {
            "check-pilot-lifecycle",
            "generate-faq-proposals",
            "send-overdue-invoice-reminders",
        }
        spec_slugs = {job.slug for job in sync_cloud_scheduler.SCHEDULED_JOBS}
        self.assertEqual(len(workflow_slugs), 48)
        self.assertEqual(len(spec_slugs), 51)
        self.assertEqual(spec_slugs, workflow_slugs | scheduler_native_slugs)

        for wf_name, info in workflows.items():
            specs = by_workflow[wf_name]
            if wf_name == "refresh-product-knowledge.yml":
                self.assertEqual(len(specs), 1)
                spec = specs[0]
                self.assertEqual(spec.slug, "refresh-product-knowledge")
                self.assertEqual(info["crons"], ["0 9 * * 1"])
                self.assertEqual(spec.schedule, "0 9 * * 1")
            elif wf_name == "sales-assist.yml":
                self.assertEqual(len(specs), 3)
                for spec in specs:
                    self.assertEqual([spec.slug], info["slugs"], wf_name)
                    self.assertIn(spec.schedule, info["crons"], wf_name)
            elif wf_name == "daily-retail-rollup.yml":
                self.assertEqual(len(specs), 1)
                spec = specs[0]
                self.assertEqual([spec.slug], info["slugs"], wf_name)
                self.assertEqual(
                    info["crons"],
                    ["0 19 * * *", "0 20 * * *", "0 21 * * *"],
                )
                self.assertEqual(spec.schedule, "0 19,20,21 * * *")
            else:
                self.assertEqual(len(specs), 1, wf_name)
                spec = specs[0]
                self.assertEqual([spec.slug], info["slugs"], wf_name)
                self.assertEqual(len(info["crons"]), 1, wf_name)
                self.assertEqual(spec.schedule, info["crons"][0], wf_name)

    def test_shared_and_conditional_query_parameters(self):
        by_id = {job.job_id: job for job in sync_cloud_scheduler.SCHEDULED_JOBS}

        monthly = by_id["monthly-client-drafts"]
        monthly_qs = parse_qs(urlparse(monthly.build_uri("https://example.run.app")).query)
        self.assertEqual(monthly_qs, {"period": ["month"], "dry_run": ["false"]})

        weekly = by_id["weekly-client-summaries"]
        weekly_qs = parse_qs(urlparse(weekly.build_uri("https://example.run.app")).query)
        self.assertEqual(
            weekly_qs, {"dry_run": ["false"], "lookback_weeks": ["4"]}
        )

        rollup = by_id["daily-retail-rollup"]
        rollup_qs = parse_qs(urlparse(rollup.build_uri("https://example.run.app")).query)
        self.assertEqual(
            rollup_qs,
            {"dry_run": ["false"], "not_before": ["12"], "not_after": ["14"]},
        )

        walkin = by_id["link-walkin-recaps-to-requests"]
        walkin_qs = parse_qs(urlparse(walkin.build_uri("https://example.run.app")).query)
        self.assertEqual(walkin_qs["apply"], ["true"])
        self.assertEqual(walkin_qs["tenant_slug"], ["famus-energy"])

        onboarding = by_id["audit-tenant-onboarding"]
        onboarding_qs = parse_qs(
            urlparse(onboarding.build_uri("https://example.run.app")).query
        )
        self.assertEqual(onboarding_qs, {"execute": ["false"], "notify": ["true"]})

    def test_create_vs_update_commands_headers_and_retry_backoff(self):
        spec = next(
            j for j in sync_cloud_scheduler.SCHEDULED_JOBS if j.job_id == "brand-insights"
        )
        create_cmd = sync_cloud_scheduler.build_scheduler_command(
            spec,
            action="create",
            project="spark-479222",
            location="us-central1",
            base_url="https://spark-api-new-490085168610.us-central1.run.app/",
            secret="super-secret-value",
        )
        update_cmd = sync_cloud_scheduler.build_scheduler_command(
            spec,
            action="update",
            project="spark-479222",
            location="us-central1",
            base_url="https://spark-api-new-490085168610.us-central1.run.app/",
            secret="super-secret-value",
        )

        self.assertIn("--headers=X-Cron-Secret=super-secret-value", create_cmd)
        self.assertNotIn("--update-headers=X-Cron-Secret=super-secret-value", create_cmd)
        self.assertIn("--update-headers=X-Cron-Secret=super-secret-value", update_cmd)
        self.assertNotIn("--headers=X-Cron-Secret=super-secret-value", update_cmd)

        for cmd in (create_cmd, update_cmd):
            self.assertIn("--http-method=POST", cmd)
            self.assertIn("--time-zone=Etc/UTC", cmd)
            self.assertIn("--attempt-deadline=900s", cmd)
            self.assertIn("--max-retry-attempts=3", cmd)
            self.assertIn("--max-retry-duration=300s", cmd)
            self.assertIn("--min-backoff=10s", cmd)
            self.assertIn("--max-backoff=120s", cmd)
            self.assertIn("--max-doublings=4", cmd)

        redacted = " ".join(
            sync_cloud_scheduler.redact_command(create_cmd, "super-secret-value")
        )
        self.assertIn("X-Cron-Secret=<REDACTED>", redacted)
        self.assertNotIn("super-secret-value", redacted)

    def test_format_gcloud_header_arg_escaping_and_delimiter_selection(self):
        # Plain secrets (including `=` padding without `,` or `^`) stay unescaped.
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "hex123"),
            "X-Cron-Secret=hex123",
        )
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "abc123=="),
            "X-Cron-Secret=abc123==",
        )

        # Comma and caret secrets pick the first unused candidate delimiter.
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "abc,def"),
            "^@^X-Cron-Secret=abc,def",
        )
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "abc,def=1"),
            "^@^X-Cron-Secret=abc,def=1",
        )
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "^abc,def^=1"),
            "^@^X-Cron-Secret=^abc,def^=1",
        )
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "^leading"),
            "^@^X-Cron-Secret=^leading",
        )
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", "a@b,c"),
            "^|^X-Cron-Secret=a@b,c",
        )
        self.assertEqual(
            sync_cloud_scheduler._format_gcloud_header_arg(
                "X-Cron-Secret", "a@|:;~!#%&_,c"
            ),
            "^+^X-Cron-Secret=a@|:;~!#%&_,c",
        )

        # Exhausting the entire candidate pool raises a clear ValueError.
        exhausted = sync_cloud_scheduler._GCLOUD_HEADER_DELIM_CANDIDATES + ",^"
        with self.assertRaises(ValueError):
            sync_cloud_scheduler._format_gcloud_header_arg("X-Cron-Secret", exhausted)

    def test_build_scheduler_command_escapes_special_secrets_and_redacts(self):
        spec = next(
            j for j in sync_cloud_scheduler.SCHEDULED_JOBS if j.job_id == "brand-insights"
        )
        cases = (
            ("abc,def", "^@^X-Cron-Secret=abc,def"),
            ("abc,def=1", "^@^X-Cron-Secret=abc,def=1"),
            ("^abc,def^=1", "^@^X-Cron-Secret=^abc,def^=1"),
            ("a@b|c:d,e=1", "^;^X-Cron-Secret=a@b|c:d,e=1"),
        )
        for secret, expected_entry in cases:
            for action, flag_prefix in (
                ("create", "--headers="),
                ("update", "--update-headers="),
            ):
                cmd = sync_cloud_scheduler.build_scheduler_command(
                    spec,
                    action=action,
                    project="spark-479222",
                    location="us-central1",
                    base_url="https://spark-api-new-490085168610.us-central1.run.app",
                    secret=secret,
                )
                expected_flag = f"{flag_prefix}{expected_entry}"
                self.assertIn(expected_flag, cmd)

                redacted_args = sync_cloud_scheduler.redact_command(cmd, secret)
                joined = " ".join(redacted_args)
                self.assertNotIn(secret, joined)
                self.assertIn(f"{flag_prefix}^", joined)
                self.assertIn("X-Cron-Secret=<REDACTED>", joined)

    @staticmethod
    def _find_gcloud_sdk_lib_paths() -> list[str]:
        if importlib.util.find_spec("googlecloudsdk") is not None:
            return []
        candidates: list[Path] = []
        gcloud_bin = shutil.which("gcloud")
        if gcloud_bin:
            candidates.append(Path(gcloud_bin).resolve().parents[1] / "lib")
        candidates.extend(
            [
                Path("/opt/homebrew/share/google-cloud-sdk/lib"),
                Path("/usr/lib/google-cloud-sdk/lib"),
                Path("/usr/local/share/google-cloud-sdk/lib"),
            ]
        )
        for lib_dir in candidates:
            if (lib_dir / "googlecloudsdk" / "calliope" / "arg_parsers.py").exists():
                paths = [str(lib_dir)]
                third_party = lib_dir / "third_party"
                if third_party.is_dir():
                    paths.append(str(third_party))
                return paths
        return []

    def test_gcloud_arg_dict_parses_emitted_header_values_intact(self):
        sdk_paths = self._find_gcloud_sdk_lib_paths()
        if not sdk_paths and importlib.util.find_spec("googlecloudsdk") is None:
            self.skipTest("googlecloudsdk.calliope.arg_parsers not installed")

        spec = next(
            j for j in sync_cloud_scheduler.SCHEDULED_JOBS if j.job_id == "brand-insights"
        )
        secrets = [
            "simple-hex-secret",
            "abc123==",
            "abc,def",
            "abc,def=1",
            "^abc,def^=1",
            "a@b|c:d,e=1",
        ]
        emitted_values: list[tuple[str, str]] = []
        for secret in secrets:
            for action, prefix in (("create", "--headers="), ("update", "--update-headers=")):
                cmd = sync_cloud_scheduler.build_scheduler_command(
                    spec,
                    action=action,
                    project="spark-479222",
                    location="us-central1",
                    base_url="https://spark-api-new-490085168610.us-central1.run.app",
                    secret=secret,
                )
                header_arg = next(a for a in cmd if a.startswith(prefix))
                emitted_values.append((secret, header_arg[len(prefix) :]))

        probe = (
            "import json, sys\n"
            "from googlecloudsdk.calliope import arg_parsers\n"
            "parser = arg_parsers.ArgDict()\n"
            "cases = json.loads(sys.argv[1])\n"
            "for secret, raw_val in cases:\n"
            "    parsed = dict(parser(raw_val))\n"
            "    assert parsed == {'X-Cron-Secret': secret}, (secret, raw_val, parsed)\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            env = os.environ.copy()
            env["CLOUDSDK_CONFIG"] = tmpdir
            if sdk_paths:
                existing_pp = env.get("PYTHONPATH", "")
                env["PYTHONPATH"] = os.pathsep.join(
                    sdk_paths + ([existing_pp] if existing_pp else [])
                )
            proc = subprocess.run(
                [sys.executable, "-c", probe, json.dumps(emitted_values)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestCloudSchedulerSyncCLI(SimpleTestCase):
    """Test --dry-run offline safety, --apply create/update branching, and secret handling."""

    def _make_fake_gcloud(self, tmpdir: str, *, existing_names: list[str], list_rc: int = 0) -> Path:
        log_path = Path(tmpdir) / "calls.jsonl"
        script = Path(tmpdir) / "gcloud"
        existing_json = json.dumps([{"name": n} for n in existing_names])
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"log_path = {str(log_path)!r}\n"
            "args = sys.argv[1:]\n"
            "with open(log_path, 'a') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "if args[:3] == ['scheduler', 'jobs', 'list']:\n"
            f"    if {list_rc} != 0:\n"
            "        sys.stderr.write('ERROR: not authenticated\\n')\n"
            f"        sys.exit({list_rc})\n"
            f"    print({existing_json!r})\n"
            "    sys.exit(0)\n"
            "if args[:4] == ['secrets', 'versions', 'access', 'latest']:\n"
            "    print('secret-from-sm')\n"
            "    sys.exit(0)\n"
            "if args[:3] in (['scheduler', 'jobs', 'create'], ['scheduler', 'jobs', 'update']):\n"
            "    sys.exit(0)\n"
            "sys.exit(0)\n"
        )
        script.chmod(0o755)
        return log_path

    def test_dry_run_handles_offline_gcloud_and_unset_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = self._make_fake_gcloud(tmpdir, existing_names=[], list_rc=1)
            env = os.environ.copy()
            env.pop("INTERNAL_CRON_SECRET", None)
            env["PATH"] = f"{tmpdir}:{env.get('PATH', '')}"

            p1 = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--dry-run"],
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            p2 = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT)],
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(p1.stdout, p2.stdout)
            self.assertIn("Summary [DRY-RUN]: total=54 create=54 update=0", p1.stdout)
            calls = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertTrue(all(c[:3] == ["scheduler", "jobs", "list"] for c in calls))

    def test_apply_requires_secret_when_unset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self._make_fake_gcloud(tmpdir, existing_names=[])
            env = os.environ.copy()
            env.pop("INTERNAL_CRON_SECRET", None)
            env["PATH"] = f"{tmpdir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--apply"],
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Missing cron secret", proc.stderr)

    def test_apply_updates_existing_creates_missing_and_redacts_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            existing = [
                "projects/spark-479222/locations/us-central1/jobs/activation-autopilot",
                "projects/spark-479222/locations/us-central1/jobs/monthly-client-drafts",
            ]
            log_path = self._make_fake_gcloud(tmpdir, existing_names=existing)
            env = os.environ.copy()
            env["INTERNAL_CRON_SECRET"] = "top-secret-cron-token-xyz"
            env["PATH"] = f"{tmpdir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--apply"],
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Summary [APPLY]: total=54 create=52 update=2", proc.stdout)
            self.assertNotIn("top-secret-cron-token-xyz", proc.stdout)
            self.assertNotIn("top-secret-cron-token-xyz", proc.stderr)
            self.assertIn("X-Cron-Secret=<REDACTED>", proc.stdout)

            calls = [json.loads(line) for line in log_path.read_text().splitlines()]
            create_calls = [c for c in calls if c[:3] == ["scheduler", "jobs", "create"]]
            update_calls = [c for c in calls if c[:3] == ["scheduler", "jobs", "update"]]
            self.assertEqual(len(create_calls), 52)
            self.assertEqual(len(update_calls), 2)
            self.assertTrue(
                any("--headers=X-Cron-Secret=top-secret-cron-token-xyz" in c for c in create_calls)
            )
            self.assertTrue(
                any(
                    "--update-headers=X-Cron-Secret=top-secret-cron-token-xyz" in c
                    for c in update_calls
                )
            )

    def test_apply_can_read_secret_from_secret_manager_and_redacts_it(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = self._make_fake_gcloud(tmpdir, existing_names=[])
            env = os.environ.copy()
            env.pop("INTERNAL_CRON_SECRET", None)
            env["PATH"] = f"{tmpdir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SYNC_SCRIPT),
                    "--apply",
                    "--secret-name=INTERNAL_CRON_SECRET",
                ],
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("secret-from-sm", proc.stdout)
            calls = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertTrue(
                any(c[:4] == ["secrets", "versions", "access", "latest"] for c in calls)
            )

    def test_apply_with_comma_and_caret_secret_escapes_headers_and_redacts(self):
        secret = "^abc,def^=1"
        with tempfile.TemporaryDirectory() as tmpdir:
            existing = [
                "projects/spark-479222/locations/us-central1/jobs/activation-autopilot",
            ]
            log_path = self._make_fake_gcloud(tmpdir, existing_names=existing)
            env = os.environ.copy()
            env["INTERNAL_CRON_SECRET"] = secret
            env["PATH"] = f"{tmpdir}:{env.get('PATH', '')}"

            proc = subprocess.run(
                [sys.executable, str(SYNC_SCRIPT), "--apply"],
                cwd=str(BASE_DIR),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Summary [APPLY]: total=54 create=53 update=1", proc.stdout)
            self.assertNotIn(secret, proc.stdout)
            self.assertNotIn(secret, proc.stderr)
            self.assertIn("^@^X-Cron-Secret=<REDACTED>", proc.stdout)

            calls = [json.loads(line) for line in log_path.read_text().splitlines()]
            create_calls = [c for c in calls if c[:3] == ["scheduler", "jobs", "create"]]
            update_calls = [c for c in calls if c[:3] == ["scheduler", "jobs", "update"]]
            self.assertEqual(len(create_calls), 53)
            self.assertEqual(len(update_calls), 1)
            self.assertTrue(
                all(f"--headers=^@^X-Cron-Secret={secret}" in c for c in create_calls)
            )
            self.assertTrue(
                all(
                    f"--update-headers=^@^X-Cron-Secret={secret}" in c
                    for c in update_calls
                )
            )

    def test_manual_sync_workflow_exists_and_is_dispatch_only(self):
        wf = WORKFLOWS_DIR / "sync-cloud-scheduler.yml"
        self.assertTrue(wf.exists())
        text = wf.read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("\n  schedule:", text)
        self.assertIn("scripts/sync_cloud_scheduler.py", text)


class TestIgnoreRulesAndRuntimeFiles(SimpleTestCase):
    """Verify explicit .gcloudignore / .dockerignore rules without #!include."""

    def test_no_include_gitignore_and_gcloudignore_keeps_dockerignore(self):
        gcloud_raw = (BASE_DIR / ".gcloudignore").read_text()
        docker_raw = (BASE_DIR / ".dockerignore").read_text()
        self.assertNotIn("#!include", gcloud_raw)
        self.assertNotIn("#!include", docker_raw)

        gcloud_patterns = _parse_ignore_file(BASE_DIR / ".gcloudignore")
        self.assertFalse(_match_ignore(".dockerignore", gcloud_patterns))

    def test_exclusion_and_runtime_inclusion_parity(self):
        excluded = [
            ".git/HEAD",
            ".gitignore",
            ".github/workflows/deploy-cloud-run.yml",
            ".venv/bin/python",
            "venv/lib/python3.13/site.py",
            "config/__pycache__/settings.cpython-313.pyc",
            "utils/tests/test_r4_infra_and_domain.py",
            "recaps/tests.py",
            "recaps/test_pdf.py",
            "utils/foo_tests.py",
            "conftest.py",
            "pytest.ini",
            ".pytest_cache/README.md",
            ".ruff_cache/CACHEDIR.TAG",
            "db.sqlite3",
            "tmp/scratch.txt",
            ".env",
            ".env.from-prod",
            "events/data/secret.local.json",
            "keys/prod.pem",
            "config/my-serviceAccount.json",
            "config/google-credentials.json",
            "config/spark-firebase-adminsdk-123.json",
            "fly.toml",
            "docs/architecture.md",
            "media/products/test.png",
            "README.md",
            "schema_clients.graphql",
            ".DS_Store",
        ]
        included = [
            "Dockerfile",
            "pyproject.toml",
            "uv.lock",
            "scripts/entrypoint.sh",
            "scripts/sync_cloud_scheduler.py",
            "manage.py",
            "config/settings.py",
            "recaps/templates/recaps/pdf.html",
            "tenants/static/tenants/spark_logo.png",
            "recaps/migrations/0001_initial.py",
            "events/management/commands/seed.py",
            ".env.example",
        ]

        for fname in (".gcloudignore", ".dockerignore"):
            patterns = _parse_ignore_file(BASE_DIR / fname)
            for rel in excluded:
                self.assertTrue(
                    _match_ignore(rel, patterns),
                    f"{fname} did not ignore {rel}",
                )
            for rel in included:
                self.assertFalse(
                    _match_ignore(rel, patterns),
                    f"{fname} unexpectedly ignored runtime path {rel}",
                )


class TestCustomDomainSettings(SimpleTestCase):
    """Verify ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS, and PUBLIC_API_BASE_URL behavior."""

    def _eval_settings(self, extra_env: dict[str, str], unset: tuple[str, ...] = ()) -> dict:
        env = os.environ.copy()
        env.update(
            {
                "SECRET_KEY": "test-secret",
                "DEBUG": "false",
                "DATABASE_URL": "sqlite:///:memory:",
                "DJANGO_SETTINGS_MODULE": "config.settings",
            }
        )
        for key in unset:
            env.pop(key, None)
        env.update(extra_env)

        code = (
            "import json, django; django.setup(); "
            "from django.conf import settings; "
            "print(json.dumps({"
            "'ALLOWED_HOSTS': settings.ALLOWED_HOSTS, "
            "'CSRF_TRUSTED_ORIGINS': settings.CSRF_TRUSTED_ORIGINS, "
            "'PUBLIC_API_BASE_URL': settings.PUBLIC_API_BASE_URL"
            "}))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_allowed_hosts_defensive_merge_and_wildcard_preservation(self):
        explicit = self._eval_settings(
            {"ALLOWED_HOSTS": "example.com"},
            unset=("CSRF_TRUSTED_ORIGINS", "PUBLIC_API_BASE_URL"),
        )
        self.assertEqual(
            explicit["ALLOWED_HOSTS"],
            [
                "example.com",
                "api.igniteproductions.co",
                "mcp.igniteproductions.co",
                "spark-api-new-490085168610.us-central1.run.app",
            ],
        )
        self.assertEqual(
            explicit["CSRF_TRUSTED_ORIGINS"],
            [
                "https://api.igniteproductions.co",
                "https://admin.igniteproductions.co",
                "https://client.igniteproductions.co",
                "https://spark-api-new-490085168610.us-central1.run.app",
            ],
        )
        self.assertEqual(
            explicit["PUBLIC_API_BASE_URL"],
            "https://api.igniteproductions.co",
        )

        wildcard = self._eval_settings({"ALLOWED_HOSTS": "*"})
        self.assertEqual(wildcard["ALLOWED_HOSTS"], ["*"])

    def test_csrf_trusted_origins_merges_env_list_without_duplicates(self):
        merged = self._eval_settings(
            {
                "ALLOWED_HOSTS": "api.igniteproductions.co",
                "CSRF_TRUSTED_ORIGINS": "https://staging.igniteproductions.co,https://api.igniteproductions.co",
                "PUBLIC_API_BASE_URL": "https://staging-api.igniteproductions.co",
            }
        )
        self.assertEqual(
            merged["CSRF_TRUSTED_ORIGINS"],
            [
                "https://staging.igniteproductions.co",
                "https://api.igniteproductions.co",
                "https://admin.igniteproductions.co",
                "https://client.igniteproductions.co",
                "https://spark-api-new-490085168610.us-central1.run.app",
            ],
        )
        self.assertEqual(
            merged["PUBLIC_API_BASE_URL"],
            "https://staging-api.igniteproductions.co",
        )

    def test_deploy_cloud_run_workflow_sets_public_api_base_url_and_keeps_run_app_checks(self):
        wf = (WORKFLOWS_DIR / "deploy-cloud-run.yml").read_text()
        self.assertIn(
            '"PUBLIC_API_BASE_URL": "https://api.igniteproductions.co"',
            wf,
        )
        self.assertIn(
            '"CLOUD_TASKS_HANDLER_BASE_URL": "https://spark-api-new-490085168610.us-central1.run.app"',
            wf,
        )
        self.assertIn(
            "https://spark-api-new-490085168610.us-central1.run.app/api/v483927/graphql/spark",
            wf,
        )
