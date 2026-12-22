"""Opaque-box E2E tests for Spark API Sprint R3 (Security Hardening) & R4 (GCP/Docker Infra).

Derived strictly from ORIGINAL_REQUEST.md (R3–R4), PROJECT.md interface contracts,
and TEST_INFRA.md Tiers 1–4.

Structure:
- Part A (Non-DB ``SimpleTestCase``): settings/upload caps, security headers
  (via isolated subprocess + DEBUG toggle), MultiFernet encryption & fallback,
  multi-stage Dockerfile, .gcloudignore/.dockerignore, fly-deploy disablement,
  and ``scripts/sync_cloud_scheduler.py --dry-run``.
  Runnable without Postgres, e.g.::

      SECRET_KEY=test-secret DEBUG=true ALLOWED_HOSTS='*' \\
      DATABASE_URL='sqlite:///:memory:' TEST_DATABASE_URL='sqlite:///:memory:' \\
      uv run pytest utils/tests/test_sprint_r3_r4_e2e.py -k "not DB" -q

- Part B (DB-backed ``@pytest.mark.django_db(transaction=True)``): all 4 GraphQL
  schemas' ``guardrail_extensions()`` & namespace isolation, HTTP & ASGI per-IP
  rate-limit middleware (including XFF parsing, DB fail-open, and Stripe webhook
  continuity), Connecteam >15MB GCS PDF flows, live security headers, DB-persisted
  ``GoogleCalendarConnection`` key rotation, and ``/internal/cron/*`` auth/CSRF.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import RequestDataTooBig
from django.db import DatabaseError, connection
from django.test import AsyncClient, Client, RequestFactory, SimpleTestCase, override_settings

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from tenants.models import GoogleCalendarConnection
from tenants.tests.base import BaseGraphQLTestCase
from utils.abuse import limiter
from utils.abuse.identity import clear_identity_cache
from utils.tests.recap_answers import add_signal_answer

BASE_DIR = Path(__file__).resolve().parents[2]

GRAPHQL_ENDPOINTS = {
    "clients": "/api/v615204/graphql/clients",
    "spark": "/api/v483927/graphql/spark",
    "ambassador": "/api/v839471/graphql/ambassadors",
    "mobile": "/api/v270986/graphql/mobile",
    "mobile_legacy": "/api/v348263/graphql/mobile",
}

# Authoritative unique cron slugs triggered by the 35 active GHA `schedule:`
# workflows (before M6 disables duplicate GHA schedule triggers).
EXPECTED_SCHEDULED_CRON_SLUGS = frozenset({
    "activation-autopilot",
    "audit-brand-group-sheet-config",
    "audit-tenant-onboarding",
    "auto-clock-out",
    "build-recap-decks",
    "check-cron-health",
    "export-ld-summary",
    "export-recaps-to-sheet",
    "generate-brand-insights",
    "generate-weekly-client-summaries",
    "geocode-account-map",
    "inventory-ops-alerts",
    "link-walkin-recaps-to-requests",
    "prebuild-feedback-themes",
    "process-pos-feed-drops",
    "read-shelf-photos",
    "recap-data-health",
    "recap-nudges",
    "refresh-product-knowledge",
    "sales-assist",
    "score-recap-photos",
    "send-admin-digest",
    "send-client-weekly-digest",
    "send-daily-retail-rollup",
    "send-document-expiry-reminders",
    "send-executive-summary",
    "send-monthly-executive-snapshots",
    "send-new-gig-digest",
    "send-payment-notifications",
    "send-recap-reminders",
    "send-saved-view-digests",
    "send-scheduled-client-reports",
    "send-weekly-buyer-digest",
    "shift-confirmations",
    "shift-ops-tick",
    "sync-tenant-to-sheet-incremental",
    "walkup-draft-reminders",
    "weekly-mileage-report",
})


def _codes(result) -> list[str]:
    return [((e.extensions or {}).get("code")) for e in (result.errors or [])]


def _graphql_error_codes(payload: dict) -> list[str | None]:
    return [((e.get("extensions") or {}).get("code")) for e in (payload.get("errors") or [])]


def _legacy_secret_fernet(secret_key: str) -> Fernet:
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _all_schemas():
    from config.schema_ambassador import schema_ambassador
    from config.schema_client import schema_clients
    from config.schema_mobile import schema_mobile
    from config.schema_spark import schema_spark

    return {
        "clients": (schema_clients, GRAPHQL_ENDPOINTS["clients"]),
        "spark": (schema_spark, GRAPHQL_ENDPOINTS["spark"]),
        "ambassador": (schema_ambassador, GRAPHQL_ENDPOINTS["ambassador"]),
        "mobile": (schema_mobile, GRAPHQL_ENDPOINTS["mobile"]),
    }


def _find_guardrail_extension_classes(schema) -> list[type]:
    from utils.abuse.graphql_extension import GuardrailsExtension

    found = []
    for ext in getattr(schema, "extensions", []) or []:
        cls = ext if isinstance(ext, type) else type(ext)
        if issubclass(cls, GuardrailsExtension):
            found.append(cls)
    return found


class _Ctx:
    def __init__(self, request):
        self.request = request

    def __getitem__(self, key):
        if key == "request":
            return self.request
        raise KeyError(key)


async def _run_schema(schema, path: str, query: str, *, variables=None, user=None,
                      xff: str | None = None, ua: str = "Mozilla/5.0 e2e-test"):
    from gqlauth.core.middlewares import USER_OR_ERROR_KEY

    extra = {"HTTP_USER_AGENT": ua}
    if xff:
        extra["HTTP_X_FORWARDED_FOR"] = xff
    req = RequestFactory().post(path, **extra)
    req.user = user or AnonymousUser()

    class _UOE:
        def __init__(self, u):
            self.user = u
            self.errors = None

    setattr(req, USER_OR_ERROR_KEY, _UOE(req.user))
    return await schema.execute(
        query,
        variable_values=variables,
        context_value=_Ctx(req),
    )


def _run_python_with_env(
    code: str,
    extra_env: dict[str, str],
    *,
    unset_keys: tuple[str, ...] = (),
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    for key in unset_keys:
        env.pop(key, None)
    env.setdefault("SECRET_KEY", "e2e-subprocess-secret")
    env.setdefault("ALLOWED_HOSTS", "*")
    env.setdefault("CORS_ALLOWED_ORIGINS", "http://localhost")
    env["DATABASE_URL"] = "sqlite:///:memory:"
    env["TEST_DATABASE_URL"] = "sqlite:///:memory:"
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BASE_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _parse_ignore_patterns(path: Path) -> list[str]:
    patterns = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _is_ignored(rel_path: str, patterns: list[str]) -> bool:
    """Evaluate .dockerignore / .gcloudignore style patterns against a relative POSIX path."""
    rel = rel_path.lstrip("/")
    parts = rel.split("/")
    ignored = False
    for pat in patterns:
        negate = pat.startswith("!")
        p = pat[1:].strip() if negate else pat
        if not p:
            continue
        dir_only = p.endswith("/")
        p_clean = p.strip("/")

        matched = False
        if "**" in p_clean:
            # Convert ** glob to regex
            regex_str = "^" + re.escape(p_clean).replace(r"\*\*/", "(?:.+/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
            if dir_only:
                regex_str += "(?:/.*)?$"
            else:
                regex_str += "(?:/.*)?$"
            matched = bool(re.match(regex_str, rel))
        elif "/" in p_clean:
            if dir_only:
                matched = rel == p_clean or rel.startswith(p_clean + "/") or fnmatch.fnmatch(rel, p_clean)
            else:
                matched = fnmatch.fnmatch(rel, p_clean) or any(
                    fnmatch.fnmatch("/".join(parts[:i]), p_clean) for i in range(1, len(parts) + 1)
                )
        else:
            # Basename / segment match (matches directory or file anywhere in tree)
            if dir_only:
                matched = any(fnmatch.fnmatch(seg, p_clean) for seg in parts[:-1]) or fnmatch.fnmatch(parts[0], p_clean)
                if len(parts) == 1 and fnmatch.fnmatch(parts[0], p_clean):
                    matched = True
            else:
                matched = any(fnmatch.fnmatch(seg, p_clean) for seg in parts) or fnmatch.fnmatch(rel, p_clean)

        if matched:
            ignored = not negate
    return ignored


def _allow_limiter_patches():
    """Patch limiter functions to fail-open/allow inside SimpleTestCase without touching DB."""
    ok = limiter.RateLimitResult(True, 1, 100, 60, 60)

    async def _ahit(*_args, **_kwargs):
        return ok

    async def _ahit_many(*_args, **_kwargs):
        return None

    return (
        mock.patch("utils.abuse.limiter.hit", return_value=ok),
        mock.patch("utils.abuse.limiter.hit_many", return_value=None),
        mock.patch("utils.abuse.limiter.ahit", side_effect=_ahit),
        mock.patch("utils.abuse.limiter.ahit_many", side_effect=_ahit_many),
    )


def _discover_public_rate_limit_settings(limit: int) -> dict[str, int | bool]:
    """Return overrides for any per-IP rate-limit settings exposed on django.conf.settings."""
    overrides: dict[str, int | bool] = {}
    for attr in dir(settings):
        if not attr.isupper():
            continue
        if attr in ("ABUSE_GUARDRAILS_ENABLED", "ABUSE_HTTP_RATE_LIMIT_ENABLED", "ABUSE_RATE_LIMIT_MIDDLEWARE_ENABLED"):
            overrides[attr] = True
        elif ("PUBLIC" in attr or "OAUTH" in attr or "MCP" in attr or "HTTP" in attr) and (
            "PER_MINUTE" in attr or "RATE_LIMIT" in attr or "PER_MIN" in attr
        ):
            val = getattr(settings, attr, None)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                overrides[attr] = limit
    return overrides


# ===========================================================================
# PART A — Non-DB Tests (SimpleTestCase; runnable without Postgres)
# ===========================================================================


class TestUploadLimitsSettings(SimpleTestCase):
    """F7 (Non-DB): 15MB default upload caps, env configurability, >15MB body rejection, and GCS inputs."""

    def test_default_upload_limits_are_15mb(self):
        expected = 15 * 1024 * 1024
        self.assertEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, expected)
        self.assertEqual(settings.FILE_UPLOAD_MAX_MEMORY_SIZE, expected)

    def test_data_upload_max_memory_mb_env_override(self):
        proc = _run_python_with_env(
            "import os, django; os.environ['DJANGO_SETTINGS_MODULE']='config.settings'; django.setup(); "
            "from django.conf import settings; "
            "print(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, settings.FILE_UPLOAD_MAX_MEMORY_SIZE)",
            {"DATA_UPLOAD_MAX_MEMORY_MB": "20", "DEBUG": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data_sz, file_sz = [int(x) for x in proc.stdout.strip().split()]
        self.assertEqual(data_sz, 20 * 1024 * 1024)
        self.assertEqual(file_sz, 20 * 1024 * 1024)

    def test_post_body_over_15mb_rejected_and_under_15mb_accepted(self):
        cap = 15 * 1024 * 1024
        factory = RequestFactory()
        with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=cap, FILE_UPLOAD_MAX_MEMORY_SIZE=cap):
            ok_req = factory.post(
                "/api/v615204/graphql/clients",
                data=b"a" * (cap - 2048),
                content_type="application/json",
            )
            self.assertEqual(len(ok_req.body), cap - 2048)

            big_req = factory.post(
                "/api/v615204/graphql/clients",
                data=b"a" * (cap + 2048),
                content_type="application/json",
            )
            with self.assertRaises(RequestDataTooBig):
                _ = big_req.body

    def test_connecteam_inputs_support_pdf_gcs_path(self):
        from recaps.inputs import ImportConnecteamRecapPdfInput, ParseConnecteamRecapPdfInput

        import_fields = {f.name for f in ImportConnecteamRecapPdfInput.__strawberry_definition__.fields}
        parse_fields = {f.name for f in ParseConnecteamRecapPdfInput.__strawberry_definition__.fields}
        self.assertIn("pdf_gcs_path", import_fields)
        self.assertIn("pdf_gcs_path", parse_fields)

    def test_field_ba_voice_and_image_limits_compatible_with_15mb_cap(self):
        from events import checkin_views

        self.assertEqual(checkin_views.VOICE_AUDIO_MAX_BYTES, 10 * 1024 * 1024)
        self.assertLess(checkin_views.VOICE_AUDIO_MAX_BYTES, settings.DATA_UPLOAD_MAX_MEMORY_SIZE)

        # _image_bytes accepts up to 6,000,000-char base64 strings and drops > 6,000,000.
        payload_ok = base64.b64encode(b"\xff\xd8\xff" + (b"a" * 1000)).decode("ascii")
        self.assertGreater(len(checkin_views._image_bytes(payload_ok)), 1000)

        borderline_6mb = "A" * 6_000_000
        decoded_6mb = checkin_views._image_bytes(borderline_6mb)
        self.assertEqual(len(decoded_6mb), (6_000_000 // 4) * 3)

        over_6mb = "A" * 6_000_004
        self.assertEqual(checkin_views._image_bytes(over_6mb), b"")


class TestSecurityHeadersNoDatabase(SimpleTestCase):
    """F8 (Non-DB): Production Django security headers when DEBUG=False vs local dev usability when DEBUG=True."""

    def test_production_headers_present_when_debug_false_https(self):
        script = (
            "import json, os, django\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
            "django.setup()\n"
            "from django.test import Client\n"
            "resp = Client().get('/api/public/sandbox-brand', secure=True, HTTP_X_FORWARDED_PROTO='https')\n"
            "headers = {k.lower(): v for k, v in resp.headers.items()}\n"
            "print(json.dumps({'status': resp.status_code, 'headers': headers}))\n"
        )
        proc = _run_python_with_env(script, {"DEBUG": "false"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["status"], 200)
        headers = payload["headers"]

        self.assertIn("strict-transport-security", headers)
        self.assertIn("max-age=", headers["strict-transport-security"].lower())
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertEqual(headers.get("referrer-policy"), "strict-origin-when-cross-origin")
        perms = headers.get("permissions-policy", "")
        self.assertTrue(perms, "Missing Permissions-Policy header")
        # Field-BA safety: camera, microphone, and geolocation must stay allowed for same-origin check-ins.
        self.assertIn("camera=(self)", perms)
        self.assertIn("microphone=(self)", perms)
        self.assertIn("geolocation=(self)", perms)
        self.assertNotIn("camera=()", perms)
        self.assertNotIn("microphone=()", perms)
        self.assertNotIn("geolocation=()", perms)
        csp = headers.get("content-security-policy", "")
        self.assertTrue(csp, "Missing Content-Security-Policy header")
        self.assertIn("'self'", csp)
        self.assertIn("object-src 'none'", csp)

    def test_https_forwarded_proto_no_redirect_loop_when_debug_false(self):
        script = (
            "import os, django\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
            "django.setup()\n"
            "from django.test import Client\n"
            "resp = Client().get('/api/public/sandbox-brand', HTTP_X_FORWARDED_PROTO='https')\n"
            "print(resp.status_code)\n"
        )
        proc = _run_python_with_env(script, {"DEBUG": "false"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        status = int(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(status, 200)

    def test_debug_true_preserves_local_dev_usability(self):
        p1, p2, p3, p4 = _allow_limiter_patches()
        with override_settings(DEBUG=True, ALLOWED_HOSTS=["*"]), p1, p2, p3, p4:
            resp = Client().get("/api/public/sandbox-brand")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Strict-Transport-Security", resp.headers)


class TestTokenEncryptionMultiFernet(SimpleTestCase):
    """F10 (Non-DB): MultiFernet FIELD_ENCRYPTION_KEY primary + legacy SECRET_KEY fallback."""

    def test_round_trip_with_field_encryption_key(self):
        from utils.encryption import decrypt_token, encrypt_token

        key = Fernet.generate_key().decode("ascii")
        samples = [
            "ya29.a0AfH6SMC_ascii_access_token",
            "1//0g-refresh-token-with-unicode-café-🔑-" + ("x" * 1024),
        ]
        with override_settings(FIELD_ENCRYPTION_KEY=key):
            for plaintext in samples:
                ct = encrypt_token(plaintext)
                self.assertNotEqual(ct, plaintext)
                self.assertEqual(decrypt_token(ct), plaintext)

    def test_legacy_secret_key_ciphertext_decrypts_with_field_encryption_key(self):
        from utils.encryption import decrypt_token

        legacy_fernet = _legacy_secret_fernet(settings.SECRET_KEY)
        legacy_ct = legacy_fernet.encrypt(b"legacy-oauth-refresh-token").decode("utf-8")
        new_key = Fernet.generate_key().decode("ascii")

        with override_settings(FIELD_ENCRYPTION_KEY=new_key):
            self.assertEqual(decrypt_token(legacy_ct), "legacy-oauth-refresh-token")

    def test_primary_field_encryption_key_preferred_over_legacy(self):
        from utils.encryption import decrypt_token, encrypt_token

        new_key = Fernet.generate_key().decode("ascii")
        legacy_fernet = _legacy_secret_fernet(settings.SECRET_KEY)

        with override_settings(FIELD_ENCRYPTION_KEY=new_key):
            ct = encrypt_token("rotated-secret-token")
            self.assertEqual(decrypt_token(ct), "rotated-secret-token")

        # Must NOT be decryptable by legacy SECRET_KEY alone.
        with self.assertRaises(InvalidToken):
            legacy_fernet.decrypt(ct.encode("utf-8"))

    def test_fallback_when_field_encryption_key_unset_or_empty(self):
        from utils.encryption import decrypt_token, encrypt_token

        for empty_val in ("", None):
            with override_settings(FIELD_ENCRYPTION_KEY=empty_val):
                ct = encrypt_token("fallback-token")
                self.assertEqual(decrypt_token(ct), "fallback-token")
                self.assertEqual(
                    _legacy_secret_fernet(settings.SECRET_KEY).decrypt(ct.encode("utf-8")).decode("utf-8"),
                    "fallback-token",
                )

    def test_empty_and_tampered_ciphertext_handling(self):
        from utils.encryption import decrypt_token, encrypt_token

        key = Fernet.generate_key().decode("ascii")
        with override_settings(FIELD_ENCRYPTION_KEY=key):
            self.assertEqual(encrypt_token(""), "")
            self.assertEqual(decrypt_token(""), "")
            ct = encrypt_token("valid-token")
            tampered = ct[:-4] + ("AAAA" if ct[-4:] != "AAAA" else "BBBB")
            with self.assertRaises(InvalidToken):
                decrypt_token(tampered)

    def test_google_calendar_connection_in_memory_key_rotation(self):
        from utils.encryption import decrypt_token, encrypt_token

        # 1. Encrypt under legacy SECRET_KEY only
        with override_settings(FIELD_ENCRYPTION_KEY=""):
            conn = GoogleCalendarConnection()
            conn.set_access_token("legacy-access")
            conn.set_refresh_token("legacy-refresh")
            legacy_access_ct = conn.access_token

        # 2. Switch FIELD_ENCRYPTION_KEY on -> still reads legacy rows seamlessly
        new_key = Fernet.generate_key().decode("ascii")
        with override_settings(FIELD_ENCRYPTION_KEY=new_key):
            self.assertEqual(conn.get_access_token(), "legacy-access")
            self.assertEqual(conn.get_refresh_token(), "legacy-refresh")

            # 3. Re-encrypting uses the new primary key
            conn.set_access_token("rotated-access")
            self.assertNotEqual(conn.access_token, legacy_access_ct)
            self.assertEqual(conn.get_access_token(), "rotated-access")
            self.assertEqual(decrypt_token(conn.access_token), "rotated-access")
            ct_check = encrypt_token("probe")
            self.assertEqual(decrypt_token(ct_check), "probe")


class TestDockerfileContract(SimpleTestCase):
    """F11 (Non-DB): Multi-stage Dockerfile + entrypoint.sh contracts."""

    def _stages(self) -> list[str]:
        dockerfile = (BASE_DIR / "Dockerfile").read_text()
        parts = re.split(r"(?im)^FROM\s+", dockerfile)
        return [p for p in parts[1:] if p.strip()]

    def test_dockerfile_has_builder_and_slim_runtime_stages(self):
        stages = self._stages()
        self.assertGreaterEqual(len(stages), 2, "Expected multi-stage Dockerfile (>=2 FROM stages)")
        builder_head = stages[0].splitlines()[0]
        runtime_head = stages[-1].splitlines()[0]
        self.assertRegex(builder_head, r"(?i)\sAS\s+builder\b")
        self.assertRegex(runtime_head, r"(?i)\sAS\s+runtime\b")
        self.assertIn("slim", runtime_head.lower())

        builder = stages[0]
        self.assertIn("UV_COMPILE_BYTECODE=1", builder)
        self.assertIn("UV_NO_CACHE=1", builder)
        self.assertIn("uv sync --frozen --no-dev", builder)

        runtime = stages[-1]
        self.assertIn("VIRTUAL_ENV=/code/.venv", runtime)
        self.assertIn('PATH="/code/.venv/bin:$PATH"', runtime)

    def test_dockerfile_uses_ghcr_uv_not_pip_install_uv(self):
        dockerfile = (BASE_DIR / "Dockerfile").read_text()
        self.assertIn("ghcr.io/astral-sh/uv", dockerfile)
        self.assertNotRegex(dockerfile, r"(?i)pip\s+install\s+uv")

    def test_build_tools_only_in_builder_and_runtime_libs_in_final_stage(self):
        stages = self._stages()
        builder = stages[0]
        runtime = stages[-1]

        self.assertIn("gcc", builder)
        self.assertIn("libpq-dev", builder)

        # Final runtime stage must NOT install compiler/dev headers
        self.assertNotRegex(runtime, r"\bgcc\b")
        self.assertNotIn("libpq-dev", runtime)

        # Final runtime stage keeps libpq5 + WeasyPrint runtime libs
        for lib in (
            "libpq5",
            "libgobject-2.0-0",
            "libpango-1.0-0",
            "libpangoft2-1.0-0",
            "libpangocairo-1.0-0",
            "libcairo2",
            "libgdk-pixbuf-2.0-0",
            "libffi8",
            "shared-mime-info",
            "fonts-liberation",
        ):
            self.assertIn(lib, runtime, f"Missing runtime library {lib} in final Dockerfile stage")

    def test_dockerfile_copies_venv_and_preserves_entrypoint_cmd(self):
        runtime = self._stages()[-1]
        self.assertIn("/code/.venv", runtime)
        self.assertRegex(runtime, r"COPY\s+--from=builder\s+/code/\.venv\s+/code/\.venv")
        self.assertIn('CMD ["/code/scripts/entrypoint.sh"]', runtime)

    def test_entrypoint_sh_supports_migrate_only_and_web_concurrency(self):
        entrypoint = BASE_DIR / "scripts" / "entrypoint.sh"
        self.assertTrue(entrypoint.exists())
        text = entrypoint.read_text()
        self.assertIn("migrate-only", text)
        self.assertIn("WEB_CONCURRENCY", text)
        self.assertIn("/code/.venv/bin", text)
        self.assertIn("python manage.py", text)
        self.assertIn("exec hypercorn config.asgi:application", text)
        self.assertNotIn("uv run", text)
        # Executable bit or Dockerfile chmod +x
        mode = entrypoint.stat().st_mode
        dockerfile = (BASE_DIR / "Dockerfile").read_text()
        self.assertTrue((mode & stat.S_IXUSR) or "chmod +x /code/scripts/entrypoint.sh" in dockerfile)


class TestIgnoreFilesContract(SimpleTestCase):
    """F12 (Non-DB): .gcloudignore and .dockerignore exclude non-runtime bloat without breaking deploys."""

    def test_both_ignore_files_exist(self):
        self.assertTrue((BASE_DIR / ".gcloudignore").exists(), ".gcloudignore must exist")
        self.assertTrue((BASE_DIR / ".dockerignore").exists(), ".dockerignore must exist")

    def test_excluded_and_preserved_paths(self):
        excluded_samples = [
            ".git/HEAD",
            ".git/objects/pack/pack-1.idx",
            ".venv/bin/python",
            ".venv/lib/python3.13/site-packages/django/__init__.py",
            "utils/tests/test_sprint_r3_r4_e2e.py",
            "recaps/tests/test_connecteam_import.py",
            ".github/workflows/deploy-cloud-run.yml",
            "config/__pycache__/settings.cpython-313.pyc",
            ".pytest_cache/v/cache/nodeids",
            ".ruff_cache/CACHEDIR.TAG",
            "db.sqlite3",
            "tmp/local.sqlite3",
        ]
        preserved_samples = [
            "manage.py",
            "config/settings.py",
            "config/urls.py",
            "config/asgi.py",
            "scripts/entrypoint.sh",
            "pyproject.toml",
            "uv.lock",
            "Dockerfile",
            "utils/encryption.py",
            "recaps/mutations.py",
            "events/management/commands/create_tenant_and_roles.py",
        ]
        for fname in (".gcloudignore", ".dockerignore"):
            patterns = _parse_ignore_patterns(BASE_DIR / fname)
            for rel in excluded_samples:
                self.assertTrue(
                    _is_ignored(rel, patterns),
                    f"{fname} failed to exclude {rel}",
                )
            for rel in preserved_samples:
                self.assertFalse(
                    _is_ignored(rel, patterns),
                    f"{fname} erroneously excluded runtime file {rel}",
                )


class TestFlyDeployDisabledContract(SimpleTestCase):
    """F14 (Non-DB): fly-deploy.yml disabled cleanly without active Fly deploy workflows."""

    def test_fly_deploy_yml_absent_and_disabled_present(self):
        wf_dir = BASE_DIR / ".github" / "workflows"
        self.assertFalse((wf_dir / "fly-deploy.yml").exists())
        disabled = BASE_DIR / "docs" / "retired_workflows" / "fly-deploy.yml.disabled"
        self.assertTrue(disabled.exists())
        self.assertIn("flyctl deploy", disabled.read_text())

    def test_no_active_workflow_invokes_flyctl_deploy(self):
        wf_dir = BASE_DIR / ".github" / "workflows"
        for wf in wf_dir.glob("*.yml"):
            self.assertNotIn("flyctl deploy", wf.read_text(), f"Active workflow {wf.name} still runs flyctl deploy")
        self.assertTrue((wf_dir / "deploy-cloud-run.yml").exists())


class TestCloudSchedulerSyncScript(SimpleTestCase):
    """F15 (Non-DB): scripts/sync_cloud_scheduler.py dry-run, idempotency, coverage, headers, backoff."""

    def _run_dry_run(
        self,
        extra_path_dir: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        script = BASE_DIR / "scripts" / "sync_cloud_scheduler.py"
        env = os.environ.copy()
        if extra_path_dir:
            env["PATH"] = f"{extra_path_dir}:{env.get('PATH', '')}"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(script), "--dry-run"],
            cwd=str(BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_sync_script_exists_and_dry_run_exits_zero(self):
        script = BASE_DIR / "scripts" / "sync_cloud_scheduler.py"
        self.assertTrue(script.exists(), "scripts/sync_cloud_scheduler.py must exist")
        proc = self._run_dry_run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("/internal/cron/", combined)

    def test_sync_script_dry_run_is_idempotent_and_non_mutating(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "gcloud_calls.log"
            fake_gcloud = Path(tmpdir) / "gcloud"
            fake_gcloud.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, os\n"
                f"with open({str(log_file)!r}, 'a') as f:\n"
                "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "args = sys.argv[1:]\n"
                "if 'list' in args:\n"
                "    print('[]')\n"
                "    sys.exit(0)\n"
                "if any(verb in args for verb in ('create', 'update', 'delete')):\n"
                "    sys.stderr.write('MUTATING_GCLOUD_CALLED_IN_DRY_RUN\\n')\n"
                "    sys.exit(99)\n"
                "sys.exit(0)\n"
            )
            fake_gcloud.chmod(0o755)

            p1 = self._run_dry_run(tmpdir)
            p2 = self._run_dry_run(tmpdir)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(p1.stdout, p2.stdout)
            if log_file.exists():
                calls = log_file.read_text()
                self.assertNotIn("create", calls)
                self.assertNotIn("update", calls)
                self.assertNotIn("delete", calls)

    def test_sync_script_covers_all_scheduled_cron_routes_headers_and_backoff(self):
        script_path = BASE_DIR / "scripts" / "sync_cloud_scheduler.py"
        proc = self._run_dry_run()
        self.assertEqual(proc.returncode, 0, proc.stderr)

        combined_text = script_path.read_text() + "\n" + proc.stdout
        for slug in sorted(EXPECTED_SCHEDULED_CRON_SLUGS):
            self.assertIn(
                f"/internal/cron/{slug}",
                combined_text,
                f"Missing scheduled cron slug /internal/cron/{slug} in sync_cloud_scheduler.py / dry-run",
            )

        self.assertIn("X-Cron-Secret", combined_text)
        self.assertIn("POST", combined_text.upper())
        # Retry backoff parameters (either Python snake_case or gcloud kebab-case)
        for token_pair in (
            ("max_retry_duration", "max-retry-duration"),
            ("min_backoff", "min-backoff"),
            ("max_backoff", "max-backoff"),
            ("max_doublings", "max-doublings"),
        ):
            self.assertTrue(
                any(tok in combined_text for tok in token_pair),
                f"Missing retry backoff config {token_pair} in sync_cloud_scheduler.py",
            )

    def test_sync_script_exact_34_jobs_summary_secret_redaction_and_argdict_escaping(self):
        comma_caret_secret = "^abc,def^=1"
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_gcloud = Path(tmpdir) / "gcloud"
            fake_gcloud.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "if 'list' in sys.argv:\n"
                "    print('[]')\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n"
            )
            fake_gcloud.chmod(0o755)

            proc = self._run_dry_run(
                tmpdir,
                extra_env={"INTERNAL_CRON_SECRET": comma_caret_secret},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout
            self.assertNotIn(comma_caret_secret, out + proc.stderr)
            self.assertIn(
                "Cloud Scheduler sync [DRY-RUN] project=spark-479222 location=us-central1 "
                "base_url=https://spark-api-new-490085168610.us-central1.run.app "
                "jobs=54 existing=0",
                out,
            )
            self.assertIn("Summary [DRY-RUN]: total=54 create=54 update=0", out)
            create_lines = [ln for ln in out.splitlines() if ln.startswith("[CREATE] ")]
            self.assertEqual(len(create_lines), 54)

            self.assertIn("monthly-client-drafts", out)
            self.assertIn("period=month&dry_run=false", out)
            self.assertIn("weekly-client-summaries", out)
            self.assertIn("daily-retail-rollup (0 19,20,21 * * * Etc/UTC)", out)
            self.assertIn("not_before=12&not_after=14", out)
            self.assertIn("--headers=^@^X-Cron-Secret=<REDACTED>", out)


class TestCustomDomainAndNoR1OgContract(SimpleTestCase):
    """M2 + Non-R1-OG (Non-DB): api.igniteproductions.co defaults & zero R1 recap OG endpoints."""

    def test_custom_domain_allowed_hosts_csrf_and_public_base_url(self):
        code = (
            "import json, os, django\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
            "django.setup()\n"
            "from django.conf import settings\n"
            "print(json.dumps({\n"
            "    'allowed_hosts': settings.ALLOWED_HOSTS,\n"
            "    'csrf': settings.CSRF_TRUSTED_ORIGINS,\n"
            "    'public_api': settings.PUBLIC_API_BASE_URL,\n"
            "}))\n"
        )
        proc = _run_python_with_env(
            code,
            {"DEBUG": "false", "ALLOWED_HOSTS": "example.com"},
            unset_keys=("CSRF_TRUSTED_ORIGINS", "PUBLIC_API_BASE_URL"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        for host in (
            "example.com",
            "api.igniteproductions.co",
            "mcp.igniteproductions.co",
            "spark-api-new-490085168610.us-central1.run.app",
        ):
            self.assertIn(host, data["allowed_hosts"])
        for origin in (
            "https://api.igniteproductions.co",
            "https://admin.igniteproductions.co",
            "https://client.igniteproductions.co",
        ):
            self.assertIn(origin, data["csrf"])
        self.assertEqual(data["public_api"], "https://api.igniteproductions.co")

        # Wildcard ALLOWED_HOSTS="*" must remain ["*"] without appending hosts.
        proc_star = _run_python_with_env(
            code,
            {"DEBUG": "false", "ALLOWED_HOSTS": "*"},
            unset_keys=("CSRF_TRUSTED_ORIGINS", "PUBLIC_API_BASE_URL"),
        )
        self.assertEqual(proc_star.returncode, 0, proc_star.stderr)
        data_star = json.loads(proc_star.stdout.strip().splitlines()[-1])
        self.assertEqual(data_star["allowed_hosts"], ["*"])

        wf_text = (BASE_DIR / ".github" / "workflows" / "deploy-cloud-run.yml").read_text()
        self.assertIn('"PUBLIC_API_BASE_URL": "https://api.igniteproductions.co"', wf_text)

    def test_no_r1_recap_og_endpoints_or_definitions(self):
        for rel in (
            "recaps/report_urls.py",
            "recaps/share_views.py",
            "recaps/share_render.py",
            "config/urls.py",
        ):
            content = (BASE_DIR / rel).read_text()
            for forbidden in ("og.svg", "og.png", "public_recap_og", "public_recap_share"):
                self.assertNotIn(forbidden, content, f"Unexpected dropped R1 OG symbol {forbidden} in {rel}")

        # Scan all Python files under recaps/ and config/ as well.
        for folder in ("recaps", "config"):
            for py_file in (BASE_DIR / folder).rglob("*.py"):
                text = py_file.read_text(errors="ignore")
                for forbidden in ("og.svg", "og.png", "public_recap_og", "public_recap_share"):
                    self.assertNotIn(forbidden, text, f"Unexpected dropped R1 OG symbol {forbidden} in {py_file}")

        p1, p2, p3, p4 = _allow_limiter_patches()
        with override_settings(ALLOWED_HOSTS=["*"], ABUSE_HTTP_RATE_LIMIT_ENABLED=False), p1, p2, p3, p4:
            client = Client()
            for suffix in ("og.svg", "og.png", "share"):
                resp = client.get(f"/api/public/recap/fake-token/{suffix}")
                self.assertEqual(resp.status_code, 404, f"Expected 404 for dropped R1 endpoint {suffix}")


class TestRecapStoreGeocoderContract(SimpleTestCase):
    """R16 / F29 (Non-DB): Flagship OpenAI tier, Places ToS 1-way flow, US state guardrail, storeKey regex."""

    def test_openai_store_geocode_model_setting_and_flagship_chain(self):
        from events import recap_store_geocoder as geocoder
        from utils import ai_text

        self.assertTrue(hasattr(settings, "OPENAI_STORE_GEOCODE_MODEL"))
        self.assertEqual(geocoder.OPENAI_TIMEOUT_SECONDS, 20.0)

        code = (
            "import json, os, django\n"
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'\n"
            "django.setup()\n"
            "from django.conf import settings\n"
            "print(json.dumps({'model': settings.OPENAI_STORE_GEOCODE_MODEL}))\n"
        )
        proc_default = _run_python_with_env(code, {}, unset_keys=("OPENAI_STORE_GEOCODE_MODEL",))
        self.assertEqual(proc_default.returncode, 0, proc_default.stderr)
        self.assertEqual(json.loads(proc_default.stdout.strip().splitlines()[-1])["model"], "")

        proc_custom = _run_python_with_env(code, {"OPENAI_STORE_GEOCODE_MODEL": "gpt-5.4-custom"})
        self.assertEqual(proc_custom.returncode, 0, proc_custom.stderr)
        self.assertEqual(
            json.loads(proc_custom.stdout.strip().splitlines()[-1])["model"],
            "gpt-5.4-custom",
        )

        ctx = geocoder._build_context(
            raw_address="",
            retailer_name="New Seasons Market",
            event_name="Walk-up 11/15/2026",
            city_or_location="Portland",
            state_code="OR",
            cfv_pairs=[("Store Name", "New Seasons Market Division")],
        )

        # Flagship chain tries OPENAI_STORE_GEOCODE_MODEL -> OPENAI_MODEL -> gpt-6.2-sol -> gpt-5.4 -> gpt-4.1
        # and NEVER uses small=True, gpt-5-mini, gpt-4o-mini, or legacy gpt-4o.
        seen_models: list[str] = []
        seen_payloads: list[dict] = []
        seen_timeouts: list[float] = []

        def fake_post(url, payload, headers, timeout=30.0):
            seen_models.append(payload["model"])
            seen_payloads.append(payload)
            seen_timeouts.append(timeout)
            if payload["model"] != "gpt-4.1":
                raise ai_text.AiUnavailable("model unavailable on probe")
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "is_physical_store": True,
                                    "store_name": "New Seasons Market",
                                    "city": "Portland",
                                    "state": "OR",
                                    "places_query": "New Seasons Market Division Portland OR",
                                }
                            )
                        }
                    }
                ]
            }

        with (
            override_settings(
                OPENAI_API_KEY="sk-e2e-test",
                OPENAI_STORE_GEOCODE_MODEL="gpt-5.4-override",
                OPENAI_MODEL="gpt-6.1-terra",
                OPENAI_MODEL_SMALL="gpt-5-mini",
            ),
            mock.patch("utils.ai_text._post_json", side_effect=fake_post),
        ):
            norm = geocoder._normalize_query_with_openai(ctx)

        self.assertEqual(
            seen_models,
            ["gpt-5.4-override", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-5.4", "gpt-4.1"],
        )
        for m in seen_models:
            self.assertNotIn("mini", m.lower())
        for payload in seen_payloads:
            self.assertNotIn("temperature", payload)
            self.assertGreaterEqual(payload["max_completion_tokens"], 4000)
        self.assertTrue(all(t == 20.0 for t in seen_timeouts))
        self.assertTrue(norm["is_physical_store"])
        self.assertEqual(norm["places_query"], "New Seasons Market Division Portland OR")

        # Empty OPENAI_API_KEY triggers deterministic fallback with zero HTTP calls.
        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch("utils.ai_text._post_json") as post_mock,
        ):
            fallback = geocoder._normalize_query_with_openai(ctx)
        post_mock.assert_not_called()
        self.assertTrue(fallback["is_physical_store"])
        self.assertIn("New Seasons Market", fallback["places_query"])
        self.assertIn("Portland", fallback["places_query"])
        self.assertIn("OR", fallback["places_query"])

    def test_us_state_guardrail_rejects_wrong_state_and_border_country_candidates(self):
        from events.us_state_bounds import point_matches_expected_state

        # Valid in-state OR match
        self.assertTrue(
            point_matches_expected_state(
                45.5048,
                -122.6456,
                expected_state="OR",
                resolved_address="1954 SE Division St, Portland, OR 97214, USA",
                require_resolved_state=True,
            )
        )
        # Wrong-state chain collision (Minot, ND coords for Menomonie, WI)
        self.assertFalse(
            point_matches_expected_state(
                48.23,
                -101.30,
                expected_state="WI",
                raw_address="207 Pine Ave E, Menomonie, WI 54751",
            )
        )
        # resolved_address can NEVER override expected_state or raw_address
        self.assertFalse(
            point_matches_expected_state(
                37.7749,
                -122.4194,
                expected_state="OR",
                raw_address="Portland, OR",
                resolved_address="100 Market St, San Francisco, CA 94105, USA",
                require_resolved_state=True,
            )
        )
        # Canadian border city inside WA border pad (Vancouver, BC)
        self.assertFalse(
            point_matches_expected_state(
                49.2827,
                -123.1207,
                expected_state="WA",
                resolved_address="700 W Georgia St, Vancouver, BC V7Y 1G5, Canada",
                require_resolved_state=True,
            )
        )
        self.assertFalse(
            point_matches_expected_state(
                49.05,
                -122.80,
                expected_state="WA",
                resolved_address="100 Peace Portal Dr, Surrey, BC, Canada",
                require_resolved_state=False,
            )
        )
        # Mexican border city inside CA border pad (Tijuana, Mexico)
        self.assertFalse(
            point_matches_expected_state(
                32.5149,
                -117.0382,
                expected_state="CA",
                resolved_address="Av. Revolucion 123, Tijuana, B.C., Mexico",
                require_resolved_state=True,
            )
        )
        self.assertFalse(
            point_matches_expected_state(
                32.5149,
                -117.0382,
                expected_state="CA",
                resolved_address="Av. Revolucion 123, Tijuana, Mexico",
                require_resolved_state=False,
            )
        )

    def test_places_text_search_tos_and_transient_vs_not_found_outcomes(self):
        from events import geocoding
        from events import recap_store_geocoder as geocoder

        # 1. Missing Google key -> NO_KEY (never NOT_FOUND)
        with mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value=""):
            outcome, pt, _rn, _ra, _det = geocoder._places_text_search(
                "New Seasons Market Portland OR", expected_state="OR"
            )
        self.assertEqual(outcome, geocoding.NO_KEY)
        self.assertIsNone(pt)

        # 2. Transient HTTP 503 -> ERROR (never NOT_FOUND)
        err_resp = mock.MagicMock(status_code=503)
        with (
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=err_resp),
        ):
            outcome, pt, _rn, _ra, _det = geocoder._places_text_search(
                "New Seasons Market Portland OR", expected_state="OR"
            )
        self.assertEqual(outcome, geocoding.ERROR)
        self.assertIsNone(pt)

        # 3. Genuine miss (empty places or all border/wrong-state) -> NOT_FOUND
        border_only = mock.MagicMock(status_code=200)
        border_only.json.return_value = {
            "places": [
                {
                    "displayName": {"text": "Canadian Store"},
                    "formattedAddress": "100 Granville St, Vancouver, BC V6B 1A1, Canada",
                    "location": {"latitude": 49.2827, "longitude": -123.1207},
                }
            ]
        }
        with (
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=border_only),
        ):
            outcome, pt, _rn, _ra, _det = geocoder._places_text_search(
                "Store Bellingham WA", expected_state="WA"
            )
        self.assertEqual(outcome, geocoding.NOT_FOUND)
        self.assertIsNone(pt)

        # 4. 1-way ToS boundary: PII scrubbed before OpenAI, Google Places output never enters OpenAI
        ctx = geocoder._build_context(
            raw_address="",
            retailer_name="Zupan's Market",
            event_name="Walk-up 11/15/2026 (503-555-0199)",
            city_or_location="Portland",
            state_code="OR",
            cfv_pairs=[
                ("Store Name", "Zupan's Market Burnside"),
                ("Manager Email", "mgr@store.test"),
            ],
            people_names=["Jordan", "Alvarez"],
        )
        ai_prompts: list[str] = []

        def fake_gen_json(
            system,
            user,
            *,
            schema,
            max_tokens=2000,
            small=False,
            timeout=None,
            models=None,
            service_tier=None,
        ):
            self.assertFalse(small)
            self.assertEqual(service_tier, "flex")
            self.assertIn("gpt-5.4", models)
            self.assertNotIn("gpt-5-mini", models)
            self.assertNotIn("gpt-4o-mini", models)
            ai_prompts.append(user)
            return {
                "is_physical_store": True,
                "store_name": "Zupan's Market",
                "city": "Portland",
                "state": "OR",
                "places_query": "Zupan's Market Burnside Portland OR",
            }

        ok_places = mock.MagicMock(status_code=200)
        ok_places.json.return_value = {
            "places": [
                {
                    "displayName": {"text": "Zupan's Markets Burnside"},
                    "formattedAddress": "2340 W Burnside St, Portland, OR 97210, USA",
                    "location": {"latitude": 45.5231, "longitude": -122.6990},
                }
            ]
        }
        with (
            mock.patch("events.recap_store_geocoder.generate_json", side_effect=fake_gen_json) as gen_mock,
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=ok_places) as post_mock,
        ):
            res = geocoder.resolve_store_context(ctx)

        self.assertEqual(res.outcome, geocoding.OK)
        self.assertEqual(res.point, (45.5231, -122.6990))
        self.assertEqual(res.resolved_name, "Zupan's Markets Burnside")
        self.assertEqual(res.resolved_address, "2340 W Burnside St, Portland, OR 97210, USA")
        self.assertEqual(gen_mock.call_count, 1)
        self.assertEqual(post_mock.call_count, 1)
        self.assertEqual(post_mock.call_args.args[0], geocoder.PLACES_TEXT_URL)
        self.assertEqual(
            post_mock.call_args.kwargs["headers"]["X-Goog-FieldMask"],
            "places.displayName,places.formattedAddress,places.location",
        )
        self.assertEqual(post_mock.call_args.kwargs["json"]["regionCode"], "US")
        self.assertNotIn("503-555-0199", ai_prompts[0])
        self.assertNotIn("mgr@store.test", ai_prompts[0])
        self.assertNotIn("Jordan", ai_prompts[0])
        self.assertNotIn("2340 W Burnside", ai_prompts[0])

    def test_store_key_regex_and_store_context_hash_boundaries(self):
        from events.map_points import address_hash, store_context_hash
        from recaps.store_places import valid_key

        for good in ("s1", "e0", "e42", " s12 ", "e" + ("9" * 18)):
            self.assertEqual(valid_key(good), good.strip())
        for bad in ("", None, "x123", "e", "s", "e-1", "e" + ("9" * 19), "list:1", "e12;DROP"):
            self.assertIsNone(valid_key(bad))

        addr = "1954 SE Division St, Portland, OR 97214"
        self.assertNotEqual(address_hash(addr), store_context_hash(raw_address=addr))
        h1 = store_context_hash(
            retailer_name="New Seasons",
            city_or_location="Portland",
            state_code="OR",
            custom_location_fields=[("Store", "Division"), ("City", "Portland")],
        )
        h2 = store_context_hash(
            retailer_name="New Seasons",
            city_or_location="Portland",
            state_code="OR",
            custom_location_fields=[("City", "Portland"), ("Store", "Division")],
        )
        self.assertEqual(h1, h2)


# ===========================================================================
# PART B — DB-Backed Opaque-Box E2E Tests (Requires Postgres)
# ===========================================================================


class _DBBase(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        clear_identity_cache()
        settings.DEBUG = False
        settings.ALLOWED_HOSTS = ["*"]
        settings.ABUSE_GUARDRAILS_ENABLED = True
        self.settings = settings
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="E2E Security Brand")
        self.brand = self.create_user("e2e_brand", "e2e_brand@brandco.com", self.roles["client"])
        self.create_tenanted_user(self.brand, self.tenant)
        self.ambassador = self.create_user(
            "e2e_ba", "e2e_ba@example.com", self.roles["ambassador"]
        )
        self.admin = self.create_user(
            "e2e_admin", "e2e_admin@igniteproductions.co", self.roles["spark_admin"],
            is_staff=True,
        )
        yield
        clear_identity_cache()


@pytest.mark.django_db(transaction=True)
class TestAllFourGraphQLSchemasGuardrailsDB(_DBBase):
    """F5 (DB): guardrail_extensions() on clients, spark, ambassador, mobile + namespace isolation."""

    def test_guardrail_extensions_attached_and_namespaced_on_all_4_schemas(self):
        from strawberry.extensions import MaxAliasesLimiter, MaxTokensLimiter, QueryDepthLimiter

        expected_classes = {
            "clients": ("ClientsGuardrails", "clients"),
            "spark": ("SparkGuardrails", "spark"),
            "ambassador": ("AmbassadorGuardrails", "ambassador"),
            "mobile": ("MobileGuardrails", "mobile"),
        }
        labels = {}
        for name, (schema, _path) in _all_schemas().items():
            exts = list(schema.get_extensions())
            ext_types = [type(e) for e in exts]
            for required_cls in (MaxTokensLimiter, QueryDepthLimiter, MaxAliasesLimiter):
                assert required_cls in ext_types, f"{required_cls.__name__} missing on {name} schema"

            guardrail_classes = _find_guardrail_extension_classes(schema)
            assert len(guardrail_classes) == 1, (
                f"Expected 1 GuardrailsExtension on {name}, got {guardrail_classes}"
            )
            guard_cls = guardrail_classes[0]
            exp_cls_name, exp_label = expected_classes[name]
            assert guard_cls.__name__ == exp_cls_name
            assert guard_cls.schema_label == exp_label
            assert guard_cls.enforce_ambassador_scraping is True
            assert guard_cls.enforce_client_page_cap is True
            labels[name] = guard_cls.schema_label

        assert labels == {
            "clients": "clients",
            "spark": "spark",
            "ambassador": "ambassador",
            "mobile": "mobile",
        }

    @pytest.mark.asyncio
    async def test_role_rate_policies_across_schemas(self):
        schemas = _all_schemas()

        # 1. Admin vs Brand rate-limit tier differentiation on clients & spark
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 1
        self.settings.ABUSE_GQL_ADMIN_PER_MINUTE = 5
        ping_q = "{ healthcheck }"

        for name in ("clients", "spark"):
            schema, path = schemas[name]
            first_brand = await _run_schema(schema, path, ping_q, user=self.brand)
            assert first_brand.errors is None, (name, first_brand.errors)
            second_brand = await _run_schema(schema, path, ping_q, user=self.brand)
            assert _codes(second_brand) == ["RATE_LIMITED"], (name, second_brand.errors)

            for attempt in range(3):
                admin_res = await _run_schema(schema, path, ping_q, user=self.admin)
                assert admin_res.errors is None, (name, attempt, admin_res.errors)

        # 2. Ambassador vs Brand anti-scraping policy on ambassador & mobile
        self.settings.ABUSE_AMBASSADOR_PER_MINUTE = 1
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 20
        ba_field_q = '{ jobApplications(jobId: "Sm9iOjE=") { __typename } }'

        for name in ("ambassador", "mobile"):
            schema, path = schemas[name]
            for attempt in range(3):
                ba_res = await _run_schema(schema, path, ba_field_q, user=self.ambassador)
                assert "RATE_LIMITED" not in _codes(ba_res), (name, attempt, ba_res.errors)

            brand_first = await _run_schema(schema, path, ba_field_q, user=self.brand)
            assert "RATE_LIMITED" not in _codes(brand_first), (name, brand_first.errors)
            brand_second = await _run_schema(schema, path, ba_field_q, user=self.brand)
            assert _codes(brand_second) == ["RATE_LIMITED"], (name, brand_second.errors)

    def test_http_endpoints_healthcheck_rate_limit_and_namespace_isolation(self):
        self.settings.ABUSE_GQL_ANON_IP_PER_MINUTE = 2
        client = Client()
        ip_header = {"HTTP_X_FORWARDED_FOR": "9.9.9.1, 198.51.100.61", "HTTP_X_FORWARDED_PROTO": "https"}
        body = json.dumps({"query": "{ healthcheck }"})

        # Exhaust spark schema anonymous IP quota
        for _ in range(2):
            r = client.post(GRAPHQL_ENDPOINTS["spark"], data=body, content_type="application/json", **ip_header)
            assert r.status_code == 200
            assert r.json() == {"data": {"healthcheck": "ok"}}

        blocked = client.post(GRAPHQL_ENDPOINTS["spark"], data=body, content_type="application/json", **ip_header)
        assert blocked.status_code == 200
        blocked_json = blocked.json()
        assert blocked_json.get("data") is None
        assert _graphql_error_codes(blocked_json) == ["RATE_LIMITED"]
        assert blocked_json["errors"][0]["extensions"]["retryAfter"] >= 1

        # Independent schema namespaces: SAME IP still works on ambassador, mobile, clients!
        for key in ("ambassador", "mobile", "clients"):
            ok = client.post(GRAPHQL_ENDPOINTS[key], data=body, content_type="application/json", **ip_header)
            assert ok.status_code == 200, (key, ok.content)
            assert ok.json() == {"data": {"healthcheck": "ok"}}, (key, ok.json())

        # Mobile has two URL routes sharing schema_mobile: exhausting v270986 also throttles v348263.
        second_mobile = client.post(
            GRAPHQL_ENDPOINTS["mobile"], data=body, content_type="application/json", **ip_header
        )
        assert second_mobile.json() == {"data": {"healthcheck": "ok"}}
        third_mobile = client.post(
            GRAPHQL_ENDPOINTS["mobile_legacy"], data=body, content_type="application/json", **ip_header
        )
        assert third_mobile.status_code == 200
        assert _graphql_error_codes(third_mobile.json()) == ["RATE_LIMITED"]

    @pytest.mark.asyncio
    async def test_complexity_depth_and_introspection_boundaries_all_4_schemas(self):
        introspection_q = "{ __schema { queryType { name } } }"
        alias_q = "{ " + " ".join(f"a{i}: __typename" for i in range(25)) + " }"
        token_q = "{ " + " ".join("__typename" for _ in range(4100)) + " }"
        inner = "id"
        for _ in range(14):
            inner = f"edges {{ node {{ {inner} }} }}"
        depth_q = f"query Deep {{ events(first: 1) {{ {inner} }} }}"

        for name, (schema, path) in _all_schemas().items():
            # 1. Anonymous introspection blocked
            anon_res = await _run_schema(schema, path, introspection_q, xff="198.51.100.62")
            assert anon_res.errors, f"Anonymous introspection allowed on {name}"

            # 2. Non-admin authenticated introspection blocked when DEBUG=False
            non_admin = self.ambassador if name in ("ambassador", "mobile") else self.brand
            user_res = await _run_schema(schema, path, introspection_q, user=non_admin)
            assert _codes(user_res) == ["INTROSPECTION_DISABLED"], (name, user_res.errors)

            # 3. Complexity limits (aliases, tokens, depth)
            alias_res = await _run_schema(schema, path, alias_q, user=self.admin)
            assert "QUERY_TOO_COMPLEX" in _codes(alias_res), (name, alias_res.errors)

            token_res = await _run_schema(schema, path, token_q, user=self.admin)
            assert "QUERY_TOO_COMPLEX" in _codes(token_res), (name, token_res.errors)

            depth_res = await _run_schema(schema, path, depth_q, user=self.admin)
            assert "QUERY_TOO_COMPLEX" in _codes(depth_res), (name, depth_res.errors)

        # 4. Admin introspection allowed when DEBUG=False
        for name in ("clients", "spark"):
            schema, path = _all_schemas()[name]
            admin_res = await _run_schema(schema, path, introspection_q, user=self.admin)
            assert admin_res.errors is None, (name, admin_res.errors)
            assert admin_res.data["__schema"]["queryType"]["name"] == "Query"


@pytest.mark.django_db(transaction=True)
class TestHttpAndAsgiRateLimitMiddlewareDB(_DBBase):
    """F6 (DB): Per-IP rate-limiting middleware on /api/public/*, /oauth/*, /mcp + fail-open + ASGI."""

    def _burst_until_429(self, client: Client, method: str, path: str, *, ip: str,
                         data=None, content_type=None, max_attempts: int = 250) -> tuple[int, object]:
        headers = {
            "HTTP_X_FORWARDED_FOR": f"8.8.8.8, {ip}",
            "HTTP_X_FORWARDED_PROTO": "https",
        }
        allowed_count = 0
        for _ in range(max_attempts):
            if method == "GET":
                resp = client.get(path, secure=True, **headers)
            else:
                kwargs = {"secure": True, **headers}
                if data is not None:
                    kwargs["data"] = data
                if content_type is not None:
                    kwargs["content_type"] = content_type
                resp = client.post(path, **kwargs)
            if resp.status_code == 429:
                return allowed_count, resp
            allowed_count += 1
        pytest.fail(f"Expected HTTP 429 on {method} {path} within {max_attempts} requests")

    def test_public_sandbox_brand_rate_limit_429_and_retry_after(self):
        overrides = _discover_public_rate_limit_settings(3)
        with override_settings(**overrides):
            client = Client()
            allowed_count, blocked = self._burst_until_429(
                client, "GET", "/api/public/sandbox-brand", ip="198.51.100.10"
            )
            assert allowed_count >= 1
            assert blocked.status_code == 429
            assert "Retry-After" in blocked.headers
            assert int(blocked.headers["Retry-After"]) >= 1

            # Different trusted IP still allowed
            other = client.get(
                "/api/public/sandbox-brand",
                secure=True,
                HTTP_X_FORWARDED_FOR="8.8.8.8, 198.51.100.11",
                HTTP_X_FORWARDED_PROTO="https",
            )
            assert other.status_code == 200

    def test_oauth_token_and_mcp_rate_limit_when_mcp_enabled(self):
        overrides = _discover_public_rate_limit_settings(3)
        overrides["MCP_ENABLED"] = True
        with override_settings(**overrides):
            client = Client()
            # /oauth/token burst
            oauth_allowed, oauth_blocked = self._burst_until_429(
                client,
                "POST",
                "/oauth/token",
                ip="198.51.100.20",
                data={"grant_type": "authorization_code", "code": "bad", "client_id": "bad"},
            )
            assert oauth_allowed >= 1
            assert oauth_blocked.status_code == 429
            assert int(oauth_blocked.headers.get("Retry-After", "0")) >= 1

            # /mcp burst (unauthenticated POST returns 401 before view-level RPC throttle)
            mcp_allowed, mcp_blocked = self._burst_until_429(
                client,
                "POST",
                "/mcp",
                ip="198.51.100.21",
                data="{}",
                content_type="application/json",
            )
            assert mcp_allowed >= 1
            assert mcp_blocked.status_code == 429
            assert int(mcp_blocked.headers.get("Retry-After", "0")) >= 1

    def test_xff_right_side_client_ip_extraction(self):
        overrides = _discover_public_rate_limit_settings(2)
        overrides["ABUSE_TRUSTED_PROXY_COUNT"] = 2
        with override_settings(**overrides):
            client = Client()
            # 2nd from right is 198.51.100.77 (last hop 35.191.0.1 is external LB)
            for idx in range(250):
                resp = client.get(
                    "/api/public/sandbox-brand",
                    secure=True,
                    HTTP_X_FORWARDED_FOR=f"1.2.3.{idx % 200}, 198.51.100.77, 35.191.0.1",
                    HTTP_X_FORWARDED_PROTO="https",
                )
                if resp.status_code == 429:
                    break
            else:
                pytest.fail("Expected 429 when trusted 2nd-from-right IP stays constant")

            # Spoofed leftmost IP changes, trusted IP unchanged -> STILL 429
            still_blocked = client.get(
                "/api/public/sandbox-brand",
                secure=True,
                HTTP_X_FORWARDED_FOR="9.9.9.9, 198.51.100.77, 35.191.0.2",
                HTTP_X_FORWARDED_PROTO="https",
            )
            assert still_blocked.status_code == 429

            # Trusted IP changes -> allowed (200 public read-only sandbox)
            other_ip = client.get(
                "/api/public/sandbox-brand",
                secure=True,
                HTTP_X_FORWARDED_FOR="9.9.9.9, 198.51.100.78, 35.191.0.2",
                HTTP_X_FORWARDED_PROTO="https",
            )
            assert other_ip.status_code == 200

    def test_fails_open_on_database_error(self):
        overrides = _discover_public_rate_limit_settings(3)
        with override_settings(**overrides):
            client = Client()
            with mock.patch.object(
                connection, "cursor", side_effect=DatabaseError("db down")
            ) as mock_cursor:
                resp = client.get(
                    "/api/public/sandbox-brand",
                    secure=True,
                    HTTP_X_FORWARDED_FOR="198.51.100.88",
                    HTTP_X_FORWARDED_PROTO="https",
                )
            assert mock_cursor.called, (
                "Rate-limit middleware did not invoke connection.cursor before failing open"
            )
            assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_async_asgi_execution_path(self):
        overrides = _discover_public_rate_limit_settings(2)
        overrides["MCP_ENABLED"] = True
        with override_settings(**overrides):
            aclient = AsyncClient()
            saw_429 = False
            for _ in range(250):
                resp = await aclient.get(
                    "/api/public/sandbox-brand",
                    secure=True,
                    HTTP_X_FORWARDED_FOR="198.51.100.91",
                    HTTP_X_FORWARDED_PROTO="https",
                )
                if resp.status_code == 429:
                    saw_429 = True
                    assert int(resp.headers.get("Retry-After", "0")) >= 1
                    break
                assert resp.status_code == 200
            assert saw_429, "AsyncClient did not observe 429 from ASGI rate-limit middleware"

            mcp_resp = await aclient.post(
                "/mcp",
                data="{}",
                content_type="application/json",
                secure=True,
                HTTP_X_FORWARDED_FOR="198.51.100.92",
                HTTP_X_FORWARDED_PROTO="https",
            )
            assert mcp_resp.status_code == 401

    def test_stripe_billing_webhook_continuity_and_graphql_isolation(self):
        overrides = _discover_public_rate_limit_settings(3)
        with override_settings(**overrides):
            client = Client()
            # Exhaust /api/public/sandbox-brand first to find observed threshold N
            n_allowed, blocked = self._burst_until_429(
                client, "GET", "/api/public/sandbox-brand", ip="198.51.100.31"
            )
            assert blocked.status_code == 429

            # GraphQL endpoint is NOT blocked by exhausting /api/public/* HTTP limit
            gql = client.post(
                GRAPHQL_ENDPOINTS["clients"],
                data=json.dumps({"query": "{ healthcheck }"}),
                content_type="application/json",
                secure=True,
                HTTP_X_FORWARDED_FOR="198.51.100.31",
                HTTP_X_FORWARDED_PROTO="https",
            )
            assert gql.status_code == 200
            assert gql.json() == {"data": {"healthcheck": "ok"}}

            # Stripe webhook should sustain N + 5 deliveries without getting 429'd
            for _ in range(n_allowed + 5):
                wh = client.post(
                    "/api/public/stripe-billing/webhook",
                    data=b"{}",
                    content_type="application/json",
                    secure=True,
                    HTTP_X_FORWARDED_FOR="198.51.100.32",
                    HTTP_X_FORWARDED_PROTO="https",
                )
                assert wh.status_code != 429, "Stripe webhook was unexpectedly rate-limited (429)"
                assert wh.status_code in (400, 403)

    def test_checkin_and_clock_burst_tier_600_rpm_and_override(self):
        assert settings.ABUSE_HTTP_CHECKIN_PER_MINUTE == 600
        assert settings.ABUSE_HTTP_CHECKIN_PER_HOUR == 10000

        with override_settings(
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            ABUSE_TRUSTED_PROXY_COUNT=1,
            ABUSE_HTTP_CHECKIN_PER_MINUTE=600,
            ABUSE_HTTP_CHECKIN_PER_HOUR=10000,
            ABUSE_HTTP_PUBLIC_PER_MINUTE=120,
            ABUSE_HTTP_PUBLIC_PER_HOUR=2000,
        ):
            client = Client()
            nat_ip = "203.0.113.88"
            headers = {"HTTP_X_FORWARDED_FOR": nat_ip, "HTTP_X_FORWARDED_PROTO": "https"}
            # 150-request burst across walk-up checkin & clock routes (> 120 public cap) -> zero 429s.
            # Distribution stays under each view's own per-endpoint cap (upload-url=500, photo-check=120,
            # shelf-coach=60, receipt-read=30, clock=20) so this genuinely exercises the 600/min HTTP
            # middleware `checkin` tier end-to-end through Django Client().
            burst_plan = (
                (["/api/public/checkin/WALKUP/upload-url"] * 80)
                + (["/api/public/checkin/WALKUP/photo-check"] * 40)
                + (["/api/public/checkin/WALKUP/shelf-coach"] * 15)
                + (["/api/public/checkin/WALKUP/receipt-read"] * 10)
                + (["/api/public/clock/CLK/in"] * 5)
            )
            assert len(burst_plan) == 150
            for idx, path in enumerate(burst_plan):
                resp = client.post(
                    path,
                    data="{}",
                    content_type="application/json",
                    secure=True,
                    **headers,
                )
                assert resp.status_code != 429, (idx, path, resp.status_code, resp.content)

            # Same NAT IP hitting a regular /api/public/* endpoint still trips public 120/min at request 121
            for _ in range(120):
                ok_pub = client.get("/api/public/sandbox-brand", secure=True, **headers)
                assert ok_pub.status_code != 429
            blocked_pub = client.get("/api/public/sandbox-brand", secure=True, **headers)
            assert blocked_pub.status_code == 429

        # Explicit ABUSE_HTTP_CHECKIN_PER_MINUTE=3 override trips on the 4th request
        with override_settings(
            ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
            ABUSE_TRUSTED_PROXY_COUNT=1,
            ABUSE_HTTP_CHECKIN_PER_MINUTE=3,
            ABUSE_HTTP_CHECKIN_PER_HOUR=100,
        ):
            client = Client()
            low_ip_headers = {"HTTP_X_FORWARDED_FOR": "203.0.113.89", "HTTP_X_FORWARDED_PROTO": "https"}
            for _ in range(3):
                r = client.post(
                    "/api/public/checkin/WALKUP/upload-url",
                    data="{}",
                    content_type="application/json",
                    secure=True,
                    **low_ip_headers,
                )
                assert r.status_code != 429
            blocked = client.post(
                "/api/public/checkin/WALKUP/upload-url",
                data="{}",
                content_type="application/json",
                secure=True,
                **low_ip_headers,
            )
            assert blocked.status_code == 429
            assert int(blocked.headers["Retry-After"]) >= 1
            assert blocked.headers.get("Cache-Control") == "no-store"


@pytest.mark.django_db(transaction=True)
class TestConnecteamLargePdfGcsUploadDB(_DBBase):
    """F7 (DB): Connecteam import & parse support pdf_gcs_path for >15MB PDFs while rejecting traversal."""

    @pytest.fixture(autouse=True)
    def _event_and_template(self, _setup):
        from events.models import Event, EventType
        from recaps.models import CustomRecapTemplate

        sysu = self.get_system_user()
        self.event_type = EventType.objects.create(
            name="Sampling", slug="e2e-ct-sampling", tenant=self.tenant, created_by=sysu
        )
        self.event = Event.objects.create(
            name="E2E Connecteam Event",
            tenant=self.tenant,
            address="100 Main St",
            created_by=sysu,
        )
        self.template = CustomRecapTemplate.objects.create(
            name="E2E Connecteam Template",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=sysu,
        )

    @pytest.mark.asyncio
    async def test_import_connecteam_recap_pdf_via_gcs_and_rejects_traversal(self):
        from config.schema_spark import schema_spark

        mutation = """
        mutation ImportCT($input: ImportConnecteamRecapPdfInput!) {
          importConnecteamRecapPdf(input: $input) {
            success
            message
            queued
            jobId
          }
        }
        """
        base_vars = {
            "eventId": str(self.event.id),
            "customRecapTemplateId": str(self.template.id),
        }

        with (
            mock.patch("recaps.mutation_parts.connecteam.write_connecteam_job") as mock_write,
            mock.patch("recaps.mutation_parts.connecteam.enqueue_connecteam_import") as mock_enq,
        ):
            ok = await _run_schema(
                schema_spark,
                GRAPHQL_ENDPOINTS["spark"],
                mutation,
                variables={"input": {**base_vars, "pdfGcsPath": "connecteam-imports/25mb-recap.pdf"}},
                user=self.admin,
            )
            assert ok.errors is None, ok.errors
            payload = ok.data["importConnecteamRecapPdf"]
            assert payload["success"] is True, payload
            assert payload["queued"] is True
            assert payload["jobId"]
            mock_write.assert_called_once()
            mock_enq.assert_called_once()

            for bad_path in (
                "connecteam-imports/../secrets/key.pdf",
                "connecteam-imports/jobs/evil.json",
                "other-bucket/25mb.pdf",
            ):
                bad = await _run_schema(
                    schema_spark,
                    GRAPHQL_ENDPOINTS["spark"],
                    mutation,
                    variables={"input": {**base_vars, "pdfGcsPath": bad_path}},
                    user=self.admin,
                )
                assert bad.errors is None, bad.errors
                assert bad.data["importConnecteamRecapPdf"]["success"] is False, bad_path

    @pytest.mark.asyncio
    async def test_parse_connecteam_recap_pdf_via_gcs_for_over_15mb_pdf(self):
        from config.schema_spark import schema_spark

        mutation = """
        mutation ParseCT($input: ParseConnecteamRecapPdfInput!) {
          parseConnecteamRecapPdf(input: $input) {
            success
            message
            matchedCount
            totalConsumer
          }
        }
        """
        parsed = SimpleNamespace(
            raw_pairs={"Total Consumers": "42"},
            page_texts=["Total Consumers: 42"],
            images=[],
        )
        # Simulated >15MB PDF payload fetched from GCS rather than uploaded in GraphQL body
        huge_fake_pdf = b"%PDF-1.4\n" + (b"0" * (16 * 1024 * 1024))

        with (
            mock.patch("utils.gcs.download_blob_bytes", return_value=huge_fake_pdf),
            mock.patch("recaps.mutations.download_blob_bytes", return_value=huge_fake_pdf, create=True),
            mock.patch("recaps.connecteam.parse_pdf_bytes", return_value=parsed),
            mock.patch("recaps.connecteam.map_legacy_fields", return_value=({"total_consumer": "42"}, 1)),
        ):
            ok = await _run_schema(
                schema_spark,
                GRAPHQL_ENDPOINTS["spark"],
                mutation,
                variables={"input": {"pdfGcsPath": "connecteam-imports/25mb-recap.pdf"}},
                user=self.admin,
            )
            assert ok.errors is None, ok.errors
            payload = ok.data["parseConnecteamRecapPdf"]
            assert payload["success"] is True, payload
            assert payload["matchedCount"] == 1
            assert payload["totalConsumer"] == "42"

            for bad_path in (
                "connecteam-imports/../secrets/key.pdf",
                "connecteam-imports/jobs/evil.json",
                "uploads/outside-prefix.pdf",
            ):
                bad = await _run_schema(
                    schema_spark,
                    GRAPHQL_ENDPOINTS["spark"],
                    mutation,
                    variables={"input": {"pdfGcsPath": bad_path}},
                    user=self.admin,
                )
                assert bad.errors is None, bad.errors
                assert bad.data["parseConnecteamRecapPdf"]["success"] is False, bad_path

    def test_field_ba_upload_url_and_9mb_voice_transcribe_compatible_with_15mb_cap(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.utils import timezone
        from ambassadors.models import Ambassador
        from events.checkin_tokens import make_checkin_session_token

        ba = Ambassador.objects.create(
            user=self.ambassador,
            created_by=self.get_system_user(),
            updated_by=self.get_system_user(),
        )
        self.event.walkup_code = "WALKUP9M"
        self.event.date = timezone.now()
        self.event.save(update_fields=["walkup_code", "date"])
        session_token = make_checkin_session_token(self.event.id, ba.id)

        cap_15mb = 15 * 1024 * 1024
        with override_settings(
            DATA_UPLOAD_MAX_MEMORY_SIZE=cap_15mb,
            FILE_UPLOAD_MAX_MEMORY_SIZE=cap_15mb,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=False,
        ):
            client = Client()
            with mock.patch(
                "utils.gcs.generate_upload_url",
                return_value="https://storage.googleapis.com/signed-put",
            ):
                up_resp = client.post(
                    "/api/public/checkin/WALKUP9M/upload-url",
                    data=json.dumps({
                        "session": session_token,
                        "filename": "field-video.mp4",
                        "contentType": "video/mp4",
                    }),
                    content_type="application/json",
                )
            assert up_resp.status_code == 200, (up_resp.status_code, up_resp.content)
            up_body = up_resp.json()
            assert up_body["uploadUrl"] == "https://storage.googleapis.com/signed-put"
            assert up_body["blobName"].startswith(f"recap_files/checkin/{self.event.uuid}/")

            # 9MB voice recording is under VOICE_AUDIO_MAX_BYTES (10MB) and 15MB Django cap
            audio_9mb = SimpleUploadedFile(
                "shift-9mb.webm",
                b"\x1a\x45\xdf\xa3" + (b"\x00" * (9 * 1024 * 1024 - 4)),
                content_type="audio/webm",
            )
            with (
                mock.patch("utils.ai_text.transcribe_audio", return_value="Sampled 45 shoppers."),
                mock.patch(
                    "events.checkin_views.structure_transcript",
                    return_value={"available": True, "fills": [], "values": [], "filledCount": 0},
                ),
            ):
                voice_resp = client.post(
                    "/api/public/checkin/WALKUP9M/voice-transcribe",
                    data={"session": session_token, "audio": audio_9mb},
                )
            assert voice_resp.status_code == 200, (voice_resp.status_code, voice_resp.content)
            voice_body = voice_resp.json()
            assert voice_body["transcribed"] is True
            assert voice_body["transcript"] == "Sampled 45 shoppers."


@pytest.mark.django_db(transaction=True)
class TestGoogleCalendarConnectionEncryptionDB(_DBBase):
    """F10 (DB): DB-persisted GoogleCalendarConnection decryption across SECRET_KEY -> FIELD_ENCRYPTION_KEY."""

    def test_persisted_connection_rotates_and_reads_legacy_tokens(self):
        legacy_fernet = _legacy_secret_fernet(settings.SECRET_KEY)

        with override_settings(FIELD_ENCRYPTION_KEY=""):
            conn = GoogleCalendarConnection.objects.create(
                user=self.admin,
                access_token="placeholder",
                created_by=self.admin,
            )
            conn.set_access_token("db-legacy-access")
            conn.set_refresh_token("db-legacy-refresh")
            conn.save()

        new_key = Fernet.generate_key().decode("ascii")
        with override_settings(FIELD_ENCRYPTION_KEY=new_key):
            reloaded = GoogleCalendarConnection.objects.get(pk=conn.pk)
            assert reloaded.get_access_token() == "db-legacy-access"
            assert reloaded.get_refresh_token() == "db-legacy-refresh"

            reloaded.set_access_token("db-new-access")
            reloaded.set_refresh_token("db-new-refresh")
            reloaded.save()

            reloaded2 = GoogleCalendarConnection.objects.get(pk=conn.pk)
            assert reloaded2.get_access_token() == "db-new-access"
            assert reloaded2.get_refresh_token() == "db-new-refresh"

        with pytest.raises(InvalidToken):
            legacy_fernet.decrypt(reloaded2.access_token.encode("utf-8"))


@pytest.mark.django_db(transaction=True)
class TestInternalCronEndpointAuthDB(_DBBase):
    """F15 (DB): /internal/cron/* endpoints reject missing/bad secrets (503/401) and accept valid X-Cron-Secret."""

    def test_cron_endpoints_auth_and_csrf_exempt(self):
        csrf_client = Client(enforce_csrf_checks=True)
        test_paths = [
            "/internal/cron/check-cron-health",
            "/internal/cron/abuse-usage-watch",
            "/internal/cron/clock-links",
            "/internal/cron/noshow-cascade",
        ]

        # 1. Missing INTERNAL_CRON_SECRET -> 503 fail-closed
        with override_settings(INTERNAL_CRON_SECRET=""):
            for path in test_paths:
                r = csrf_client.post(path, HTTP_X_CRON_SECRET="anything")
                assert r.status_code == 503, (path, r.status_code, r.content)

        # 2. Bad or missing X-Cron-Secret -> 401
        with override_settings(INTERNAL_CRON_SECRET="super-cron-secret"):
            for path in test_paths:
                r_missing = csrf_client.post(path)
                assert r_missing.status_code == 401, (path, r_missing.status_code)
                r_bad = csrf_client.post(path, HTTP_X_CRON_SECRET="wrong-secret")
                assert r_bad.status_code == 401, (path, r_bad.status_code)

            # 3. Valid X-Cron-Secret -> 200 (CSRF-exempt POST works even with enforce_csrf_checks=True)
            with mock.patch("django.core.management.call_command"):
                r_ok = csrf_client.post(
                    "/internal/cron/check-cron-health",
                    HTTP_X_CRON_SECRET="super-cron-secret",
                )
            assert r_ok.status_code == 200, (r_ok.status_code, r_ok.content)
            assert r_ok.json().get("ok") is True


@pytest.mark.django_db(transaction=True)
class TestDisallowedHostNoiseGuardDB(_DBBase):
    """M2 (DB): DisallowedHost scanner 400s never create BackendErrorEvent rows, while real errors still record."""

    def test_disallowed_host_excluded_while_request_and_suspicious_file_record(self):
        import logging

        from digest.models import BackendErrorEvent
        from utils.error_monitor import _EXCLUDED_LOGGER_PREFIXES

        assert "django.security.DisallowedHost" in _EXCLUDED_LOGGER_PREFIXES

        before_count = BackendErrorEvent.objects.count()
        with override_settings(ALLOWED_HOSTS=["api.igniteproductions.co"]):
            resp = Client().get("/api/public/sandbox-brand", HTTP_HOST="scanner.invalid")
        assert resp.status_code == 400
        assert BackendErrorEvent.objects.count() == before_count
        assert not BackendErrorEvent.objects.filter(signature__contains="DisallowedHost").exists()

        logging.getLogger("django.request").error("E2E Internal Server Error: /boom")
        logging.getLogger("django.security.SuspiciousFileOperation").error(
            "E2E Attempted access to /etc/passwd"
        )
        assert BackendErrorEvent.objects.filter(signature__startswith="django.request:").exists()
        assert BackendErrorEvent.objects.filter(
            signature__startswith="django.security.SuspiciousFileOperation:"
        ).exists()


@pytest.mark.django_db(transaction=True)
class TestRelayApqE2EDB(_DBBase):
    """R6a / F17 (DB): Relay APQ miss, registration, LRU hit, Postgres fallback, strict mode, and guardrails."""

    @pytest.fixture(autouse=True)
    def _apq_setup(self, _setup):
        from utils.abuse.persisted_queries import clear_persisted_query_cache

        clear_persisted_query_cache()
        self.settings.GRAPHQL_REQUIRE_PERSISTED_QUERIES = False
        self.settings.GRAPHQL_PERSISTED_QUERY_CACHE_SIZE = 2048
        yield
        clear_persisted_query_cache()

    @staticmethod
    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _jwt_headers(user) -> dict[str, str]:
        from gqlauth.jwt.types_ import TokenType

        return {"Authorization": f"JWT {TokenType.from_user(user).token}"}

    @pytest.mark.asyncio
    async def test_apq_miss_registration_lru_hit_and_cold_lru_postgres_fallback(self):
        from urllib.parse import urlencode

        from asgiref.sync import sync_to_async
        from utils.abuse.models import PersistedQuery
        from utils.abuse.persisted_queries import clear_persisted_query_cache

        ac = AsyncClient()
        query = "query E2EApqClients { __typename }"
        digest = self._sha256(query)

        # 1. Cold hash-only POST -> 200 PERSISTED_QUERY_NOT_FOUND
        miss = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({
                "operationName": "E2EApqClients",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": digest}},
            }),
            content_type="application/json",
        )
        assert miss.status_code == 200
        miss_body = miss.json()
        assert miss_body["data"] is None
        assert miss_body["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_NOT_FOUND"

        # 2. Retry with query + matching sha256Hash -> 200 & PersistedQuery persisted
        reg = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({
                "query": query,
                "operationName": "E2EApqClients",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": digest}},
            }),
            content_type="application/json",
        )
        assert reg.status_code == 200
        assert reg.json() == {"data": {"__typename": "Query"}}
        assert await sync_to_async(PersistedQuery.objects.filter(sha256_hash=digest).exists)()

        # 3. Hash-only POST hits LRU with 0 Postgres PersistedQuery lookups
        with pytest.MonkeyPatch.context() as mp:
            def _no_db(*_args, **_kwargs):
                raise AssertionError("Expected in-memory LRU hit without DB query")

            mp.setattr(PersistedQuery.objects, "filter", _no_db)
            lru_hit = await ac.post(
                GRAPHQL_ENDPOINTS["clients"],
                data=json.dumps({
                    "operationName": "E2EApqClients",
                    "extensions": {"persistedQuery": {"version": 1, "sha256Hash": digest}},
                }),
                content_type="application/json",
            )
        assert lru_hit.status_code == 200
        assert lru_hit.json() == {"data": {"__typename": "Query"}}

        # 4. Clear LRU -> hash-only POST falls back to Postgres PersistedQuery
        clear_persisted_query_cache()
        pg_hit = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({
                "operationName": "E2EApqClients",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": digest}},
            }),
            content_type="application/json",
        )
        assert pg_hit.status_code == 200
        assert pg_hit.json() == {"data": {"__typename": "Query"}}

        # 5. Spark schema APQ + GET ?extensions=... with Accept: */* under DEBUG=False
        spark_q = "query E2EApqSpark { __typename }"
        spark_sha = self._sha256(spark_q)
        spark_reg = await ac.post(
            GRAPHQL_ENDPOINTS["spark"],
            data=json.dumps({
                "query": spark_q,
                "operationName": "E2EApqSpark",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": spark_sha}},
            }),
            content_type="application/json",
        )
        assert spark_reg.status_code == 200
        assert spark_reg.json() == {"data": {"__typename": "Query"}}

        clear_persisted_query_cache()
        qs = urlencode({
            "operationName": "E2EApqSpark",
            "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": spark_sha}}),
        })
        get_resp = await ac.get(f"{GRAPHQL_ENDPOINTS['spark']}?{qs}", HTTP_ACCEPT="*/*")
        assert get_resp.status_code == 200
        assert get_resp.json() == {"data": {"__typename": "Query"}}

    @pytest.mark.asyncio
    async def test_apq_hash_mismatch_and_invalid_query_not_persisted(self):
        from asgiref.sync import sync_to_async
        from utils.abuse.models import AuditLogEntry, PersistedQuery

        ac = AsyncClient()
        wrong_sha = "a" * 64
        mismatch = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({
                "query": "query MismatchE2E { __typename }",
                "operationName": "MismatchE2E",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": wrong_sha}},
            }),
            content_type="application/json",
        )
        assert mismatch.status_code == 200
        assert mismatch.json()["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_HASH_MISMATCH"
        assert not await sync_to_async(PersistedQuery.objects.filter(sha256_hash=wrong_sha).exists)()
        assert await sync_to_async(
            AuditLogEntry.objects.filter(
                kind=AuditLogEntry.KIND_PERSISTED_QUERY,
                success=False,
                detail="persisted_query_hash_mismatch",
            ).exists
        )()

        # Invalid GraphQL query with valid matching sha256Hash must NOT be persisted
        bad_q = "query InvalidE2E { totallyNonexistentFieldR6a }"
        bad_sha = self._sha256(bad_q)
        bad_resp = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({
                "query": bad_q,
                "operationName": "InvalidE2E",
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": bad_sha}},
            }),
            content_type="application/json",
        )
        assert bad_resp.status_code == 200
        assert bad_resp.json().get("errors")
        assert not await sync_to_async(PersistedQuery.objects.filter(sha256_hash=bad_sha).exists)()

    @pytest.mark.asyncio
    async def test_apq_require_persisted_queries_strict_vs_permissive_and_guardrails(self):
        from asgiref.sync import sync_to_async
        from utils.abuse.models import AuditLogEntry, PersistedQuery
        from utils.abuse.persisted_queries import PersistedQueryExtension

        # 1. PersistedQueryExtension sits at index 0 across all 4 schemas
        for name, (schema, _path) in _all_schemas().items():
            assert list(schema.extensions)[0] is PersistedQueryExtension, (
                f"PersistedQueryExtension must be index 0 on {name}"
            )

        ac = AsyncClient()
        # 2. Strict mode: GRAPHQL_REQUIRE_PERSISTED_QUERIES=True
        self.settings.GRAPHQL_REQUIRE_PERSISTED_QUERIES = True
        pre_q = "query PreRegisteredStrict { __typename }"
        pre_sha = self._sha256(pre_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=pre_sha,
            doc_id="e2e-strict-doc-1",
            operation_name="PreRegisteredStrict",
            query=pre_q,
        )

        # Pre-registered hash-only and doc_id POSTs succeed
        ok_hash = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"extensions": {"persistedQuery": {"version": 1, "sha256Hash": pre_sha}}}),
            content_type="application/json",
        )
        assert ok_hash.status_code == 200
        assert ok_hash.json() == {"data": {"__typename": "Query"}}

        ok_doc = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"doc_id": "e2e-strict-doc-1"}),
            content_type="application/json",
        )
        assert ok_doc.status_code == 200
        assert ok_doc.json() == {"data": {"__typename": "Query"}}

        # Raw query & unregistered registration rejected with PERSISTED_QUERY_REQUIRED
        raw_resp = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"query": "{ __typename }"}),
            content_type="application/json",
        )
        assert raw_resp.json()["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_REQUIRED"

        unreg_q = "query UnregStrict { __typename }"
        unreg_resp = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({
                "query": unreg_q,
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": self._sha256(unreg_q)}},
            }),
            content_type="application/json",
        )
        assert unreg_resp.json()["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_REQUIRED"
        assert await sync_to_async(
            AuditLogEntry.objects.filter(
                kind=AuditLogEntry.KIND_PERSISTED_QUERY,
                success=False,
                detail="persisted_query_required",
            ).count
        )() >= 2

        # 3. Permissive mode: APQ-resolved queries still enforce introspection, alias cap & rate limits
        self.settings.GRAPHQL_REQUIRE_PERSISTED_QUERIES = False
        intro_q = "{ __schema { queryType { name } } }"
        intro_sha = self._sha256(intro_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=intro_sha, operation_name="IntroE2E", query=intro_q
        )
        anon_intro = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"extensions": {"persistedQuery": {"version": 1, "sha256Hash": intro_sha}}}),
            content_type="application/json",
        )
        assert "Introspection is disabled" in anon_intro.json()["errors"][0]["message"]

        headers = await sync_to_async(self._jwt_headers)(self.brand)
        alias_q = "{ " + " ".join(f"a{i}: __typename" for i in range(25)) + " }"
        alias_sha = self._sha256(alias_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=alias_sha, operation_name="AliasE2E", query=alias_q
        )
        alias_res = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"extensions": {"persistedQuery": {"version": 1, "sha256Hash": alias_sha}}}),
            content_type="application/json",
            headers=headers,
        )
        assert alias_res.json()["errors"][0]["extensions"]["code"] == "QUERY_TOO_COMPLEX"

        self.settings.ABUSE_GQL_USER_PER_MINUTE = 1
        ping_q = "query ApqRateE2E { __typename }"
        ping_sha = self._sha256(ping_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=ping_sha, operation_name="ApqRateE2E", query=ping_q
        )
        r1 = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"extensions": {"persistedQuery": {"version": 1, "sha256Hash": ping_sha}}}),
            content_type="application/json",
            headers=headers,
        )
        assert r1.json() == {"data": {"__typename": "Query"}}
        r2 = await ac.post(
            GRAPHQL_ENDPOINTS["clients"],
            data=json.dumps({"extensions": {"persistedQuery": {"version": 1, "sha256Hash": ping_sha}}}),
            content_type="application/json",
            headers=headers,
        )
        assert r2.json()["errors"][0]["extensions"]["code"] == "RATE_LIMITED"


@pytest.mark.django_db(transaction=True)
class TestWebpThumbnailsE2EDB(_DBBase):
    """R6b / F18 (DB): WebP thumbnails, immutable caching, JPEG/Accept fallbacks, private media, prewarm & WeasyPrint."""

    @staticmethod
    def _make_jpeg_bytes(width: int = 1200, height: int = 800) -> bytes:
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (width, height), color=(210, 90, 45)).save(buf, format="JPEG", quality=90)
        return buf.getvalue()

    def _gcs_store_patches(self, initial_blobs: dict[str, tuple[bytes, str]]):
        store: dict[str, tuple[bytes, str]] = dict(initial_blobs)

        def _exists(blob: str) -> bool:
            return blob in store

        def _download(blob: str) -> bytes | None:
            item = store.get(blob)
            return item[0] if item else None

        def _upload(blob: str, data: bytes, *, content_type: str = "application/octet-stream", **_kwargs):
            store[blob] = (data, content_type)

        def _public_url(blob: str) -> str:
            return f"https://storage.googleapis.com/spark-test-bkt/{blob.lstrip('/')}"

        return store, (
            mock.patch("utils.thumb_views.blob_exists", side_effect=_exists),
            mock.patch("utils.thumb_views.download_blob_bytes", side_effect=_download),
            mock.patch("utils.thumb_views.upload_bytes", side_effect=_upload),
            mock.patch("utils.thumb_views.public_url", side_effect=_public_url),
        )

    def test_thumb_endpoint_serves_webp_immutable_and_respects_format_and_accept_fallbacks(self):
        import io
        from PIL import Image
        from utils import thumb_views

        assert thumb_views._WEBP_QUALITY == 80
        orig_jpeg = self._make_jpeg_bytes(1200, 800)
        store, patches = self._gcs_store_patches({
            "recaps/e2e-photo.jpg": (orig_jpeg, "image/jpeg"),
            "recaps/pdfs/test.pdf": (b"%PDF-1.4\n%fake", "application/pdf"),
        })

        with override_settings(
            GS_BUCKET_NAME="spark-test-bkt",
            PRIVATE_MEDIA_ENABLED=False,
            ABUSE_HTTP_RATE_LIMIT_ENABLED=False,
        ), patches[0], patches[1], patches[2], patches[3]:
            client = Client()

            # 1. Default request -> 302 to .webp thumb with immutable Cache-Control + Vary: Accept
            r_webp = client.get("/api/public/img/thumb", {"path": "recaps/e2e-photo.jpg", "w": "400"})
            assert r_webp.status_code == 302
            assert r_webp.headers["Location"].endswith("thumbs/w400/recaps/e2e-photo.jpg.webp")
            assert r_webp.headers["Cache-Control"] == "public, max-age=31536000, immutable"
            assert "Accept" in r_webp.headers.get("Vary", "")

            webp_key = "thumbs/w400/recaps/e2e-photo.jpg.webp"
            assert webp_key in store
            webp_bytes, webp_ct = store[webp_key]
            assert webp_ct == "image/webp"
            with Image.open(io.BytesIO(webp_bytes)) as im:
                assert im.format == "WEBP"
                assert im.width == 400

            # 2. Explicit ?format=jpg fallback -> 302 to .jpg thumb
            r_fmt_jpg = client.get(
                "/api/public/img/thumb",
                {"path": "recaps/e2e-photo.jpg", "w": "400", "format": "jpg"},
            )
            assert r_fmt_jpg.status_code == 302
            assert r_fmt_jpg.headers["Location"].endswith("thumbs/w400/recaps/e2e-photo.jpg.jpg")
            assert "Accept" in r_fmt_jpg.headers.get("Vary", "")
            jpg_bytes, jpg_ct = store["thumbs/w400/recaps/e2e-photo.jpg.jpg"]
            assert jpg_ct == "image/jpeg"
            with Image.open(io.BytesIO(jpg_bytes)) as im:
                assert im.format == "JPEG"
                assert im.width == 400

            # 3. Non-WebP Accept header (WeasyPrint / legacy client) -> 302 to .jpg thumb
            from django.core.cache import cache

            store.pop("thumbs/w400/recaps/e2e-photo.jpg.jpg", None)
            cache.clear()
            r_accept_jpg = client.get(
                "/api/public/img/thumb",
                {"path": "recaps/e2e-photo.jpg", "w": "400"},
                HTTP_ACCEPT="image/jpeg, image/png",
            )
            assert r_accept_jpg.status_code == 302
            assert r_accept_jpg.headers["Location"].endswith("thumbs/w400/recaps/e2e-photo.jpg.jpg")
            assert "Accept" in r_accept_jpg.headers.get("Vary", "")

            # 4. WebP encode error degrades gracefully to existing .jpg thumb (or original blob), never 500
            store.pop(webp_key, None)
            cache.clear()
            with mock.patch("utils.thumb_views._encode_webp", side_effect=RuntimeError("webp encoder down")):
                r_fallback_jpg = client.get("/api/public/img/thumb", {"path": "recaps/e2e-photo.jpg", "w": "400"})
                assert r_fallback_jpg.status_code == 302
                assert r_fallback_jpg.headers["Location"].endswith("thumbs/w400/recaps/e2e-photo.jpg.jpg")

                store.pop("thumbs/w400/recaps/e2e-photo.jpg.jpg", None)
                cache.clear()
                r_fallback_orig = client.get("/api/public/img/thumb", {"path": "recaps/e2e-photo.jpg", "w": "400"})
                assert r_fallback_orig.status_code == 302
                assert r_fallback_orig.headers["Location"].endswith("/recaps/e2e-photo.jpg")

            # 5. PDF returns 404
            r_pdf = client.get("/api/public/img/thumb", {"path": "recaps/pdfs/test.pdf", "w": "400"})
            assert r_pdf.status_code == 404

    def test_thumb_private_media_and_recap_prewarm_and_gallery_pdf_untouched(self):
        from recaps.photo_gallery import _image_url
        from utils import private_media, thumb_views

        orig_jpeg = self._make_jpeg_bytes(1200, 800)
        store, patches = self._gcs_store_patches({
            "recaps/private-photo.jpg": (orig_jpeg, "image/jpeg"),
        })

        private_media.clear_signed_cache()
        try:
            with override_settings(
                GS_BUCKET_NAME="spark-test-bkt",
                PRIVATE_MEDIA_ENABLED=True,
                PUBLIC_API_BASE_URL="https://api.igniteproductions.co",
                ABUSE_HTTP_RATE_LIMIT_ENABLED=False,
            ), patches[0], patches[1], patches[2], patches[3], mock.patch(
                "utils.gcs.generate_download_url",
                side_effect=lambda b, **_kw: f"https://storage.googleapis.com/signed/{b}?X-Goog-Signature=sig",
            ):
                media_tok_url = private_media.media_url("recaps/private-photo.jpg")
                assert media_tok_url and "/api/public/media/o/" in media_tok_url

                resp = Client().get("/api/public/img/thumb", {"path": media_tok_url, "w": "400"})
                assert resp.status_code == 302
                assert "thumbs/w400/recaps/private-photo.jpg.webp" in resp.headers["Location"]
                assert resp.headers["Cache-Control"].startswith("private, max-age=")
                assert resp.headers.get("Referrer-Policy") == "no-referrer"
                assert "Accept" in resp.headers.get("Vary", "")
        finally:
            private_media.clear_signed_cache()

        # Pre-warmer materialize_thumbs_from_bytes creates both w400 and w800 WebP blobs
        with override_settings(GS_BUCKET_NAME="spark-test-bkt", PRIVATE_MEDIA_ENABLED=False), (
            patches[0]
        ), patches[1], patches[2], patches[3]:
            written = thumb_views.materialize_thumbs_from_bytes("recaps/prewarm.jpg", orig_jpeg)
            assert set(written) == {
                "thumbs/w400/recaps/prewarm.jpg.webp",
                "thumbs/w800/recaps/prewarm.jpg.webp",
            }
            assert "thumbs/w400/recaps/prewarm.jpg.webp" in store
            assert "thumbs/w800/recaps/prewarm.jpg.webp" in store

            # recaps.photo_gallery._image_url stays on original public URL for WeasyPrint PDFs
            fake_file = SimpleNamespace(name="recaps/prewarm.jpg")
            fake_recap_file = SimpleNamespace(url=fake_file)
            assert _image_url(fake_recap_file) == "https://storage.googleapis.com/spark-test-bkt/recaps/prewarm.jpg"


@pytest.mark.django_db(transaction=True)
class TestProgramPacingE2EDB(AmbassadorsGraphQLTestCase):
    """R8 / F20 (DB): programPacing counts, territory filters, clearTargetCount, target=0 & tenant scoping."""

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        from config.schema_client import schema_clients
        from events import models as em
        from recaps import models as rm

        settings.DEBUG = False
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = GRAPHQL_ENDPOINTS["clients"]
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="R8 Pacing Brand")
        self.other_tenant = self.create_tenant(name="R8 Other Brand")
        self.admin = self.create_user(
            username="r8_admin@igniteproductions.co",
            email="r8_admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="r8_client@brand.test",
            email="r8_client@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.tx, _ = em.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.sys}
        )
        self.ca, _ = em.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": self.sys}
        )
        self.loc_tx = self.create_location(name="Austin", code="ATX", zip_code="78701", tenant=self.tenant)
        self.loc_ca = self.create_location(name="Los Angeles", code="LAX", zip_code="90001", tenant=self.tenant)
        self.wf = self.create_retailer(
            name="Whole Foods", address="525 N Lamar Blvd", store_contact="mgr", location=self.loc_tx, tenant=self.tenant
        )
        self.sprouts = self.create_retailer(
            name="Sprouts", address="100 Sunset Blvd", store_contact="mgr", location=self.loc_ca, tenant=self.tenant
        )
        self.rt = self.create_request_type("Retail Sampling", self.tenant)
        self.st_sched = self.create_request_status("Scheduled", self.tenant)
        self.st_done = self.create_request_status("Done", self.tenant)
        self.et = self.create_event_type("Retail Sampling", self.tenant)
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="R8 Template", event_type=self.et, tenant=self.tenant, created_by=self.sys
        )

    @pytest.mark.asyncio
    async def test_program_pacing_counts_territory_filters_zero_missing_and_tenant_scoping(self):
        from datetime import datetime, timezone as _tz
        from asgiref.sync import sync_to_async
        from events import models as em
        from recaps import models as rm

        create_m = """
        mutation CreatePlan($input: CreateActivationPlanInput!) {
          createActivationPlan(input: $input) {
            success
            activationPlan { id name targetCount }
          }
        }
        """
        update_m = """
        mutation UpdatePlan($input: UpdateActivationPlanInput!) {
          updateActivationPlan(input: $input) {
            success
            activationPlan { id targetCount }
          }
        }
        """
        pacing_q = """
        query ProgramPacing($tenantId: ID!, $activationPlanId: ID, $states: [String!], $chains: [String!]) {
          programPacing(tenantId: $tenantId, activationPlanId: $activationPlanId, states: $states, chains: $chains) {
            completed
            scheduled
            target
            remaining
            pacePct
            planName
          }
        }
        """

        created = await self._execute_mutation(
            create_m,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "name": "Q4 Wave E2E",
                    "targetCount": 10,
                    "startDate": "2026-10-01",
                    "endDate": "2026-12-31",
                }
            },
            user=self.admin,
        )
        assert created.errors is None, created.errors
        plan_id = created.data["createActivationPlan"]["activationPlan"]["id"]

        def _seed():
            plan = em.ActivationPlan.objects.get(id=int(plan_id))
            other_plan = em.ActivationPlan.objects.create(
                tenant=self.other_tenant, name="Foreign Plan", target_count=5, created_by=self.sys
            )
            dt = datetime(2026, 11, 15, 18, 0, tzinfo=_tz.utc)

            # Completed event (approved CustomRecap) in TX / Whole Foods
            r1 = em.Request.objects.create(
                name="WF Austin", date=dt, address="525 N Lamar Blvd, Austin, TX",
                request_type=self.rt, status=self.st_done, tenant=self.tenant,
                retailer=self.wf, state=self.tx, location=self.loc_tx, activation_plan=plan, created_by=self.sys,
            )
            e1 = em.Event.objects.create(
                name="WF Austin", date=dt, tenant=self.tenant, request=r1,
                retailer=self.wf, state=self.tx, location=self.loc_tx, created_by=self.sys,
            )
            rm.CustomRecap.objects.create(
                name="CR1", event=e1, tenant=self.tenant, custom_recap_template=self.tpl,
                approved=True, submitted_at=dt, created_by=self.sys,
            )

            # Scheduled request (unapproved recap) in CA / Sprouts
            r2 = em.Request.objects.create(
                name="Sprouts LA", date=dt, address="100 Sunset Blvd, Los Angeles, CA",
                request_type=self.rt, status=self.st_sched, tenant=self.tenant,
                retailer=self.sprouts, state=self.ca, location=self.loc_ca, activation_plan=plan, created_by=self.sys,
            )
            e2 = em.Event.objects.create(
                name="Sprouts LA", date=dt, tenant=self.tenant, request=r2,
                retailer=self.sprouts, state=self.ca, location=self.loc_ca, created_by=self.sys,
            )
            rm.CustomRecap.objects.create(
                name="CR2 unapproved", event=e2, tenant=self.tenant, custom_recap_template=self.tpl,
                approved=False, submitted_at=dt, created_by=self.sys,
            )

            # Soft-deleted request (must be excluded)
            em.Request.objects.create(
                name="Deleted Req", date=dt, deleted_at=dt, address="Austin, TX",
                request_type=self.rt, status=self.st_done, tenant=self.tenant,
                retailer=self.wf, state=self.tx, location=self.loc_tx, activation_plan=plan, created_by=self.sys,
            )
            return str(other_plan.id)

        other_plan_id = await sync_to_async(_seed)()

        res = await self._execute_mutation(
            pacing_q,
            {"tenantId": str(self.tenant.id), "activationPlanId": plan_id},
            user=self.client_user,
        )
        assert res.errors is None, res.errors
        p = res.data["programPacing"]
        assert p == {
            "completed": 1,
            "scheduled": 1,
            "target": 10,
            "remaining": 8,
            "pacePct": 10.0,
            "planName": "Q4 Wave E2E",
        }

        # Territory filter TX + Whole Foods
        res_tx = await self._execute_mutation(
            pacing_q,
            {"tenantId": str(self.tenant.id), "activationPlanId": plan_id, "states": ["TX"], "chains": ["Whole Foods"]},
            user=self.client_user,
        )
        assert res_tx.errors is None
        assert res_tx.data["programPacing"]["completed"] == 1
        assert res_tx.data["programPacing"]["scheduled"] == 0
        assert res_tx.data["programPacing"]["remaining"] == 9

        # Missing & foreign activationPlanId -> GraphQL error "Plan not found."
        for bad_pid in ("9999999", other_plan_id):
            bad_plan = await self._execute_mutation(
                pacing_q,
                {"tenantId": str(self.tenant.id), "activationPlanId": bad_pid},
                user=self.client_user,
            )
            assert bad_plan.errors and "Plan not found." in bad_plan.errors[0].message

        # Foreign tenant denied
        foreign = await self._execute_mutation(
            pacing_q,
            {"tenantId": str(self.other_tenant.id)},
            user=self.client_user,
        )
        assert foreign.errors and "Not allowed for this tenant." in foreign.errors[0].message

        # clearTargetCount -> target=None, remaining=None, pacePct=None
        await self._execute_mutation(update_m, {"input": {"id": plan_id, "clearTargetCount": True}}, user=self.admin)
        res_none = await self._execute_mutation(
            pacing_q,
            {"tenantId": str(self.tenant.id), "activationPlanId": plan_id},
            user=self.client_user,
        )
        assert res_none.data["programPacing"]["target"] is None
        assert res_none.data["programPacing"]["remaining"] is None
        assert res_none.data["programPacing"]["pacePct"] is None

        # targetCount=0 -> target=0, remaining=0, pacePct=None
        await self._execute_mutation(update_m, {"input": {"id": plan_id, "targetCount": 0}}, user=self.admin)
        res_zero = await self._execute_mutation(
            pacing_q,
            {"tenantId": str(self.tenant.id), "activationPlanId": plan_id},
            user=self.client_user,
        )
        assert res_zero.data["programPacing"]["target"] == 0
        assert res_zero.data["programPacing"]["remaining"] == 0
        assert res_zero.data["programPacing"]["pacePct"] is None


@pytest.mark.django_db(transaction=True)
class TestClientLiveActivationsE2EDB(AmbassadorsGraphQLTestCase):
    """R9 / F21 (DB): clientLiveActivations zero-PII, receipt exclusion, territory, and liveShiftBoard hardened."""

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        from config.schema_client import schema_clients
        from events import models as em
        from recaps import models as rm

        settings.DEBUG = False
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = GRAPHQL_ENDPOINTS["clients"]
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="R9 Live Brand")
        self.other_tenant = self.create_tenant(name="R9 Foreign Brand")
        self.admin = self.create_user(
            username="r9_admin@igniteproductions.co",
            email="r9_admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="r9_client@brand.test",
            email="r9_client@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.tz_chi, _ = em.TimeZone.objects.get_or_create(
            name="America/Chicago", defaults={"code": "CST", "offset": -360}
        )
        self.tx, _ = em.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.sys}
        )
        self.ca, _ = em.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": self.sys}
        )
        self.loc_tx = self.create_location(name="Austin", code="ATX", zip_code="78701", tenant=self.tenant)
        self.loc_ca = self.create_location(name="LA", code="LAX", zip_code="90001", tenant=self.tenant)
        self.wf = self.create_retailer(
            name="Whole Foods", address="525 N Lamar Blvd, Austin, TX", store_contact="mgr",
            location=self.loc_tx, tenant=self.tenant,
        )
        self.sprouts = self.create_retailer(
            name="Sprouts", address="100 Sunset Blvd, Los Angeles, CA", store_contact="mgr",
            location=self.loc_ca, tenant=self.tenant,
        )
        self.et = self.create_event_type("Retail Sampling", self.tenant)
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="R9 Template", event_type=self.et, tenant=self.tenant, created_by=self.sys
        )
        self.ft = self.create_file_type("image")
        self.cat_photo = rm.FileRecapCategory.objects.create(
            name="Event Photos", tenant=self.tenant, created_by=self.sys
        )
        self.cat_receipt = rm.FileRecapCategory.objects.create(
            name="Receipt / Paperwork", tenant=self.tenant, created_by=self.sys
        )

    @pytest.mark.asyncio
    async def test_client_live_activations_zero_pii_territory_and_live_shift_board_hardened(self):
        from datetime import datetime, time as _time, timedelta, timezone as _tz
        from zoneinfo import ZoneInfo
        from asgiref.sync import sync_to_async
        from ambassadors.models import AmbassadorEvent, Attendance, LocationPing, Source
        from events import models as em
        from events.live_board import _ops_today
        from recaps import models as rm

        day = _ops_today()
        day_iso = day.isoformat()
        noon = datetime.combine(day, _time(12, 0), tzinfo=_tz.utc)

        def _seed():
            ba_user = self.create_user(
                username="r9_canary_ba@ba.test",
                email="canary.ba.email@example.com",
                role=self.roles["ambassador"],
                first_name="CanaryFirst",
                last_name="CanaryLast",
            )
            ba = self.create_ambassador(ba_user, phone="512-555-8888")
            start = datetime.combine(day, _time(14, 0), tzinfo=ZoneInfo("America/Chicago"))

            ev1 = em.Event.objects.create(
                name="WF Live Today",
                tenant=self.tenant,
                retailer=self.wf,
                location=self.loc_tx,
                state=self.tx,
                timezone=self.tz_chi,
                address="999 Canary Private St, Austin, TX 78701",
                date=noon,
                start_time=start,
                end_time=start + timedelta(hours=3),
                created_by=self.sys,
            )
            AmbassadorEvent.objects.create(
                ambassador=ba, event=ev1, tenant=self.tenant, is_approved=True, created_by=self.sys
            )
            src_in, _ = Source.objects.get_or_create(name="clock_in")
            Attendance.objects.create(
                clock_time=noon, coordinates=[30.2672, -97.7431], ambassador=ba, event=ev1, source=src_in
            )
            LocationPing.objects.create(
                ambassador=ba, event=ev1, lat=30.2688, lng=-97.7444,
                accuracy_meters=5.0, recorded_at=noon + timedelta(minutes=10), source="foreground",
            )

            ev2 = em.Event.objects.create(
                name="Sprouts Starting Soon",
                tenant=self.tenant,
                retailer=self.sprouts,
                location=self.loc_ca,
                state=self.ca,
                timezone=self.tz_chi,
                address="100 Sunset Blvd, Los Angeles, CA",
                date=noon,
                start_time=start + timedelta(hours=4),
                end_time=start + timedelta(hours=7),
                created_by=self.sys,
            )
            AmbassadorEvent.objects.create(
                ambassador=ba, event=ev2, tenant=self.tenant, is_approved=True, created_by=self.sys
            )

            ev_foreign = em.Event.objects.create(
                name="Foreign Today", tenant=self.other_tenant, date=noon, address="1 Foreign Ave", created_by=self.sys
            )
            AmbassadorEvent.objects.create(
                ambassador=ba, event=ev_foreign, tenant=self.other_tenant, is_approved=True, created_by=self.sys
            )

            cr = rm.CustomRecap.objects.create(
                name="Approved Live", event=ev1, tenant=self.tenant,
                custom_recap_template=self.tpl, approved=True, submitted_at=noon, created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="display", url="recaps/live.jpg", file_type=self.ft,
                file_recap_category=self.cat_photo, custom_recap=cr, created_by=self.sys,
            )
            rm.CustomRecapFile.objects.create(
                name="receipt", url="recaps/live-receipt.jpg", file_type=self.ft,
                file_recap_category=self.cat_receipt, custom_recap=cr, created_by=self.sys,
            )
            return str(ba.uuid)

        ba_uuid = await sync_to_async(_seed)()

        client_live_q = """
        query ClientLive($tenantId: ID, $date: String, $states: [String!], $chains: [String!]) {
          clientLiveActivations(tenantId: $tenantId, date: $date, states: $states, chains: $chains) {
            date
            totalToday
            onFloorCount
            startingSoonCount
            wrappedCount
            states
            activations { eventUuid store retailerName city state status }
            photos { id url store state category eventDate }
          }
        }
        """
        live_board_q = """
        query LiveBoard($date: String, $tenantId: ID) {
          liveShiftBoard(date: $date, tenantId: $tenantId) {
            eventUuid
          }
        }
        """

        res = await self._execute_mutation(
            client_live_q, {"tenantId": str(self.tenant.id), "date": day_iso}, user=self.client_user
        )
        assert res.errors is None, res.errors
        summary = res.data["clientLiveActivations"]
        assert summary["totalToday"] == 2
        assert summary["onFloorCount"] == 1
        assert summary["startingSoonCount"] == 1
        assert summary["wrappedCount"] == 0
        assert summary["states"] == ["CA", "TX"]
        assert len(summary["photos"]) == 1
        assert "live.jpg" in summary["photos"][0]["url"]

        blob = json.dumps(summary)
        for pii in (
            "CanaryFirst",
            "CanaryLast",
            "canary.ba.email@example.com",
            "512-555-8888",
            "999 Canary Private St",
            "30.2688",
            "-97.7444",
            ba_uuid,
        ):
            assert pii not in blob

        # Territory filter
        res_tx = await self._execute_mutation(
            client_live_q,
            {"tenantId": str(self.tenant.id), "date": day_iso, "states": ["TX"], "chains": ["Whole Foods"]},
            user=self.client_user,
        )
        assert res_tx.data["clientLiveActivations"]["totalToday"] == 1
        assert res_tx.data["clientLiveActivations"]["activations"][0]["state"] == "TX"

        # Foreign tenant -> empty summary
        res_foreign = await self._execute_mutation(
            client_live_q, {"tenantId": str(self.other_tenant.id), "date": day_iso}, user=self.client_user
        )
        assert res_foreign.errors is None
        assert res_foreign.data["clientLiveActivations"]["totalToday"] == 0
        assert res_foreign.data["clientLiveActivations"]["activations"] == []
        assert res_foreign.data["clientLiveActivations"]["photos"] == []

        # Non-admin client gets [] from liveShiftBoard; admin gets shifts
        res_client_board = await self._execute_mutation(
            live_board_q, {"tenantId": str(self.tenant.id), "date": day_iso}, user=self.client_user
        )
        assert res_client_board.errors is None
        assert res_client_board.data["liveShiftBoard"] == []

        res_admin_board = await self._execute_mutation(
            live_board_q, {"tenantId": str(self.tenant.id), "date": day_iso}, user=self.admin
        )
        assert res_admin_board.errors is None
        assert len(res_admin_board.data["liveShiftBoard"]) == 2


@pytest.mark.django_db(transaction=True)
class TestTerritoryPreferencesAndFiltersE2EDB(AmbassadorsGraphQLTestCase):
    """R10 / F22 (DB): myPreferences/setMyPreferences normalization + territoriesByTenant + 7 cross-surface filters."""

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        from django.core.cache import cache
        from config.schema_client import schema_clients
        from events import models as em
        from recaps import models as rm

        cache.clear()
        settings.DEBUG = False
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = GRAPHQL_ENDPOINTS["clients"]
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="R10 Brand A")
        self.tenant_b = self.create_tenant(name="R10 Brand B")
        self.client_user = self.create_user(
            username="r10_client@brand.test",
            email="r10_client@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        self.create_tenanted_user(self.client_user, self.tenant_b)

        self.tx, _ = em.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.sys}
        )
        self.ca, _ = em.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": self.sys}
        )
        self.loc_tx = self.create_location(name="Austin", code="ATX", zip_code="78701", tenant=self.tenant)
        self.loc_ca = self.create_location(name="LA", code="LAX", zip_code="90001", tenant=self.tenant)
        self.wf = self.create_retailer(
            name="Whole Foods", address="525 N Lamar Blvd, Austin, TX", store_contact="mgr",
            location=self.loc_tx, tenant=self.tenant,
        )
        self.sprouts = self.create_retailer(
            name="Sprouts", address="100 Sunset Blvd, Los Angeles, CA", store_contact="mgr",
            location=self.loc_ca, tenant=self.tenant,
        )
        self.client_row = self.create_client(name="R10 Client", email="c@r10.test", tenant=self.tenant)
        self.distro = self.create_distributor(
            name="R10 Distro", email="d@r10.test", location=self.loc_tx, tenant=self.tenant
        )
        self.rt = self.create_request_type("Retail Sampling", self.tenant)
        self.st_done = self.create_request_status("Done", self.tenant)
        self.et = self.create_event_type("Retail Sampling", self.tenant)
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="R10 Template", event_type=self.et, tenant=self.tenant, created_by=self.sys
        )
        self.ft = self.create_file_type("image")
        self.cat_photo = rm.FileRecapCategory.objects.create(
            name="Event Photos", tenant=self.tenant, created_by=self.sys
        )
        yield
        cache.clear()

    @pytest.mark.asyncio
    async def test_my_preferences_territory_normalization_and_per_tenant_isolation(self):
        my_prefs_q = "query { myPreferences { prefs } }"
        set_prefs_m = """
        mutation SetPrefs($input: SetMyPreferencesInput!) {
          setMyPreferences(input: $input) {
            success
            message
            preferences { prefs }
          }
        }
        """

        # Unauthenticated read returns defaults; write fails safely
        unauth_r = await self._execute_mutation(my_prefs_q, {}, user=AnonymousUser())
        assert unauth_r.errors is None
        assert "timezone" in unauth_r.data["myPreferences"]["prefs"]

        unauth_w = await self._execute_mutation(
            set_prefs_m, {"input": {"prefs": {"timezone": "America/Chicago"}}}, user=AnonymousUser()
        )
        assert unauth_w.data["setMyPreferences"]["success"] is False

        # Save baseline timezone + currency + normalized territory
        r1 = await self._execute_mutation(
            set_prefs_m,
            {
                "input": {
                    "prefs": {
                        "timezone": "America/Chicago",
                        "currency": "USD",
                        "territory": {
                            "states": [" fl ", "GA", "fl", "bad"],
                            "chains": [" Whole  Foods ", "whole foods"],
                            "mode": "territory",
                        },
                        "territoriesByTenant": {
                            str(self.tenant.id): {"states": ["tx"], "chains": ["HEB"], "mode": "territory"}
                        },
                    }
                }
            },
            user=self.client_user,
        )
        assert r1.errors is None, r1.errors
        assert r1.data["setMyPreferences"]["success"] is True
        p1 = r1.data["setMyPreferences"]["preferences"]["prefs"]
        assert p1["territory"] == {"states": ["FL", "GA"], "chains": ["Whole Foods"], "mode": "territory"}
        assert p1["territoriesByTenant"][str(self.tenant.id)] == {
            "states": ["TX"],
            "chains": ["HEB"],
            "mode": "territory",
        }

        # Sequential territoriesByTenant save for tenant_b preserves tenant A + timezone/currency
        r2 = await self._execute_mutation(
            set_prefs_m,
            {
                "input": {
                    "prefs": {
                        "territoriesByTenant": {
                            str(self.tenant_b.id): {"states": ["CA"], "chains": ["Sprouts"], "mode": "national"}
                        }
                    }
                }
            },
            user=self.client_user,
        )
        assert r2.data["setMyPreferences"]["success"] is True
        p2 = r2.data["setMyPreferences"]["preferences"]["prefs"]
        assert p2["timezone"] == "America/Chicago"
        assert p2["currency"] == "USD"
        assert str(self.tenant.id) in p2["territoriesByTenant"]
        assert str(self.tenant_b.id) in p2["territoriesByTenant"]

        # Invalid mode returns success=False without clobbering saved prefs
        bad_mode = await self._execute_mutation(
            set_prefs_m,
            {"input": {"prefs": {"territory": {"states": ["TX"], "chains": [], "mode": "mars"}}}},
            user=self.client_user,
        )
        assert bad_mode.data["setMyPreferences"]["success"] is False
        after = await self._execute_mutation(my_prefs_q, {}, user=self.client_user)
        assert after.data["myPreferences"]["prefs"]["territory"]["states"] == ["FL", "GA"]

    @pytest.mark.asyncio
    async def test_territory_states_chains_scope_dashboard_requests_recaps_and_photos(self):
        from datetime import datetime, timedelta, timezone as _tz
        from asgiref.sync import sync_to_async
        from events import models as em
        from recaps import models as rm

        today = datetime.now(_tz.utc).date()
        start_s = (today - timedelta(days=7)).isoformat()
        end_s = (today + timedelta(days=1)).isoformat()
        when = datetime(today.year, today.month, today.day, 12, 0, tzinfo=_tz.utc)

        def _seed():
            for idx, (label, ret, st, loc, sold, eng, img) in enumerate(
                [
                    ("WF TX", self.wf, self.tx, self.loc_tx, 12, 40, "recaps/r10-wf.jpg"),
                    ("Sprouts CA", self.sprouts, self.ca, self.loc_ca, 5, 20, "recaps/r10-sprouts.jpg"),
                ],
                start=1,
            ):
                req = self.create_request(
                    name=f"Req {label}",
                    date=when,
                    address=f"{idx} Main St, {st.code}",
                    client=self.client_row,
                    distributor=self.distro,
                    retailer=ret,
                    request_type=self.rt,
                    tenant=self.tenant,
                    status=self.st_done,
                    state=st,
                )
                ev = em.Event.objects.create(
                    name=f"Ev {label}",
                    date=when,
                    tenant=self.tenant,
                    request=req,
                    retailer=ret,
                    state=st,
                    location=loc,
                    created_by=self.sys,
                )
                cr = rm.CustomRecap.objects.create(
                    name=f"CR {label}",
                    event=ev,
                    tenant=self.tenant,
                    custom_recap_template=self.tpl,
                    retailer=ret,
                    state=st,
                    approved=True,
                    submitted_at=when,
                    total_engagements=eng,
                    created_by=self.sys,
                )
                rm.CustomRecapFile.objects.create(
                    name=f"photo-{idx}",
                    url=img,
                    file_type=self.ft,
                    file_recap_category=self.cat_photo,
                    custom_recap=cr,
                    created_by=self.sys,
                )
                rm.Recap.objects.create(
                    name=f"Legacy {label}",
                    event=ev,
                    retailer=ret,
                    state=st,
                    approved=True,
                    submited_at=when,
                    total_engagements=eng,
                    products_sold=sold,
                    created_by=self.sys,
                )

        await sync_to_async(_seed)()

        q = """
        query CrossSurfaceTerritory(
          $tid: ID!
          $startDate: String!
          $endDate: String!
          $dStart: Date!
          $dEnd: Date!
          $states: [String!]
          $chains: [String!]
          $dashFilters: EventDashboardFiltersInput
          $reqFilters: RequestFiltersInput
          $recapFilters: RecapFiltersInput
          $crFilters: CustomRecapFiltersInput
          $photoFilters: PhotoLibraryFilterInput
        ) {
          eventDashboard(filters: $dashFilters) {
            metrics { totalEvents }
          }
          tenantRequestsRollup(tenantId: $tid, startDate: $dStart, endDate: $dEnd, states: $states, chains: $chains) {
            totalCount
          }
          requests(filters: $reqFilters) {
            totalCount
            edges { node { id name } }
          }
          tenantConversionKpis(tenantId: $tid, startDate: $startDate, endDate: $endDate, states: $states, chains: $chains) {
            sold
            engagements
          }
          recaps(filters: $recapFilters) {
            totalCount
            edges { node { uuid name } }
          }
          customRecaps(filters: $crFilters) {
            totalCount
            edges { node { id name } }
          }
          photoLibrary(tenantId: $tid, filters: $photoFilters) {
            total
            inScope
            photos { id }
          }
        }
        """

        def _vars(states=None, chains=None):
            return {
                "tid": str(self.tenant.id),
                "startDate": start_s,
                "endDate": end_s,
                "dStart": start_s,
                "dEnd": end_s,
                "states": states,
                "chains": chains,
                "dashFilters": {"tenantId": str(self.tenant.id), "startDate": start_s, "endDate": end_s, "states": states, "chains": chains},
                "reqFilters": {"tenantId": str(self.tenant.id), "startDate": start_s, "endDate": end_s, "states": states, "chains": chains},
                "recapFilters": {"tenantId": str(self.tenant.id), "startDate": start_s, "endDate": end_s, "states": states, "chains": chains},
                "crFilters": {"tenantId": str(self.tenant.id), "startDate": start_s, "endDate": end_s, "states": states, "chains": chains},
                "photoFilters": {"startDate": start_s, "endDate": end_s, "states": states, "chains": chains},
            }

        all_res = await self._execute_mutation(q, _vars(), user=self.client_user)
        assert all_res.errors is None, all_res.errors
        d_all = all_res.data
        assert d_all["eventDashboard"]["metrics"]["totalEvents"] == 2
        assert d_all["tenantRequestsRollup"]["totalCount"] == 2
        assert d_all["requests"]["totalCount"] == 2
        assert d_all["tenantConversionKpis"]["sold"] == 17
        assert d_all["recaps"]["totalCount"] == 2
        assert d_all["customRecaps"]["totalCount"] == 2
        assert d_all["photoLibrary"]["total"] == 2

        tx_res = await self._execute_mutation(q, _vars(states=["TX"], chains=["Whole Foods"]), user=self.client_user)
        assert tx_res.errors is None, tx_res.errors
        d_tx = tx_res.data
        assert d_tx["eventDashboard"]["metrics"]["totalEvents"] == 1
        assert d_tx["tenantRequestsRollup"]["totalCount"] == 1
        assert d_tx["requests"]["totalCount"] == 1
        assert d_tx["tenantConversionKpis"]["sold"] == 12
        assert d_tx["recaps"]["totalCount"] == 1
        assert d_tx["customRecaps"]["totalCount"] == 1
        assert d_tx["photoLibrary"]["total"] == 1

        # Calling unfiltered again after filtered query confirms independent cache keys
        all_again = await self._execute_mutation(q, _vars(), user=self.client_user)
        assert all_again.data["eventDashboard"]["metrics"]["totalEvents"] == 2


@pytest.mark.django_db(transaction=True)
class TestBrandKitHubE2EDB(AmbassadorsGraphQLTestCase):
    """R11 / F23 (DB): brandKit read, non-overwriting proposeBrandKitUpdate, admin-only approve/decline, email masking."""

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        from decimal import Decimal
        from config.schema_client import schema_clients
        from events import models as em
        from pilot.models import ExecutiveSnapshotConfig

        settings.DEBUG = False
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = GRAPHQL_ENDPOINTS["clients"]
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(
            name="R11 Seltzer",
            ba_product_notes="Initial talking points: 0g sugar.",
            checkin_resources=[
                {"label": "Sell Sheet v1", "kind": "pdf", "url": "https://cdn.example.com/v1.pdf", "note": "v1"}
            ],
            checkin_training_url="https://cdn.example.com/v1.pdf",
        )
        self.other_tenant = self.create_tenant(name="R11 Foreign")
        ExecutiveSnapshotConfig.objects.create(tenant=self.tenant, target_msrp=Decimal("3.49"))
        ptype = em.ProductType.objects.create(name="12oz Can", tenant=self.tenant, created_by=self.sys)
        em.Product.objects.create(
            name="Classic Lime", image="products/lime.png", product_type=ptype, tenant=self.tenant, created_by=self.sys
        )

        self.client_user = self.create_user(
            username="r11_client@brand.test", email="r11_client@brand.test", role=self.roles["client"]
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.other_client = self.create_user(
            username="r11_other@other.test", email="r11_other@other.test", role=self.roles["client"]
        )
        self.create_tenanted_user(self.other_client, self.other_tenant)

        self.ba_user = self.create_user(
            username="r11_ba@example.com", email="r11_ba@example.com", role=self.roles["ambassador"]
        )
        self.create_ambassador(self.ba_user)

        self.admin_user = self.create_user(
            username="r11_admin@igniteproductions.co",
            email="r11_admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )

    @pytest.mark.asyncio
    async def test_brand_kit_propose_non_overwrite_and_admin_only_review(self):
        from decimal import Decimal
        from asgiref.sync import sync_to_async
        from django.utils import timezone
        from pilot.models import ExecutiveSnapshotConfig
        from product_knowledge.models import KnowledgeSource
        from recaps.store_prep_kit import build_store_prep_kit

        brand_kit_q = """
        query BrandKit($tenantId: ID!) {
          brandKit(tenantId: $tenantId) {
            tenantName
            targetMsrp
            talkingPoints
            canReview
            activeSkus { name category }
            prepLinks { label kind url }
            pendingProposals { id status createdByEmail proposedTargetMsrp }
            recentProposals { id status reviewNote }
          }
        }
        """
        propose_m = """
        mutation Propose($input: ProposeBrandKitUpdateInput!) {
          proposeBrandKitUpdate(input: $input) {
            success
            message
            proposal { id status proposedTargetMsrp }
            brandKit { talkingPoints targetMsrp pendingProposals { id status } }
          }
        }
        """
        review_m = """
        mutation Review($input: ReviewBrandKitProposalInput!) {
          reviewBrandKitProposal(input: $input) {
            success
            message
            proposal { id status reviewNote }
            brandKit { talkingPoints targetMsrp trainingUrl prepLinks { label url } pendingProposals { id } }
          }
        }
        """
        store_prep_q = """
        query StorePrep($eventId: ID!) {
          storePrepKit(eventId: $eventId) {
            allowed
            kit { talkingPoints targetMsrp resources { label url } }
          }
        }
        """

        ev = await sync_to_async(self.create_event)(
            name="HEB Demo", tenant=self.tenant, address="100 Congress Ave", date=timezone.now()
        )

        # 1. Client reads brandKit
        read_res = await self._execute_mutation(brand_kit_q, {"tenantId": str(self.tenant.id)}, user=self.client_user)
        assert read_res.errors is None, read_res.errors
        assert read_res.data["brandKit"]["canReview"] is False
        assert read_res.data["brandKit"]["targetMsrp"] == "3.49"

        # 2. Validation rejects javascript:, >500 char URL, and negative MSRP
        for bad_input in (
            {"tenantId": str(self.tenant.id), "proposedPrepLinks": [{"label": "X", "kind": "link", "url": "javascript:alert(1)"}]},
            {"tenantId": str(self.tenant.id), "proposedPrepLinks": [{"label": "X", "kind": "link", "url": "https://cdn.example.com/" + ("a" * 500)}]},
            {"tenantId": str(self.tenant.id), "proposedTargetMsrp": "-1.00"},
        ):
            bad = await self._execute_mutation(propose_m, {"input": bad_input}, user=self.client_user)
            assert bad.data["proposeBrandKitUpdate"]["success"] is False

        # 3. Client proposes update -> non-overwriting queue
        prop_res = await self._execute_mutation(
            propose_m,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTalkingPoints": "Updated Q4 promo talking points",
                    "proposedTargetMsrp": "4.29",
                    "proposedPrepLinks": [
                        {"label": "Q4 Deck", "kind": "pdf", "url": "https://cdn.example.com/q4.pdf", "note": "New"}
                    ],
                }
            },
            user=self.client_user,
        )
        assert prop_res.data["proposeBrandKitUpdate"]["success"] is True
        prop_id = prop_res.data["proposeBrandKitUpdate"]["proposal"]["id"]
        assert prop_res.data["proposeBrandKitUpdate"]["brandKit"]["talkingPoints"] == "Initial talking points: 0g sugar."

        def _check_untouched():
            self.tenant.refresh_from_db()
            assert self.tenant.ba_product_notes == "Initial talking points: 0g sugar."
            assert not KnowledgeSource.objects.filter(tenant=self.tenant, ref="brand_kit:live").exists()
            assert build_store_prep_kit(ev)["talkingPoints"] == "Initial talking points: 0g sugar."

        await sync_to_async(_check_untouched)()

        # 4. Non-admin client & ambassador rejected by IsSparkAdminAccess on reviewBrandKitProposal
        for non_admin in (self.client_user, self.ba_user):
            denied = await self._execute_mutation(
                review_m, {"input": {"proposalId": prop_id, "decision": "APPROVE"}}, user=non_admin
            )
            assert denied.errors and denied.data is None

        # 5. Admin DECLINE leaves live data untouched
        dec = await self._execute_mutation(
            review_m,
            {"input": {"proposalId": prop_id, "decision": "DECLINE", "reviewNote": "Hold for Q4"}},
            user=self.admin_user,
        )
        assert dec.data["reviewBrandKitProposal"]["success"] is True
        assert dec.data["reviewBrandKitProposal"]["proposal"]["status"] == "declined"
        assert dec.data["reviewBrandKitProposal"]["brandKit"]["talkingPoints"] == "Initial talking points: 0g sugar."

        # 6. Admin proposes & client views -> staff email masked to ""
        admin_prop = await self._execute_mutation(
            propose_m,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTalkingPoints": "Live Holiday Talking Points",
                    "proposedTargetMsrp": "4.49",
                    "proposedPrepLinks": [
                        {"label": "Holiday Deck", "kind": "pdf", "url": "https://cdn.example.com/holiday.pdf", "note": "Live"}
                    ],
                }
            },
            user=self.admin_user,
        )
        prop2_id = admin_prop.data["proposeBrandKitUpdate"]["proposal"]["id"]

        client_view = await self._execute_mutation(brand_kit_q, {"tenantId": str(self.tenant.id)}, user=self.client_user)
        assert client_view.data["brandKit"]["pendingProposals"][0]["createdByEmail"] == ""

        # 7. Admin APPROVE atomically publishes to Tenant, ExecutiveSnapshotConfig, KnowledgeSource & storePrepKit
        app = await self._execute_mutation(
            review_m,
            {"input": {"proposalId": prop2_id, "decision": "APPROVE", "reviewNote": "Ship it"}},
            user=self.admin_user,
        )
        assert app.data["reviewBrandKitProposal"]["success"] is True
        assert app.data["reviewBrandKitProposal"]["brandKit"]["talkingPoints"] == "Live Holiday Talking Points"
        assert app.data["reviewBrandKitProposal"]["brandKit"]["targetMsrp"] == "4.49"

        # Double-review returns success=False
        dbl = await self._execute_mutation(
            review_m, {"input": {"proposalId": prop2_id, "decision": "DECLINE"}}, user=self.admin_user
        )
        assert dbl.data["reviewBrandKitProposal"]["success"] is False

        def _check_published():
            self.tenant.refresh_from_db()
            assert self.tenant.ba_product_notes == "Live Holiday Talking Points"
            assert self.tenant.target_msrp == Decimal("4.49")
            assert ExecutiveSnapshotConfig.objects.get(tenant=self.tenant).target_msrp == Decimal("4.49")
            ks = KnowledgeSource.objects.get(tenant=self.tenant, ref="brand_kit:live")
            assert "Live Holiday Talking Points" in ks.text

        await sync_to_async(_check_published)()

        prep = await self._execute_mutation(store_prep_q, {"eventId": str(ev.id)}, user=self.client_user)
        assert prep.data["storePrepKit"]["kit"]["talkingPoints"] == "Live Holiday Talking Points"
        assert prep.data["storePrepKit"]["kit"]["targetMsrp"] == "4.49"

        # Cross-tenant client read/propose denied
        idor_read = await self._execute_mutation(brand_kit_q, {"tenantId": str(self.tenant.id)}, user=self.other_client)
        assert idor_read.errors
        idor_prop = await self._execute_mutation(
            propose_m,
            {"input": {"tenantId": str(self.tenant.id), "proposedTalkingPoints": "Hijack"}},
            user=self.other_client,
        )
        assert idor_prop.data["proposeBrandKitUpdate"]["success"] is False


@pytest.mark.django_db(transaction=True)
class TestTenantSkuScorecardE2EDB(AmbassadorsGraphQLTestCase):
    """R12 / F24 (DB): tenantSkuScorecard approved-only, non-splitting multi-SKU, aliases, territory, AI-off fallback, zero-PII."""

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        from datetime import timedelta
        from django.core.cache import cache
        from django.utils import timezone
        from config.schema_client import schema_clients
        from events import models as em
        from recaps import models as rm

        cache.clear()
        settings.DEBUG = False
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        settings.OPENAI_API_KEY = ""
        self.schema = schema_clients
        self.endpoint_path = GRAPHQL_ENDPOINTS["clients"]
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="R12 Beverage")
        self.other_tenant = self.create_tenant(name="R12 Other")
        self.client_user = self.create_user(
            username="r12_client@brand.test", email="r12_client@brand.test", role=self.roles["client"]
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        self.other_client = self.create_user(
            username="r12_other@other.test", email="r12_other@other.test", role=self.roles["client"]
        )
        self.create_tenanted_user(self.other_client, self.other_tenant)
        self.ba_user = self.create_user(
            username="r12_ba@example.com",
            email="r12_ba@example.com",
            role=self.roles["ambassador"],
            first_name="Jordan",
            last_name="Rivera",
        )
        self.ba = self.create_ambassador(self.ba_user, phone="512-555-0199")

        self.tx, _ = em.State.objects.get_or_create(code="TX", defaults={"name": "Texas", "created_by": self.sys})
        self.fl, _ = em.State.objects.get_or_create(code="FL", defaults={"name": "Florida", "created_by": self.sys})
        self.loc = self.create_location(name="Austin", code="ATX", zip_code="78701", tenant=self.tenant)
        self.client_row = self.create_client(name="R12 Client", email="c@r12.test", tenant=self.tenant)
        self.distro = self.create_distributor(name="R12 Distro", email="d@r12.test", location=self.loc, tenant=self.tenant)
        self.status = self.create_request_status("Scheduled", self.tenant, create_event=True)
        self.rt = self.create_request_type("Retail Sampling", self.tenant)
        self.et = self.create_event_type("Retail Sampling", self.tenant)
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="R12 Template", event_type=self.et, tenant=self.tenant, product_samples=True, created_by=self.sys
        )
        self.sec = rm.RecapSection.objects.create(name="Summary", tenant=self.tenant, created_by=self.sys)
        self.ft_text, _ = rm.CustomRecapFieldType.objects.get_or_create(name="text", defaults={"created_by": self.sys})
        self.ft_num, _ = rm.CustomRecapFieldType.objects.get_or_create(name="number", defaults={"created_by": self.sys})

        self.f_sold_trop = rm.CustomField.objects.create(
            name="Units sold: Tropical Punch", custom_recap_template=self.tpl, custom_field_type=self.ft_num,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_sold_lime = rm.CustomField.objects.create(
            name="Units sold: Classic Lime", custom_recap_template=self.tpl, custom_field_type=self.ft_num,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_sold_total = rm.CustomField.objects.create(
            name="Total cans sold", custom_recap_template=self.tpl, custom_field_type=self.ft_num,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_sampled = rm.CustomField.objects.create(
            name="Consumers sampled", custom_recap_template=self.tpl, custom_field_type=self.ft_num,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_first_time = rm.CustomField.objects.create(
            name="First time consumers", custom_recap_template=self.tpl, custom_field_type=self.ft_num,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_feedback = rm.CustomField.objects.create(
            name="Consumer feedback & quotes", custom_recap_template=self.tpl, custom_field_type=self.ft_text,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_plain_notes = rm.CustomField.objects.create(
            name="Notes", custom_recap_template=self.tpl, custom_field_type=self.ft_text,
            recap_section=self.sec, created_by=self.sys,
        )
        self.f_ba_name = rm.CustomField.objects.create(
            name="BA Name", custom_recap_template=self.tpl, custom_field_type=self.ft_text,
            recap_section=self.sec, created_by=self.sys,
        )

        ptype = em.ProductType.objects.create(name="12oz Can", tenant=self.tenant, created_by=self.sys)
        self.tropical = em.Product.objects.create(
            name="Tropical Punch", image="products/trop.png", product_type=ptype, tenant=self.tenant, created_by=self.sys
        )
        self.lime = em.Product.objects.create(
            name="Classic Lime", image="products/lime.png", product_type=ptype, tenant=self.tenant, created_by=self.sys
        )
        self.today = timezone.localdate()
        self.start = (self.today - timedelta(days=29)).isoformat()
        self.end = self.today.isoformat()
        yield
        cache.clear()

    @pytest.mark.asyncio
    async def test_sku_scorecard_approved_scoping_territory_ai_off_fallback_and_zero_pii(self):
        from datetime import datetime, timedelta
        from asgiref.sync import sync_to_async
        from django.utils import timezone
        from events import models as em
        from events.retailer_aliases import alias_key
        from recaps import models as rm

        def _seed():
            wf = self.create_retailer("Whole Foods", "525 N Lamar", "mgr", self.loc, self.tenant)
            heb_101 = self.create_retailer("HEB #101", "100 Congress", "mgr", self.loc, self.tenant)
            h_e_b_202 = self.create_retailer("H-E-B #202", "200 Congress", "mgr", self.loc, self.tenant)
            sprouts = self.create_retailer("Sprouts", "300 Ocean", "mgr", self.loc, self.tenant)

            em.RetailerAlias.objects.create(
                tenant=self.tenant,
                alias_key=alias_key("H-E-B"),
                alias_name="H-E-B",
                canonical_name="HEB",
                status=em.RetailerAlias.STATUS_ACCEPTED,
            )

            def _make_cr(ret, st, day_off=1, *, approved=True, archived=False, ex_agg=False, ex_dash=False, del_req=False):
                d = self.today - timedelta(days=day_off)
                when = timezone.make_aware(datetime(d.year, d.month, d.day, 12, 0))
                req = self.create_request(
                    name=f"r-{ret.name}-{day_off}", date=when, address=f"100 Main, {st.code}",
                    client=self.client_row, distributor=self.distro, retailer=ret,
                    request_type=self.rt, tenant=self.tenant, status=self.status, state=st,
                )
                ev = req.event_set.first() or self.create_event(name=f"ev-{ret.name}", tenant=self.tenant)
                em.Event.objects.filter(id=ev.id).update(
                    date=when, state=st, retailer=ret, request=req, exclude_from_dashboard=ex_dash
                )
                if del_req:
                    em.Request.objects.filter(id=req.id).update(deleted_at=timezone.now())
                return rm.CustomRecap.objects.create(
                    name=f"cr-{ret.name}-{day_off}", approved=approved,
                    archived_at=timezone.now() if archived else None, exclude_from_aggregates=ex_agg,
                    event=ev, tenant=self.tenant, custom_recap_template=self.tpl,
                    retailer=ret, state=st, ambassador=self.ba, total_engagements=0, created_by=self.sys,
                )

            # 1) Approved multi-SKU with explicit per-SKU sold lines at HEB #101 (TX)
            r1 = _make_cr(heb_101, self.tx, day_off=1)
            rm.CustomRecapProductSample.objects.create(custom_recap=r1, product=self.tropical, quantity=50, created_by=self.sys)
            rm.CustomRecapProductSample.objects.create(custom_recap=r1, product=self.lime, quantity=30, created_by=self.sys)
            rm.CustomFieldValue.objects.create(custom_recap=r1, custom_field=self.f_sold_trop, value="20", created_by=self.sys)
            rm.CustomFieldValue.objects.create(custom_recap=r1, custom_field=self.f_sold_lime, value="6", created_by=self.sys)
            rm.CustomFieldValue.objects.create(custom_recap=r1, custom_field=self.f_sampled, value="80", created_by=self.sys)
            rm.CustomFieldValue.objects.create(custom_recap=r1, custom_field=self.f_first_time, value="40", created_by=self.sys)
            rm.CustomFieldValue.objects.create(
                custom_recap=r1, custom_field=self.f_feedback,
                value="Tropical Punch tastes super crisp and refreshing at $3.49! - Jordan", created_by=self.sys,
            )
            rm.CustomFieldValue.objects.create(
                custom_recap=r1, custom_field=self.f_feedback,
                value="Classic Lime can packaging looks cool and I will buy it again.", created_by=self.sys,
            )
            rm.CustomFieldValue.objects.create(
                custom_recap=r1, custom_field=self.f_feedback,
                value="Jordan Rivera said email me at ba@example.com or 512-555-0199.", created_by=self.sys,
            )
            rm.CustomFieldValue.objects.create(
                custom_recap=r1, custom_field=self.f_feedback,
                value="Drop off at 450 Oak Avenue, pay via Venmo $25/hr.", created_by=self.sys,
            )
            rm.CustomFieldValue.objects.create(
                custom_recap=r1, custom_field=self.f_plain_notes, value="SECRET-PLAIN-NOTES-DO-NOT-SHOW", created_by=self.sys
            )
            rm.CustomFieldValue.objects.create(
                custom_recap=r1, custom_field=self.f_ba_name, value="Jordan Rivera", created_by=self.sys
            )

            # 2) Approved multi-SKU with ONLY aggregate total -> must NOT split across SKUs
            r2 = _make_cr(h_e_b_202, self.tx, day_off=2)
            rm.CustomRecapProductSample.objects.create(custom_recap=r2, product=self.tropical, quantity=20, created_by=self.sys)
            rm.CustomRecapProductSample.objects.create(custom_recap=r2, product=self.lime, quantity=20, created_by=self.sys)
            rm.CustomFieldValue.objects.create(custom_recap=r2, custom_field=self.f_sold_total, value="10", created_by=self.sys)

            # 3) Approved FL / Sprouts recap
            r3 = _make_cr(sprouts, self.fl, day_off=3)
            rm.CustomRecapProductSample.objects.create(custom_recap=r3, product=self.tropical, quantity=10, created_by=self.sys)
            rm.CustomFieldValue.objects.create(custom_recap=r3, custom_field=self.f_sold_trop, value="4", created_by=self.sys)

            # 4) Excluded recaps (unapproved, archived, exclude_from_aggregates, exclude_from_dashboard, deleted request)
            for bad in (
                {"approved": False},
                {"archived": True},
                {"ex_agg": True},
                {"ex_dash": True},
                {"del_req": True},
            ):
                rb = _make_cr(wf, self.tx, day_off=4, **bad)
                rm.CustomRecapProductSample.objects.create(custom_recap=rb, product=self.tropical, quantity=999, created_by=self.sys)
                rm.CustomFieldValue.objects.create(custom_recap=rb, custom_field=self.f_sold_trop, value="999", created_by=self.sys)

        await sync_to_async(_seed)()

        q = """
        query SkuScorecard($tenantId: ID!, $startDate: String, $endDate: String, $states: [String!], $chains: [String!]) {
          tenantSkuScorecard(tenantId: $tenantId, startDate: $startDate, endDate: $endDate, states: $states, chains: $chains) {
            totalSkus
            totalDemos
            totalSamples
            totalUnitsSold
            items {
              productName
              demosCount
              samplesCount
              unitsSold
              unitsPerDemo
              conversionPct
              firstTimePct
              themesSource
              topRetailers { retailerName demosCount samplesCount unitsSold unitsPerDemo }
              feedbackThemes { category label sentiment mentionCount quote }
              sampleQuotes { text retailerName state eventDate }
            }
          }
        }
        """

        res = await self._execute_mutation(
            q, {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end}, user=self.client_user
        )
        assert res.errors is None, res.errors
        sc = res.data["tenantSkuScorecard"]
        assert sc["totalSkus"] == 2
        assert sc["totalSamples"] == 130  # Tropical 50+20+10=80, Lime 30+20=50
        assert sc["totalUnitsSold"] == 30  # Tropical 20+0+4=24, Lime 6+0=6 (multi-SKU aggregate NOT split)

        trop = sc["items"][0]
        assert trop["productName"] == "Tropical Punch"
        assert trop["demosCount"] == 3
        assert trop["samplesCount"] == 80
        assert trop["unitsSold"] == 24
        assert trop["unitsPerDemo"] == 8.0
        assert trop["conversionPct"] == 36.2
        assert trop["firstTimePct"] == 50.0
        assert trop["themesSource"] == "deterministic"
        assert trop["topRetailers"][0]["retailerName"] == "HEB"
        assert trop["topRetailers"][0]["demosCount"] == 2

        quotes_blob = json.dumps(trop["sampleQuotes"]) + json.dumps(trop["feedbackThemes"])
        assert "Tropical Punch tastes super crisp and refreshing at $3.49!" in quotes_blob
        for pii in ("Jordan", "ba@example.com", "512-555-0199", "450 Oak Avenue", "Venmo", "SECRET-PLAIN-NOTES"):
            assert pii not in quotes_blob

        # Territory filter: states=["FL"], chains=["Sprouts"]
        fl_res = await self._execute_mutation(
            q,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end, "states": ["FL"], "chains": ["Sprouts"]},
            user=self.client_user,
        )
        assert fl_res.errors is None
        assert fl_res.data["tenantSkuScorecard"]["totalSkus"] == 1
        assert fl_res.data["tenantSkuScorecard"]["totalSamples"] == 10
        assert fl_res.data["tenantSkuScorecard"]["totalUnitsSold"] == 4

        # Foreign tenant / ambassador / anonymous denied
        for actor in (self.other_client, self.ba_user, AnonymousUser()):
            denied = await self._execute_mutation(
                q, {"tenantId": str(self.tenant.id)}, user=actor
            )
            assert denied.errors


@pytest.mark.django_db(transaction=True)
class TestRecapAccountStoresE2EDB(AmbassadorsGraphQLTestCase):
    """R16 / F29 (DB): Flagship OpenAI + Places ToS flow, state guardrail, e<pk>+s<pk> pins/profiles/signals, repair & task."""

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        from django.core.cache import cache
        from config.schema_client import schema_clients
        from events import models as em
        from recaps import models as rm

        cache.clear()
        settings.DEBUG = False
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint_path = GRAPHQL_ENDPOINTS["clients"]
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="R16 Brew Brand")
        self.other_tenant = self.create_tenant(name="R16 Foreign Brand")
        self.admin = self.create_user(
            username="r16_admin@igniteproductions.co",
            email="r16_admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="r16_client@brand.test",
            email="r16_client@brand.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        self.other_client = self.create_user(
            username="r16_other@other.test",
            email="r16_other@other.test",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.other_client, self.other_tenant)

        self.state_or, _ = em.State.objects.get_or_create(
            code="OR", defaults={"name": "Oregon", "created_by": self.sys}
        )
        self.state_wa, _ = em.State.objects.get_or_create(
            code="WA", defaults={"name": "Washington", "created_by": self.sys}
        )
        self.state_ca, _ = em.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": self.sys}
        )
        self.loc_pdx = self.create_location(
            name="Portland", code="PDX", zip_code="97214", state=self.state_or, tenant=self.tenant
        )
        self.loc_eug = self.create_location(
            name="Eugene", code="EUG", zip_code="97403", state=self.state_or, tenant=self.tenant
        )
        self.tz_pdt, _ = em.TimeZone.objects.get_or_create(
            code="PDT", defaults={"name": "Pacific Daylight Time", "offset": -7}
        )
        self.client_row = self.create_client(
            name="R16 Client", email="c@r16.test", tenant=self.tenant
        )
        self.distro = self.create_distributor(
            name="R16 Distro", email="d@r16.test", location=self.loc_pdx, tenant=self.tenant
        )
        self.rt = self.create_request_type("Retail Sampling", self.tenant)
        self.st_done = self.create_request_status("Done", self.tenant)
        self.et = self.create_event_type("Retail Sampling", self.tenant)
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="R16 Template", event_type=self.et, tenant=self.tenant, created_by=self.sys
        )
        self.sec = rm.RecapSection.objects.create(
            name="Store Details", tenant=self.tenant, created_by=self.sys
        )
        self.ft_text, _ = rm.CustomRecapFieldType.objects.get_or_create(
            name="text", defaults={"created_by": self.sys}
        )
        self.cf_store = rm.CustomField.objects.create(
            name="Store Name",
            custom_recap_template=self.tpl,
            custom_field_type=self.ft_text,
            recap_section=self.sec,
            created_by=self.sys,
        )
        self.cf_city = rm.CustomField.objects.create(
            name="City",
            custom_recap_template=self.tpl,
            custom_field_type=self.ft_text,
            recap_section=self.sec,
            created_by=self.sys,
        )
        self.cf_mgr = rm.CustomField.objects.create(
            name="Manager Email",
            custom_recap_template=self.tpl,
            custom_field_type=self.ft_text,
            recap_section=self.sec,
            created_by=self.sys,
        )
        yield
        cache.clear()

    def _seed_walkup_recap(
        self,
        *,
        name: str,
        address: str = "",
        coordinates=None,
        state=None,
        location=None,
        retailer=None,
        store_field: str = "",
        city_field: str = "",
        mgr_email: str = "",
        when=None,
        approved: bool = True,
        legacy: bool = False,
        store_signals=None,
        products_sold: int = 8,
        total_engagements: int = 30,
    ):
        from datetime import timedelta
        from django.utils import timezone
        from recaps import models as rm

        when = when or (timezone.now() - timedelta(days=2))
        ev = self.create_event(
            name=name,
            tenant=self.tenant,
            request=None,
            date=when,
            address=address,
            coordinates=coordinates,
            state=state,
            location=location,
            retailer=retailer,
            timezone=self.tz_pdt,
        )
        if legacy:
            recap = rm.Recap.objects.create(
                name=name,
                submited_at=when,
                event=ev,
                retailer=retailer,
                state=state,
                location=location,
                approved=approved,
                external_ba_name="Jordan Alvarez",
                total_engagements=total_engagements,
                products_sold=products_sold,
                created_by=self.sys,
            )
            return ev, recap

        recap = rm.CustomRecap.objects.create(
            name=name,
            submitted_at=when,
            total_engagements=total_engagements,
            event=ev,
            tenant=self.tenant,
            custom_recap_template=self.tpl,
            retailer=retailer,
            state=state,
            location=location,
            approved=approved,
            external_ba_name="Jordan Alvarez",
            store_signals=store_signals,
            created_by=self.sys,
        )
        if store_signals:
            add_signal_answer(recap)
        if store_field:
            rm.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=self.cf_store, value=store_field, created_by=self.sys
            )
        if city_field:
            rm.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=self.cf_city, value=city_field, created_by=self.sys
            )
        if mgr_email:
            rm.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=self.cf_mgr, value=mgr_email, created_by=self.sys
            )
        return ev, recap

    @staticmethod
    def _places_reply(places: list[dict], status_code: int = 200):
        resp = mock.MagicMock(status_code=status_code)
        resp.json.return_value = {"places": places}
        return resp

    def test_flagship_geocoder_tos_one_way_guardrail_not_found_cache_and_geofence_immutability(self):
        from events import geocoding
        from events import models as em
        from events.recap_store_geocoder import (
            PLACES_TEXT_URL,
            resolve_event_store_location,
            resolve_request_store_location,
        )
        from utils import ai_text

        ev, _ = self._seed_walkup_recap(
            name="Walk-up WA Demo (503-555-0144)",
            address="",
            coordinates=None,
            state=self.state_wa,
            store_field="Chuck's Produce Salmon Creek",
            city_field="Vancouver",
            mgr_email="manager@chucks.test",
        )
        poisoned_ev, _ = self._seed_walkup_recap(
            name="New Seasons Market Division",
            address="",
            coordinates=[37.7749, -122.4194],  # Poisoned CA geofence on an OR event!
            state=self.state_or,
            location=self.loc_pdx,
            store_field="New Seasons Market Division",
            city_field="Portland",
        )
        req_with_geofence = self.create_request(
            name="Scheduled Geofenced Store",
            date=self.loc_pdx.created_at,
            address="Market of Choice Eugene OR",
            client=self.client_row,
            distributor=self.distro,
            retailer=self.create_retailer(
                "Market of Choice", "1960 Franklin Blvd", "mgr", self.loc_eug, self.tenant
            ),
            request_type=self.rt,
            tenant=self.tenant,
            status=self.st_done,
            state=self.state_or,
            coordinates=[45.5048, -122.6456],
        )

        # 1. NO_KEY and transient HTTP 503 NEVER persist not_found
        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value=""),
        ):
            r_nokey = resolve_event_store_location(ev.pk)
        assert r_nokey.outcome == geocoding.NO_KEY
        assert not em.EventMapPoint.objects.filter(event=ev).exists()

        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch(
                "events.recap_store_geocoder.requests.post",
                return_value=self._places_reply([], status_code=503),
            ),
        ):
            r_err = resolve_event_store_location(ev.pk)
        assert r_err.outcome == geocoding.ERROR
        assert not em.EventMapPoint.objects.filter(event=ev).exists()

        # 2. Flagship OpenAI -> Places 1-way flow + state & border-country guardrail
        ai_calls: list[dict] = []

        def fake_ai_post(url, payload, headers, timeout=30.0):
            ai_calls.append({"url": url, "payload": payload, "timeout": timeout})
            if payload["model"] in ("gpt-5.4-flagship", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-5.4"):
                raise ai_text.AiUnavailable("fallback probe")
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "is_physical_store": True,
                                    "store_name": "Chuck's Produce",
                                    "city": "Vancouver",
                                    "state": "WA",
                                    "places_query": "Chuck's Produce Salmon Creek Vancouver WA",
                                }
                            )
                        }
                    }
                ]
            }

        # Places returns: (0) Vancouver, BC Canada inside WA border pad -> REJECT;
        # (1) Wrong state OR -> REJECT; (2) Valid Vancouver, WA -> ACCEPT!
        places_reply = self._places_reply(
            [
                {
                    "displayName": {"text": "Canadian Produce Market"},
                    "formattedAddress": "100 Granville St, Vancouver, BC V6B 1A1, Canada",
                    "location": {"latitude": 49.2827, "longitude": -123.1207},
                },
                {
                    "displayName": {"text": "Chuck's Wrong OR"},
                    "formattedAddress": "100 Fake Ave, Portland, OR 97214, USA",
                    "location": {"latitude": 45.5152, "longitude": -122.6784},
                },
                {
                    "displayName": {"text": "Chuck's Produce & Street Market"},
                    "formattedAddress": "2302 NE 117th St, Vancouver, WA 98686, USA",
                    "location": {"latitude": 45.7069, "longitude": -122.6464},
                },
            ]
        )

        with (
            override_settings(
                OPENAI_API_KEY="sk-r16-test",
                OPENAI_STORE_GEOCODE_MODEL="gpt-5.4-flagship",
                OPENAI_MODEL="gpt-6.1-terra",
                OPENAI_MODEL_SMALL="gpt-5-mini",
            ),
            mock.patch("utils.ai_text._post_json", side_effect=fake_ai_post),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=places_reply) as post_mock,
        ):
            r_ok = resolve_event_store_location(ev.pk)

        assert r_ok.outcome == geocoding.OK
        assert r_ok.point == (45.7069, -122.6464)
        assert r_ok.resolved_name == "Chuck's Produce & Street Market"
        assert r_ok.resolved_address == "2302 NE 117th St, Vancouver, WA 98686, USA"

        tried_models = [c["payload"]["model"] for c in ai_calls]
        assert tried_models == ["gpt-5.4-flagship", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-5.4", "gpt-4.1"]
        assert "gpt-5-mini" not in tried_models
        assert "gpt-4o-mini" not in tried_models
        assert "gpt-4o" not in tried_models
        for call in ai_calls:
            assert "temperature" not in call["payload"]
            assert call["payload"]["max_completion_tokens"] >= 4000
            assert call["timeout"] == 20.0
            prompt_blob = json.dumps(call["payload"]["messages"])
            assert "manager@chucks.test" not in prompt_blob
            assert "503-555-0144" not in prompt_blob
            assert "Jordan" not in prompt_blob
            # Google Places output NEVER passed into OpenAI
            assert "2302 NE 117th St" not in prompt_blob
            assert "Granville" not in prompt_blob

        assert post_mock.call_count == 1
        assert post_mock.call_args.args[0] == PLACES_TEXT_URL
        assert (
            post_mock.call_args.kwargs["headers"]["X-Goog-FieldMask"]
            == "places.displayName,places.formattedAddress,places.location"
        )
        assert post_mock.call_args.kwargs["json"]["regionCode"] == "US"

        # 3. Genuine miss (border/empty only) caches not_found and reuses on second call
        ev_miss, _ = self._seed_walkup_recap(
            name="Unknown Border Venue",
            address="",
            state=self.state_ca,
            store_field="Tijuana Duty Free",
            city_field="San Ysidro",
        )
        tijuana_only = self._places_reply(
            [
                {
                    "displayName": {"text": "Tijuana Store"},
                    "formattedAddress": "Av. Revolucion 10, Tijuana, B.C., Mexico",
                    "location": {"latitude": 32.5149, "longitude": -117.0382},
                }
            ]
        )
        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=tijuana_only),
        ):
            r_miss = resolve_event_store_location(ev_miss.pk)
        assert r_miss.outcome == geocoding.NOT_FOUND
        assert em.EventMapPoint.objects.get(event=ev_miss).status == "not_found"

        with (
            mock.patch("utils.ai_text._post_json") as ai2,
            mock.patch("events.recap_store_geocoder.requests.post") as post2,
        ):
            r_miss_cached = resolve_event_store_location(ev_miss.pk)
        assert r_miss_cached.outcome == geocoding.NOT_FOUND
        assert r_miss_cached.used_cache is True
        ai2.assert_not_called()
        post2.assert_not_called()

        # 4. Poisoned Event.coordinates does NOT block resolution and NEVER gets overwritten;
        #    valid Request.coordinates geofence is also strictly untouched.
        or_places = self._places_reply(
            [
                {
                    "displayName": {"text": "New Seasons Market - Seven Corners"},
                    "formattedAddress": "1954 SE Division St, Portland, OR 97214, USA",
                    "location": {"latitude": 45.5048, "longitude": -122.6456},
                }
            ]
        )
        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=or_places),
        ):
            resolve_event_store_location(poisoned_ev.pk)
            resolve_request_store_location(req_with_geofence.pk)

        ev.refresh_from_db()
        poisoned_ev.refresh_from_db()
        req_with_geofence.refresh_from_db()
        assert ev.coordinates is None
        assert poisoned_ev.coordinates == [37.7749, -122.4194]
        assert req_with_geofence.coordinates == [45.5048, -122.6456]

    @pytest.mark.asyncio
    async def test_unified_store_grouping_pin_parity_store_places_profile_signals_and_vague_exclusion(self):
        from datetime import timedelta
        from asgiref.sync import sync_to_async
        from django.utils import timezone
        from events import models as em
        from events.account_stores import build_store_index
        from events.admin_payloads import count_account_map_pins, list_account_map_pins, scoped_requests
        from events.recap_store_geocoder import gather_event_store_context, gather_request_store_context
        from recaps.store_places import _KEY_RE, named_store_links, store_header, tenant_places
        from recaps.store_signals import list_account_map_store_signals

        now = timezone.now()

        def _seed():
            ret_moc = self.create_retailer(
                "Market of Choice", "1960 Franklin Blvd", "mgr", self.loc_eug, self.tenant
            )
            req = self.create_request(
                name="visit",
                date=now - timedelta(days=1),
                address="Market of Choice",
                client=self.client_row,
                distributor=self.distro,
                retailer=ret_moc,
                request_type=self.rt,
                tenant=self.tenant,
                status=self.st_done,
                state=self.state_or,
                location=self.loc_eug,
                coordinates=[],
            )
            em.RequestMapPoint.objects.create(
                request=req,
                lat=44.0454,
                lng=-123.0631,
                address_hash=gather_request_store_context(req).digest,
                status="ok",
                resolved_name="Market of Choice - Eugene",
                resolved_address="1960 Franklin Blvd, Eugene, OR 97403, USA",
            )
            # Request-less filed recap at the exact same address merges into s<req.pk>
            ev_merge, _ = self._seed_walkup_recap(
                name="Walk-up MOC Eugene",
                address="1960 Franklin Blvd, Eugene, OR 97403, USA",
                state=self.state_or,
                location=self.loc_eug,
                when=now - timedelta(days=5),
                approved=True,
            )

            # Two request-less filed recaps (1 CustomRecap + 1 legacy Recap) at same physical store -> e<lowest_ev.pk>
            ev1, recap1 = self._seed_walkup_recap(
                name="Walk-up Seven Corners 1",
                address="",
                state=self.state_or,
                location=self.loc_pdx,
                store_field="New Seasons Market Division",
                city_field="Portland",
                when=now - timedelta(days=10),
                approved=True,
                store_signals={
                    "has_signal": True,
                    "stockout_risk": {"flagged": True, "detail": "Shelf down to 3 bottles"},
                    "reorder_opportunity": {"flagged": True, "detail": "Buyer wants 4 cases"},
                    "manager_contact": {"flagged": False, "contact": "", "detail": ""},
                    "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
                },
            )
            em.EventMapPoint.objects.create(
                event=ev1,
                lat=45.5048,
                lng=-122.6456,
                address_hash=gather_event_store_context(ev1).digest,
                status="ok",
                resolved_name="New Seasons Market - Seven Corners",
                resolved_address="1954 SE Division St, Portland, OR 97214, USA",
            )

            ev2, recap2 = self._seed_walkup_recap(
                name="New Seasons Market - Seven Corners",
                address="1954 SE Division St, Portland, OR 97214, USA",
                state=self.state_or,
                location=self.loc_pdx,
                when=now - timedelta(days=3),
                approved=True,
                legacy=True,
            )
            em.EventMapPoint.objects.create(
                event=ev2,
                lat=45.5048,
                lng=-122.6456,
                address_hash=gather_event_store_context(ev2).digest,
                status="ok",
                resolved_name="New Seasons Market - Seven Corners",
                resolved_address="1954 SE Division St, Portland, OR 97214, USA",
            )

            # Unplaceable vague recap ("Product Seeding" / bare state "Oregon") must be excluded everywhere
            vague_ev, vague_recap = self._seed_walkup_recap(
                name="Product Seeding",
                address="Oregon",
                state=self.state_or,
                store_field="",
                city_field="",
                when=now - timedelta(days=4),
                approved=True,
            )
            return req, ev_merge, ev1, recap1, ev2, recap2, vague_ev, vague_recap

        req, ev_merge, ev1, recap1, ev2, recap2, vague_ev, vague_recap = await sync_to_async(_seed)()
        e_key = f"e{min(ev1.pk, ev2.pk)}"
        s_key = f"s{req.pk}"

        map_q = """
        query AccountMapPins($tenantId: ID, $first: Int, $offset: Int) {
          accountMapPinTotal(tenantId: $tenantId)
          accountMapPins(tenantId: $tenantId, first: $first, offset: $offset) {
            id
            name
            address
            lat
            lng
            statusSlug
            locationName
            stateCode
            coverageClass
            visitCount
            planned
            storeKey
            locationSource
            lastVisitDate
          }
        }
        """
        res_all = await self._execute_mutation(
            map_q, {"tenantId": str(self.tenant.id), "first": 100, "offset": 0}, user=self.client_user
        )
        assert res_all.errors is None, res_all.errors
        assert res_all.data["accountMapPinTotal"] == 2
        pins = res_all.data["accountMapPins"]
        assert len(pins) == 2
        by_key = {p["storeKey"]: p for p in pins}
        assert set(by_key) == {e_key, s_key}
        assert by_key[e_key]["visitCount"] == 2
        assert by_key[e_key]["coverageClass"] == "repeat"
        assert by_key[e_key]["lastVisitDate"] is not None
        assert by_key[e_key]["name"] == "New Seasons Market - Seven Corners"
        assert by_key[s_key]["visitCount"] == 1
        assert by_key[s_key]["coverageClass"] == "sampled"

        # Exact pagination parity across GraphQL & admin_payloads
        paged_keys = []
        for off in range(2):
            pg = await self._execute_mutation(
                map_q, {"tenantId": str(self.tenant.id), "first": 1, "offset": off}, user=self.client_user
            )
            assert pg.errors is None
            assert pg.data["accountMapPinTotal"] == 2
            assert len(pg.data["accountMapPins"]) == 1
            paged_keys.append(pg.data["accountMapPins"][0]["storeKey"])
        assert set(paged_keys) == {e_key, s_key}

        empty_pg = await self._execute_mutation(
            map_q, {"tenantId": str(self.tenant.id), "first": 1, "offset": 2}, user=self.client_user
        )
        assert empty_pg.data["accountMapPins"] == []

        # GraphQL storeProfile, recapStoreKey, tenantStoreLinks for e<pk> + vague exclusion + cross-tenant isolation
        profile_q = """
        query StoreProfileE2E($tenantId: ID!, $storeKey: String!, $recapId: ID!, $vagueId: ID!) {
          storeProfile(tenantId: $tenantId, storeKey: $storeKey) {
            storeKey
            name
            address
            city
            state
            totals { visits approvedRecaps consumers unitsSold }
            visits { eventId status title date recapUuid }
            staff { inReview }
          }
          recapStoreKey(tenantId: $tenantId, recapId: $recapId)
          vagueKey: recapStoreKey(tenantId: $tenantId, recapId: $vagueId)
          tenantStoreLinks(tenantId: $tenantId) { name storeKey }
        }
        """
        prof_res = await self._execute_mutation(
            profile_q,
            {
                "tenantId": str(self.tenant.id),
                "storeKey": e_key,
                "recapId": str(recap1.uuid),
                "vagueId": str(vague_recap.uuid),
            },
            user=self.client_user,
        )
        assert prof_res.errors is None, prof_res.errors
        sp = prof_res.data["storeProfile"]
        assert sp is not None
        assert sp["storeKey"] == e_key
        assert sp["name"] == "New Seasons Market - Seven Corners"
        assert sp["city"] == "Portland"
        assert sp["state"] == "OR"
        assert sp["totals"]["visits"] == 2
        assert sp["totals"]["approvedRecaps"] == 2
        assert sp["staff"] is None
        assert prof_res.data["recapStoreKey"] == e_key
        assert prof_res.data["vagueKey"] is None
        assert any(lnk["storeKey"] == e_key for lnk in prof_res.data["tenantStoreLinks"])

        # Foreign tenant user cannot read this storeProfile
        foreign_prof = await self._execute_mutation(
            "query($t: ID!, $k: String!) { storeProfile(tenantId: $t, storeKey: $k) { storeKey } }",
            {"t": str(self.tenant.id), "k": e_key},
            user=self.other_client,
        )
        assert foreign_prof.data["storeProfile"] is None

        def _check_python_consumers():
            qs = scoped_requests(self.tenant.id)
            assert count_account_map_pins(qs, tenant_id=self.tenant.id) == 2
            assert len(list_account_map_pins(qs, tenant_id=self.tenant.id)) == 2

            idx = build_store_index(self.tenant.id)
            assert idx.by_event[ev_merge.pk] == s_key
            assert idx.by_event[ev1.pk] == e_key
            assert idx.by_event[ev2.pk] == e_key
            assert vague_ev.pk not in idx.by_event

            assert _KEY_RE.match(e_key)
            places = tenant_places(self.tenant.id)
            assert e_key in places.keys()
            assert sorted(places.events_of(e_key)) == sorted([ev1.pk, ev2.pk])
            mapped = places.for_events(em.Event.objects.filter(tenant_id=self.tenant.id))
            assert mapped.get(ev1.pk) == e_key
            assert mapped.get(ev2.pk) == e_key
            assert vague_ev.pk not in mapped

            hdr = store_header(self.tenant.id, places, e_key)
            assert hdr["name"] == "New Seasons Market - Seven Corners"
            assert hdr["state"] == "OR"
            assert any(link["store_key"] == e_key for link in named_store_links(self.tenant.id))

            sigs = list_account_map_store_signals(self.tenant.id)
            assert any(
                s["store_key"] == e_key and "3 bottles" in s["stockout_risk"] for s in sigs
            )

        await sync_to_async(_check_python_consumers)()

    def test_repair_command_and_task_endpoint_e2e(self):
        from io import StringIO
        from asgiref.sync import async_to_sync
        from django.core.management import call_command
        from django.utils import timezone
        from events import account_map_intel as intel
        from events import models as em

        now = timezone.now()
        ret_zupans = self.create_retailer(
            "Zupan's Market", "2340 W Burnside St", "mgr", self.loc_pdx, self.tenant
        )
        req_unplaced = self.create_request(
            name="Zupan's Burnside Req",
            date=now,
            address="Zupan's Market Burnside",
            client=self.client_row,
            distributor=self.distro,
            retailer=ret_zupans,
            request_type=self.rt,
            tenant=self.tenant,
            status=self.st_done,
            state=self.state_or,
            location=self.loc_pdx,
            coordinates=[],
        )
        ev_unplaced, _ = self._seed_walkup_recap(
            name="Market of Choice Walk-up",
            address="",
            coordinates=None,
            state=self.state_or,
            location=self.loc_eug,
            store_field="Market of Choice",
            city_field="Eugene",
            when=now,
        )

        # 1. geocode_account_map --dry-run (default): 0 API calls, mentions requests + events, no addresses leaked
        dry_out = StringIO()
        with (
            mock.patch(
                "events.management.commands.geocode_account_map.geocoding.geocoding_status",
                return_value="Google geocoding: working.",
            ),
            mock.patch("events.recap_store_geocoder.generate_json") as gen_dry,
            mock.patch("events.recap_store_geocoder.requests.post") as post_dry,
        ):
            call_command("geocode_account_map", tenant=self.tenant.id, stdout=dry_out)
        gen_dry.assert_not_called()
        post_dry.assert_not_called()
        dry_txt = dry_out.getvalue()
        assert "DRY RUN" in dry_txt
        assert "1 request(s)" in dry_txt
        assert "1 event(s)" in dry_txt
        assert "Burnside" not in dry_txt
        assert not em.RequestMapPoint.objects.filter(request=req_unplaced).exists()
        assert not em.EventMapPoint.objects.filter(event=ev_unplaced).exists()

        # 2. geocode_account_map --apply resolves BOTH Request and Event, preserves coordinates
        def fake_places(url, json=None, headers=None, timeout=6.0):
            q = (json or {}).get("textQuery", "")
            if "Zupan" in q:
                return self._places_reply(
                    [
                        {
                            "displayName": {"text": "Zupan's Markets Burnside"},
                            "formattedAddress": "2340 W Burnside St, Portland, OR 97210, USA",
                            "location": {"latitude": 45.5231, "longitude": -122.6990},
                        }
                    ]
                )
            return self._places_reply(
                [
                    {
                        "displayName": {"text": "Market of Choice Eugene"},
                        "formattedAddress": "1960 Franklin Blvd, Eugene, OR 97403, USA",
                        "location": {"latitude": 44.0454, "longitude": -123.0631},
                    }
                ]
            )

        apply_out = StringIO()
        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch(
                "events.management.commands.geocode_account_map.geocoding.geocoding_status",
                return_value="Google geocoding: working.",
            ),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", side_effect=fake_places),
        ):
            call_command(
                "geocode_account_map", tenant=self.tenant.id, apply=True, sleep=0, stdout=apply_out
            )
        assert "2 found" in apply_out.getvalue()
        assert em.RequestMapPoint.objects.get(request=req_unplaced).status == "ok"
        assert em.EventMapPoint.objects.get(event=ev_unplaced).status == "ok"
        req_unplaced.refresh_from_db()
        ev_unplaced.refresh_from_db()
        assert req_unplaced.coordinates == []
        assert ev_unplaced.coordinates is None

        # 3. repair_account_map_pins_sync + GraphQL repairAccountMapPins across Request & Event
        req2 = self.create_request(
            name="Chuck's Req",
            date=now,
            address="Chuck's Produce Salmon Creek WA",
            client=self.client_row,
            distributor=self.distro,
            retailer=ret_zupans,
            request_type=self.rt,
            tenant=self.tenant,
            status=self.st_done,
            state=self.state_wa,
            coordinates=[],
        )
        ev2, _ = self._seed_walkup_recap(
            name="Chuck's Event",
            address="",
            coordinates=None,
            state=self.state_wa,
            store_field="Chuck's Produce",
            city_field="Vancouver",
            when=now,
        )
        wa_reply = self._places_reply(
            [
                {
                    "displayName": {"text": "Chuck's Produce"},
                    "formattedAddress": "2302 NE 117th St, Vancouver, WA 98686, USA",
                    "location": {"latitude": 45.7069, "longitude": -122.6464},
                }
            ]
        )
        with (
            override_settings(OPENAI_API_KEY=""),
            mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
            mock.patch("events.recap_store_geocoder.requests.post", return_value=wa_reply),
        ):
            rep = intel.repair_account_map_pins_sync(self.tenant.id, limit=10)
        assert rep.repaired == 2
        assert rep.not_found == 0
        assert rep.remaining == 0
        assert em.RequestMapPoint.objects.get(request=req2).status == "ok"
        assert em.EventMapPoint.objects.get(event=ev2).status == "ok"

        # Idempotent GraphQL repairAccountMapPins mutation -> repaired=0
        rep_mut = """
        mutation Repair($tenantId: ID) {
          repairAccountMapPins(tenantId: $tenantId, limit: 10) {
            repaired
            notFound
            remaining
            lookupAvailable
          }
        }
        """
        gql_rep = async_to_sync(self._execute_mutation)(
            rep_mut, {"tenantId": str(self.tenant.id)}, user=self.client_user
        )
        assert gql_rep.errors is None, gql_rep.errors
        assert gql_rep.data["repairAccountMapPins"]["repaired"] == 0

        # 4. /api/tasks/resolve-event-map-point endpoint (_secret_ok auth + success)
        ev_task, _ = self._seed_walkup_recap(
            name="Whole Foods Pearl District",
            address="",
            coordinates=None,
            state=self.state_or,
            location=self.loc_pdx,
            store_field="Whole Foods Market Pearl",
            city_field="Portland",
            when=now,
        )
        http_client = Client()

        # Unconfigured secret fails closed (403)
        with override_settings(CLOUD_TASKS_SECRET="", ALLOWED_HOSTS=["*"]):
            r_unconf = http_client.post(
                "/api/tasks/resolve-event-map-point",
                data=json.dumps({"event_id": ev_task.pk}),
                content_type="application/json",
                HTTP_X_TASKS_SECRET="anything",
            )
        assert r_unconf.status_code == 403

        with override_settings(CLOUD_TASKS_SECRET="r16-task-secret", ALLOWED_HOSTS=["*"]):
            # Missing / wrong secret rejected (403)
            r_missing = http_client.post(
                "/api/tasks/resolve-event-map-point",
                data=json.dumps({"event_id": ev_task.pk}),
                content_type="application/json",
            )
            assert r_missing.status_code == 403

            r_bad_secret = http_client.post(
                "/api/tasks/resolve-event-map-point",
                data=json.dumps({"event_id": ev_task.pk}),
                content_type="application/json",
                HTTP_X_TASKS_SECRET="wrong-secret",
            )
            assert r_bad_secret.status_code == 403

            # GET rejected (405)
            r_get = http_client.get(
                "/api/tasks/resolve-event-map-point",
                HTTP_X_TASKS_SECRET="r16-task-secret",
            )
            assert r_get.status_code == 405

            # Bad JSON / missing event_id returns 200 ok=False (prevents Cloud Tasks retry storm)
            r_bad_json = http_client.post(
                "/api/tasks/resolve-event-map-point",
                data="{not-json",
                content_type="application/json",
                HTTP_X_TASKS_SECRET="r16-task-secret",
            )
            assert r_bad_json.status_code == 200
            assert r_bad_json.json()["ok"] is False

            # Valid secret resolves event without mutating Event.coordinates
            wf_reply = self._places_reply(
                [
                    {
                        "displayName": {"text": "Whole Foods Market Pearl"},
                        "formattedAddress": "1210 NW Couch St, Portland, OR 97209, USA",
                        "location": {"latitude": 45.5236, "longitude": -122.6834},
                    }
                ]
            )
            with (
                override_settings(OPENAI_API_KEY=""),
                mock.patch("events.recap_store_geocoder._google_maps_api_key", return_value="gmaps-key"),
                mock.patch("events.recap_store_geocoder.requests.post", return_value=wf_reply),
            ):
                r_ok = http_client.post(
                    "/api/tasks/resolve-event-map-point",
                    data=json.dumps({"event_id": ev_task.pk}),
                    content_type="application/json",
                    HTTP_X_TASKS_SECRET="r16-task-secret",
                )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"ok": True, "outcome": "ok"}
        emp_task = em.EventMapPoint.objects.get(event=ev_task)
        assert emp_task.status == "ok"
        assert emp_task.resolved_name == "Whole Foods Market Pearl"
        ev_task.refresh_from_db()
        assert ev_task.coordinates is None
