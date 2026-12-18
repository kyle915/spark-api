"""Security, reliability, and workflow hardening regression tests.

Covers the 12-item security & operational hardening sweep across:
- Deactivated-user cutoff across JWT middleware, GraphQL permissions, DRF/REST
  views, RefreshToken mutation, and Google/Apple social auth
- Google OAuth ``access_token`` ``aud``/``azp`` verification & neutral sign-in copy
- Single-use password reset token binding, magic-link ``?next=`` validation,
  and session / MCP token revocation
- GCS ``getUploadUrl`` content-type + extension allowlist
- Hardened WeasyPrint ``url_fetcher`` & IPv4-mapped IPv6 webhook SSRF guard
- Vision cron OOM / poison-photo pre-check caps & bounded concurrency
- CSV formula-injection neutralization across all export writers
- Backend GitHub Actions least-privilege ``permissions`` & safe ``env:`` passing
"""

from __future__ import annotations

import base64
import glob
import os
import re
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist
from django.test import override_settings
from gqlauth.core.middlewares import UserOrError, anon_user
from gqlauth.core.types_ import GQLAuthError
from graphql import GraphQLError

from pilot.actions import export_weekly_buyer_report_csv
from pilot.saved_views import _build_shelf_voice_csv
from pilot.webhooks import _is_disallowed_ip
from recaps.pdf import (
    MAX_DECODE_IMAGE_BYTES,
    ImageOversizedError,
    downscale_image_bytes,
)
from recaps.receipt_spend import spend_csv
from recaps.receipts_export import build_expense_rows_csv
from recaps.shelf_check import DEFAULT_RUN_SECONDS, SHELF_MAX_WORKERS
from tenants.mutations import (
    _password_fingerprint,
    _sanitize_magic_redirect,
)
from tenants.social_auth import BaseSocialAuthMutations
from utils.csv_safety import safe_csv_cell, safe_csv_row
from utils.gcs import BlobTooLargeError, download_blob_bytes
from utils.graphql.gcs_schema import validate_upload_request
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
    user_grants_ignite_admin,
)
from utils.jwt_middleware import _enforce_active_user
from utils.pdf_security import (
    build_weasyprint_html,
    is_global_public_ip,
    safe_weasyprint_url_fetcher,
)
from utils.workbook import build_files_csv, build_grid_csv


# ---------------------------------------------------------------------------
# Item 1: Deactivated-user cut-off & Google OAuth access_token aud/azp check
# ---------------------------------------------------------------------------


def test_jwt_middleware_rejects_inactive_user():
    inactive = SimpleNamespace(is_authenticated=True, is_active=False, id=42)
    result = _enforce_active_user(UserOrError(user=inactive, error=None))
    assert result.user is anon_user
    assert isinstance(result.error, GQLAuthError)


def test_jwt_middleware_preserves_active_user():
    active = SimpleNamespace(is_authenticated=True, is_active=True, id=42)
    result = _enforce_active_user(UserOrError(user=active, error=None))
    assert result.user is active
    assert result.error is None


def test_permissions_deny_inactive_admin_and_authenticated():
    inactive_admin = SimpleNamespace(
        is_authenticated=True,
        is_active=False,
        is_staff=True,
        is_superuser=True,
        email="admin@igniteproductions.co",
        role=SimpleNamespace(slug="spark"),
    )
    assert user_grants_ignite_admin(inactive_admin) is False

    perm = StrictIsAuthenticated()
    info = SimpleNamespace(
        context=SimpleNamespace(
            request=SimpleNamespace(user=inactive_admin),
            user=inactive_admin,
        )
    )
    assert perm.has_permission(None, info) is False


@pytest.mark.asyncio
async def test_resolve_request_user_access_denies_inactive_user():
    inactive = SimpleNamespace(
        is_authenticated=True,
        is_active=False,
        is_staff=True,
        is_superuser=True,
        email="kyle@igniteproductions.co",
        role=SimpleNamespace(slug="spark"),
    )
    role_slug, is_staff, is_super, email = await resolve_request_user_access(inactive)
    assert (role_slug, is_staff, is_super) == (None, False, False)
    assert getattr(email, "ignite_domain_untrusted", False) is True
    assert _is_admin_access(role_slug, is_staff, is_super, email) is False


def test_rest_authenticated_user_helpers_block_inactive():
    from brand_chat.views import _authenticated_user as chat_auth_user
    from tenants.brand_kit_studio import _authenticated_user as kit_auth_user

    inactive = SimpleNamespace(is_authenticated=True, is_active=False, id=7)
    req = SimpleNamespace(user=inactive, META={}, headers={})
    assert chat_auth_user(req) is None
    assert kit_auth_user(req) is None


def test_jwt_middleware_handles_deleted_user_object_does_not_exist():
    from utils.jwt_middleware import _get_user_or_error_resilient

    req = SimpleNamespace(META={"HTTP_AUTHORIZATION": "JWT fake"}, headers={})
    with (
        patch("utils.jwt_middleware._ensure_usable_connection"),
        patch(
            "utils.jwt_middleware.get_user_or_error",
            side_effect=ObjectDoesNotExist("User does not exist"),
        ),
    ):
        uoe = _get_user_or_error_resilient(req)
    assert uoe.user is anon_user
    assert isinstance(uoe.error, GQLAuthError)


@pytest.mark.asyncio
async def test_google_access_token_rejects_foreign_audience():
    fake_tokeninfo = MagicMock(status_code=200)
    fake_tokeninfo.json.return_value = {
        "aud": "evil-other-app.apps.googleusercontent.com",
        "azp": "evil-other-app.apps.googleusercontent.com",
        "email": "user@brand.com",
        "email_verified": "true",
    }
    calls: list[str] = []

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, **kwargs):
            calls.append(url)
            return fake_tokeninfo

    with (
        override_settings(
            GOOGLE_OAUTH_AUDIENCES=["spark-legit.apps.googleusercontent.com"]
        ),
        patch("httpx.AsyncClient", _FakeAsyncClient),
    ):
        resp = await BaseSocialAuthMutations.social_auth_google(
            access_token="ya29.foreign-app-token"
        )
    assert resp.success is False
    assert "token" in resp.message.lower()
    # Must fail at tokeninfo without calling userinfo
    assert len(calls) == 1
    assert "tokeninfo" in calls[0]


@pytest.mark.asyncio
async def test_google_social_auth_uses_neutral_unregistered_message():
    with (
        patch(
            "tenants.oauth.verify_google_id_token",
            return_value=SimpleNamespace(
                email="unknown@example.com",
                email_verified=True,
                first_name="Test",
                last_name="User",
            ),
        ),
        patch(
            "tenants.social_auth.User.objects.filter",
            return_value=MagicMock(
                order_by=MagicMock(
                    return_value=MagicMock(first=MagicMock(return_value=None))
                )
            ),
        ),
    ):
        resp = await BaseSocialAuthMutations.social_auth_google(
            id_token="fake.id.token"
        )
    assert resp.success is False
    assert "not registered" not in resp.message.lower()
    assert "unable to sign in" in resp.message.lower()


@pytest.mark.django_db(transaction=True)
def test_active_user_refresh_token_blocks_deactivated_user():
    from gqlauth.models import RefreshToken
    from tenants.models import User
    from tenants.schema import ActiveUserRefreshToken
    from tenants.tests.base import ensure_role

    role = ensure_role("Client", slug="client")
    user = User.objects.create_user(
        username="inactive-refresh@test.com",
        email="inactive-refresh@test.com",
        password="StrongPassword123!@#",
        role=role,
        is_active=True,
    )
    rt = RefreshToken.from_user(user)
    user.is_active = False
    user.save(update_fields=["is_active"])

    res = ActiveUserRefreshToken.resolve_mutation(
        info=SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace())),
        input_=SimpleNamespace(refresh_token=rt.token, revoke_refresh_token=False),
    )
    assert res.success is False
    rt.refresh_from_db()
    assert rt.revoked is not None


# ---------------------------------------------------------------------------
# Item 2: Magic-link ?next= validation & single-use password reset binding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("/recaps/123?tab=photos", "/recaps/123?tab=photos"),
        ("/client/overview", "/client/overview"),
        ("//evil.com/phish", ""),
        ("https://evil.com/phish", ""),
        ("http://evil.com", ""),
        ("javascript:alert(1)", ""),
        ("/\\evil.com", ""),
        ("/good\r\nSet-Cookie: a=b", ""),
        ("/good\nnext", ""),
        ("/" + "a" * 550, ""),
        ("", ""),
        (None, ""),
    ],
)
def test_sanitize_magic_redirect(raw, expected):
    assert _sanitize_magic_redirect(raw) == expected


def test_password_fingerprint_changes_when_password_changes():
    user = SimpleNamespace(pk=7, password="pbkdf2_sha256$old-hash")
    fp1 = _password_fingerprint(user)
    assert len(fp1) == 16
    user.password = "pbkdf2_sha256$new-hash"
    fp2 = _password_fingerprint(user)
    assert fp1 != fp2


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_password_reset_token_is_single_use_and_revokes_sessions():
    from asgiref.sync import sync_to_async
    from gqlauth.models import RefreshToken
    from tenants.models import User
    from tenants.mutations import ConfirmPasswordResetInput, SparkUserMutations
    from tenants.tests.base import ensure_role

    @sync_to_async
    def _setup():
        role = ensure_role("Client", slug="client")
        user = User.objects.create_user(
            username="reset-once@test.com",
            email="reset-once@test.com",
            password="OldStrongPassword!2026",
            role=role,
            is_active=True,
        )
        rt = RefreshToken.from_user(user)
        return user, rt

    user, rt = await _setup()

    token = signing.dumps(
        {
            "u": user.id,
            "e": user.email,
            "k": "pwd",
            "p": _password_fingerprint(user),
        },
        salt="spark.password-reset.v1",
    )

    info = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace()))
    mut = SparkUserMutations()

    # Weak password must be rejected by Django validators
    weak = await mut.confirm_password_reset(
        info,
        input=ConfirmPasswordResetInput(
            token=token, password1="password123", password2="password123"
        ),
    )
    assert weak.success is False

    # First valid reset succeeds and revokes refresh tokens
    first = await mut.confirm_password_reset(
        info,
        input=ConfirmPasswordResetInput(
            token=token,
            password1="BrandNew!Unique#Pass2026",
            password2="BrandNew!Unique#Pass2026",
        ),
    )
    assert first.success is True
    await sync_to_async(rt.refresh_from_db)()
    assert rt.revoked is not None

    # Replay of the exact same signed token must fail (single-use)
    replay = await mut.confirm_password_reset(
        info,
        input=ConfirmPasswordResetInput(
            token=token,
            password1="Another!Unique#Pass2026",
            password2="Another!Unique#Pass2026",
        ),
    )
    assert replay.success is False
    assert "already been used" in replay.message.lower()


# ---------------------------------------------------------------------------
# Item 3: GCS getUploadUrl content-type & extension allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "file_path, content_type, expected_ct",
    [
        ("recaps/abc/photo.jpg", "image/jpeg", "image/jpeg"),
        ("recaps/abc/photo.heic", "image/heic", "image/heic"),
        ("recaps/abc/photo.jpg", "application/octet-stream", "application/octet-stream"),
        ("documents/deck.pdf", "application/pdf; charset=binary", "application/pdf"),
        ("chat_attachments/t1/clip.mp4", "video/mp4", "video/mp4"),
        ("products/sheet.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("products/data.csv", "text/csv; charset=utf-8", "text/csv"),
    ],
)
def test_validate_upload_request_allows_safe_files(file_path, content_type, expected_ct):
    assert validate_upload_request(file_path, content_type) == expected_ct


@pytest.mark.parametrize(
    "file_path, content_type",
    [
        ("recaps/abc/xss.svg", "image/svg+xml"),
        ("recaps/abc/xss.svg", "application/octet-stream"),
        ("documents/phish.html", "text/html"),
        ("documents/phish.htm", "application/octet-stream"),
        ("documents/payload.js", "application/javascript"),
        ("documents/payload.js", "text/plain"),
        ("documents/feed.xml", "application/xml"),
        ("documents/run.exe", "application/octet-stream"),
        ("documents/noext", "text/html"),
    ],
)
def test_validate_upload_request_blocks_active_payloads(file_path, content_type):
    with pytest.raises(GraphQLError):
        validate_upload_request(file_path, content_type)


# ---------------------------------------------------------------------------
# Item 4: WeasyPrint url_fetcher & IPv4-mapped IPv6 webhook SSRF guard
# ---------------------------------------------------------------------------


def test_weasyprint_fetcher_decodes_data_uri():
    assert getattr(safe_weasyprint_url_fetcher, "_fail_on_errors", None) is False
    raw = b"\x89PNG\r\n\x1a\n"
    uri = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    res = safe_weasyprint_url_fetcher(uri)
    if hasattr(res, "read"):
        assert res.read() == raw
        assert res.content_type == "image/png"
        res.close()
    else:
        assert res["string"] == raw
        assert res["mime_type"] == "image/png"


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://storage.googleapis.com/bucket/a.png",
        "https://169.254.169.254/computeMetadata/v1/",
        "https://127.0.0.1/secret",
        "https://[::ffff:169.254.169.254]/computeMetadata/v1/",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://localhost/internal",
        "ftp://example.com/a.png",
        "",
    ],
)
def test_weasyprint_fetcher_blocks_local_http_and_ssrf(bad_url):
    with pytest.raises(ValueError):
        safe_weasyprint_url_fetcher(bad_url)


def test_build_weasyprint_html_wires_fetcher_and_supports_test_stubs():
    captured = {}

    class RealStyleHTML:
        def __init__(self, *, string, url_fetcher=None):
            captured["string"] = string
            captured["url_fetcher"] = url_fetcher

    build_weasyprint_html(RealStyleHTML, "<p>ok</p>")
    assert captured["string"] == "<p>ok</p>"
    assert captured["url_fetcher"] is safe_weasyprint_url_fetcher

    class MinimalStubHTML:
        def __init__(self, *, string):
            self.string = string

    stub = build_weasyprint_html(MinimalStubHTML, "<p>stub</p>")
    assert stub.string == "<p>stub</p>"


@pytest.mark.parametrize(
    "ip_str, blocked",
    [
        ("::ffff:169.254.169.254", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:10.0.0.1", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),
        ("127.0.0.1", True),
        ("fc00::1", True),
        ("fe80::1", True),
        ("8.8.8.8", False),
        ("2606:4700:4700::1111", False),
    ],
)
def test_webhook_and_pdf_ip_guards_block_private_and_mapped_ipv6(ip_str, blocked):
    assert _is_disallowed_ip(ip_str) is blocked
    assert is_global_public_ip(ip_str) is (not blocked)


# ---------------------------------------------------------------------------
# Item 5: Backend GitHub Actions workflow hardening static invariants
# ---------------------------------------------------------------------------


def test_all_backend_workflows_have_permissions_and_no_unsafe_run_interpolation():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    workflow_paths = sorted(
        glob.glob(os.path.join(repo_root, ".github", "workflows", "*.yml"))
    )
    assert len(workflow_paths) >= 70

    for path in workflow_paths:
        text = open(path, encoding="utf-8").read()
        assert re.search(
            r"^permissions:", text, re.M
        ), f"Missing top-level permissions: in {os.path.basename(path)}"

        lines = text.splitlines()
        in_run = False
        run_indent = 0
        for idx, line in enumerate(lines, 1):
            m = re.match(r"^(\s*)(?:-\s*)?run:\s*(.*)$", line)
            if m:
                run_indent = len(m.group(1))
                rest = m.group(2).strip()
                in_run = rest in ("|", ">", "|-", ">-")
                if not in_run:
                    assert not re.search(
                        r"\$\{\{[^}]*(inputs\.|secrets\.|github\.event\.)", rest
                    ), f"Unsafe run interpolation in {path}:{idx}"
                continue
            if in_run:
                if line.strip() == "":
                    continue
                if len(line) - len(line.lstrip()) <= run_indent:
                    in_run = False
                else:
                    assert not re.search(
                        r"\$\{\{[^}]*(inputs\.|secrets\.|github\.event\.)", line
                    ), f"Unsafe run interpolation in {path}:{idx}"

    # The 4 paused schedules must stay commented out on develop before syncing to main
    for paused in (
        "check-cron-health.yml",
        "daily-admin-digest.yml",
        "daily-new-gig-digest.yml",
        "daily-recap-reminders.yml",
    ):
        text = open(
            os.path.join(repo_root, ".github", "workflows", paused),
            encoding="utf-8",
        ).read()
        assert not re.search(
            r"(?m)^\s+schedule:\s*$", text
        ), f"{paused} unexpectedly re-enabled schedule:"


# ---------------------------------------------------------------------------
# Item 9: Vision cron memory/size bounds & poison-photo guards
# ---------------------------------------------------------------------------


def test_download_blob_bytes_rejects_oversized_blob_before_download():
    fake_blob = MagicMock()
    fake_blob.size = 30 * 1024 * 1024
    fake_bucket = MagicMock()
    fake_bucket.blob.return_value = fake_blob
    fake_client = MagicMock()
    fake_client.bucket.return_value = fake_bucket

    with (
        patch("utils.gcs.get_gcs_client", return_value=fake_client),
        pytest.raises(BlobTooLargeError),
    ):
        download_blob_bytes("recaps/huge.jpg", max_bytes=25 * 1024 * 1024)

    fake_blob.reload.assert_called_once()
    fake_blob.download_as_bytes.assert_not_called()


def test_downscale_image_bytes_strict_limits_rejects_oversized_buffer():
    oversized = b"\x00" * (MAX_DECODE_IMAGE_BYTES + 1)
    with pytest.raises(ImageOversizedError):
        downscale_image_bytes(oversized, strict_limits=True)


def test_shelf_check_concurrency_and_budget_caps():
    assert SHELF_MAX_WORKERS == 2
    assert DEFAULT_RUN_SECONDS == 120


# ---------------------------------------------------------------------------
# Item 10: CSV formula-injection neutralization across export writers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("=CMD|' /C calc'!A0", "'=CMD|' /C calc'!A0"),
        ("+1+1", "'+1+1"),
        ("-@SUM(1,1)", "'-@SUM(1,1)"),
        ("@SUM(A1:A2)", "'@SUM(A1:A2)"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
        ("-12.4%", "-12.4%"),
        ("-$45.00", "-$45.00"),
        ("-1,234.56", "-1,234.56"),
        ("-5", "-5"),
        (42, 42),
        (-3.14, -3.14),
        (Decimal("-9.99"), Decimal("-9.99")),
        (None, None),
        ("Whole Foods Market", "Whole Foods Market"),
    ],
)
def test_safe_csv_cell(raw, expected):
    assert safe_csv_cell(raw) == expected


def test_safe_csv_row_and_export_writers_escape_formulas():
    assert safe_csv_row(["=1+1", "-12.4%", "ok"]) == ["'=1+1", "-12.4%", "ok"]

    grid_csv = build_grid_csv(
        {
            "columns": [{"header": "=BadHeader", "kind": "text"}],
            "rows": [["=IMPORTXML(\"http://evil\",\"//a\")"]],
        }
    )
    assert "'=BadHeader" in grid_csv
    assert "'=IMPORTXML" in grid_csv

    files_csv = build_files_csv(
        {
            "files": [
                {
                    "category": "Photos",
                    "event_name": "+EVIL()",
                    "event_date": "2026-12-17",
                    "ba": "@BA",
                    "name": "img.jpg",
                    "url": "https://example.com/a.jpg",
                    "recap_uuid": "uuid-1",
                }
            ]
        }
    )
    assert "'+EVIL()" in files_csv
    assert "'@BA" in files_csv

    receipt_csv = spend_csv(
        [{"merchant": "=HYPERLINK(\"https://evil\")", "note": "@note"}]
    )
    assert "'=HYPERLINK" in receipt_csv
    assert "'@note" in receipt_csv

    expense_csv = build_expense_rows_csv(
        [
            {
                "event_date": "2026-12-17",
                "ba_name": "=EvilBA",
                "ba_email": "ba@example.com",
                "event_name": "Demo",
                "address": "+123 Main",
                "amount": 10.0,
                "corpo_card": False,
                "files": [],
                "recap_uuid": "r-1",
            }
        ]
    )
    assert "'=EvilBA" in expense_csv
    assert "'+123 Main" in expense_csv

    shelf_csv = _build_shelf_voice_csv(
        {
            "stores": [
                {
                    "store_name": "=cmd|' /C calc'!A0",
                    "market": "LA",
                    "state_code": "CA",
                    "price_drift_pct": -12.5,
                }
            ]
        }
    )
    assert "'=cmd|" in shelf_csv
    assert "-12.5%" in shelf_csv

    buyer_csv = export_weekly_buyer_report_csv(
        {
            "pos_available": False,
            "rows": [
                {
                    "store_label": "@Store",
                    "retailer_banner": "=Retailer",
                    "market": "LA",
                    "state": "CA",
                    "providers": ["Ignite"],
                    "visit_count": 1,
                    "supported_brand_cost": "100.00",
                    "has_incomplete_cost": False,
                    "total_brand_cost": "100.00",
                    "samples_distributed": 10,
                    "rep_observed_units": 5,
                    "matched_register_units": None,
                    "adjusted_register_units": None,
                    "pos_coverage_label": "Unavailable",
                    "recommendation_summary": "+Reason",
                    "current_action_type": "Rebook",
                    "current_action_status": "",
                    "current_action_owner": "",
                }
            ],
        }
    )
    assert "'=Retailer" in buyer_csv
    assert "'@Store" in buyer_csv
    assert "'+Reason" in buyer_csv
