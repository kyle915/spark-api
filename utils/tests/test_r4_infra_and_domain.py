"""Unit tests for M2: R4 infra (Cloud Scheduler sync, ignore files) and custom domain settings."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from django.test import SimpleTestCase

from scripts import sync_cloud_scheduler

BASE_DIR = Path(__file__).resolve().parents[2]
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
    """Verify scheduled-workflow parity, cron expressions, and query params."""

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

    def test_manual_sync_workflow_exists_and_is_dispatch_only(self):
        wf = WORKFLOWS_DIR / "sync-cloud-scheduler.yml"
        self.assertTrue(wf.exists())
        text = wf.read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("\n  schedule:", text)
        self.assertIn("scripts/sync_cloud_scheduler.py", text)
        # Google signs the requests, so the cron key stays out of this job.
        self.assertNotIn("INTERNAL_CRON_SECRET", text)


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
            "gha-creds-0123456789abcdef.json",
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
