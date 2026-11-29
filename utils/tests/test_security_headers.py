"""Tests for Django security headers, Cloud Run proxy SSL header, and API CSP."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from django.conf import settings
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, override_settings

from utils.security_headers import (
    DEFAULT_CONTENT_SECURITY_POLICY,
    DEFAULT_PERMISSIONS_POLICY,
    security_headers_middleware,
)


class SecurityHeadersMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(DEBUG=True)
    def test_debug_true_skips_security_headers_by_default(self):
        mw = security_headers_middleware(lambda _req: HttpResponse("ok"))
        resp = mw(self.factory.get("/"))
        assert "Permissions-Policy" not in resp.headers
        assert "Content-Security-Policy" not in resp.headers

    @override_settings(DEBUG=False)
    def test_debug_false_sets_permissions_policy_and_csp(self):
        mw = security_headers_middleware(lambda _req: HttpResponse("ok"))
        resp = mw(self.factory.get("/"))
        assert resp.headers["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
        assert resp.headers["Content-Security-Policy"] == DEFAULT_CONTENT_SECURITY_POLICY

    @override_settings(DEBUG=False)
    def test_async_middleware_sets_headers_and_preserves_existing_csp(self):
        async def async_view(_req):
            resp = HttpResponse("ok")
            resp["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
            return resp

        mw = security_headers_middleware(async_view)
        resp = asyncio.run(mw(self.factory.get("/oauth/authorize")))
        assert resp.headers["Content-Security-Policy"] == "default-src 'none'; frame-ancestors 'none'"
        assert resp.headers["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY

    @override_settings(
        DEBUG=False,
        PERMISSIONS_POLICY="geolocation=(self)",
        CONTENT_SECURITY_POLICY="default-src 'self'",
    )
    def test_policy_settings_overrides(self):
        mw = security_headers_middleware(lambda _req: HttpResponse("ok"))
        resp = mw(self.factory.get("/"))
        assert resp.headers["Permissions-Policy"] == "geolocation=(self)"
        assert resp.headers["Content-Security-Policy"] == "default-src 'self'"

    @override_settings(
        DEBUG=False,
        SECURE_HSTS_SECONDS=31536000,
        SECURE_HSTS_INCLUDE_SUBDOMAINS=True,
        SECURE_HSTS_PRELOAD=True,
        SECURE_CONTENT_TYPE_NOSNIFF=True,
        SECURE_REFERRER_POLICY="strict-origin-when-cross-origin",
        X_FRAME_OPTIONS="SAMEORIGIN",
        SECURE_SSL_REDIRECT=False,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_full_middleware_stack_emits_hsts_and_security_headers_behind_proxy(self):
        client = Client()
        resp = client.get(
            "/api/public/nonexistent-security-probe",
            HTTP_X_FORWARDED_PROTO="https",
        )
        assert resp.status_code != 301
        assert resp.headers["Strict-Transport-Security"] == (
            "max-age=31536000; includeSubDomains; preload"
        )
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert resp.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert resp.headers["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY
        assert resp.headers["Content-Security-Policy"] == DEFAULT_CONTENT_SECURITY_POLICY

        # Without X-Forwarded-Proto=https, no redirect loop occurs
        plain_resp = client.get("/api/public/nonexistent-security-probe")
        assert plain_resp.status_code != 301
        assert "Strict-Transport-Security" not in plain_resp.headers

    @override_settings(
        DEBUG=False,
        SECURE_HSTS_SECONDS=31536000,
        SECURE_HSTS_INCLUDE_SUBDOMAINS=True,
        SECURE_HSTS_PRELOAD=True,
        SECURE_CONTENT_TYPE_NOSNIFF=True,
        SECURE_REFERRER_POLICY="strict-origin-when-cross-origin",
        X_FRAME_OPTIONS="SAMEORIGIN",
        SECURE_SSL_REDIRECT=False,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_oauth_page_preserves_stricter_csp_and_xfo(self):
        from spark_mcp.oauth import _page

        req = self.factory.get("/oauth/authorize", HTTP_X_FORWARDED_PROTO="https")
        with patch("spark_mcp.oauth.render", return_value=HttpResponse("oauth html")):
            resp = _page(req, mode="error", error="bad")
        mw = security_headers_middleware(lambda _req: resp)
        final = mw(req)
        assert final.headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in final.headers["Content-Security-Policy"]
        assert final.headers["Referrer-Policy"] == "no-referrer"
        assert final.headers["Permissions-Policy"] == DEFAULT_PERMISSIONS_POLICY

    def test_proxy_header_and_ssl_redirect_defaults_configured(self):
        assert settings.SECURE_PROXY_SSL_HEADER == ("HTTP_X_FORWARDED_PROTO", "https")
        assert settings.SECURE_SSL_REDIRECT is False
        assert "utils.security_headers.security_headers_middleware" in settings.MIDDLEWARE
        sec_idx = settings.MIDDLEWARE.index("django.middleware.security.SecurityMiddleware")
        hdr_idx = settings.MIDDLEWARE.index("utils.security_headers.security_headers_middleware")
        assert hdr_idx == sec_idx + 1

    def test_permissions_policy_allows_self_camera_mic_geolocation_for_ba_walkup(self):
        expected = "camera=(self), microphone=(self), geolocation=(self), payment=(), usb=()"
        assert DEFAULT_PERMISSIONS_POLICY == expected
        for forbidden in ("camera=()", "microphone=()", "geolocation=()"):
            assert forbidden not in DEFAULT_PERMISSIONS_POLICY

        with override_settings(DEBUG=False):
            mw = security_headers_middleware(lambda _req: HttpResponse("ok"))
            resp = mw(self.factory.get("/api/public/checkin/ABC"))
        pp = resp.headers["Permissions-Policy"]
        assert "camera=(self)" in pp
        assert "microphone=(self)" in pp
        assert "geolocation=(self)" in pp
        for forbidden in ("camera=()", "microphone=()", "geolocation=()"):
            assert forbidden not in pp
