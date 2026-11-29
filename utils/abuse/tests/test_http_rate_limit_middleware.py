"""Tests for ASGI-compatible HTTP per-IP rate-limit middleware."""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest
from django.db import DatabaseError, connection
from django.http import HttpResponse, JsonResponse
from django.test import Client, RequestFactory

from utils.abuse.middleware import rate_limit_middleware


@pytest.mark.django_db(transaction=True)
class TestHttpRateLimitMiddleware:
    @pytest.fixture(autouse=True)
    def _enable(self, settings):
        settings.ABUSE_GUARDRAILS_ENABLED = True
        settings.ABUSE_HTTP_RATE_LIMIT_ENABLED = True
        settings.ABUSE_TRUSTED_PROXY_COUNT = 1
        self.settings = settings
        self.factory = RequestFactory()

    def test_sync_public_rate_limit_429_and_headers(self):
        self.settings.ABUSE_HTTP_PUBLIC_PER_MINUTE = 2
        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))

        for _ in range(2):
            req = self.factory.get("/api/public/recap/abc", REMOTE_ADDR="198.51.100.10")
            assert mw(req).status_code == 200

        blocked = mw(self.factory.get("/api/public/recap/abc", REMOTE_ADDR="198.51.100.10"))
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1
        assert blocked["Cache-Control"] == "no-store"
        assert blocked["Content-Type"].startswith("application/json")

    def test_async_middleware_branch(self):
        self.settings.ABUSE_HTTP_MCP_PER_MINUTE = 1

        async def async_ok(_req):
            return JsonResponse({"ok": True})

        mw = rate_limit_middleware(async_ok)
        req1 = self.factory.post("/mcp", REMOTE_ADDR="198.51.100.11")
        req2 = self.factory.post("/mcp/", REMOTE_ADDR="198.51.100.11")

        assert asyncio.run(mw(req1)).status_code == 200
        blocked = asyncio.run(mw(req2))
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1
        assert blocked["Cache-Control"] == "no-store"

    def test_oauth_rate_limited(self):
        self.settings.ABUSE_HTTP_OAUTH_PER_MINUTE = 1
        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))

        assert mw(self.factory.post("/oauth/token", REMOTE_ADDR="198.51.100.12")).status_code == 200
        blocked = mw(self.factory.post("/oauth/token", REMOTE_ADDR="198.51.100.12"))
        assert blocked.status_code == 429

    def test_media_tier_uses_higher_limit_than_public(self):
        self.settings.ABUSE_HTTP_PUBLIC_PER_MINUTE = 1
        self.settings.ABUSE_HTTP_MEDIA_PER_MINUTE = 5
        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))

        ip = "198.51.100.13"
        for path in (
            "/api/public/img/thumb",
            "/api/public/media/play",
            "/api/public/media/o/tok/a.mp4",
            "/api/public/img/thumb",
            "/api/public/media/play",
        ):
            assert mw(self.factory.get(path, REMOTE_ADDR=ip)).status_code == 200

        # 6th media hit trips media tier.
        assert mw(self.factory.get("/api/public/img/thumb", REMOTE_ADDR=ip)).status_code == 429

    def test_stripe_webhook_and_options_and_unmatched_routes_exempt(self):
        self.settings.ABUSE_HTTP_PUBLIC_PER_MINUTE = 1
        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))
        ip = "198.51.100.14"

        # Stripe webhook exempt
        for _ in range(5):
            resp = mw(self.factory.post("/api/public/stripe-billing/webhook", REMOTE_ADDR=ip))
            assert resp.status_code == 200

        # OPTIONS preflight exempt
        for _ in range(5):
            resp = mw(self.factory.options("/api/public/recap/abc", REMOTE_ADDR=ip))
            assert resp.status_code == 200

        # Unmatched GraphQL / internal cron routes pass straight through
        for path in ("/api/v615204/graphql/clients", "/internal/cron/daily-digest", "/health"):
            for _ in range(3):
                assert mw(self.factory.post(path, REMOTE_ADDR=ip)).status_code == 200

    def test_fails_open_on_database_error(self):
        self.settings.ABUSE_HTTP_PUBLIC_PER_MINUTE = 1
        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))

        with mock.patch.object(connection, "cursor", side_effect=DatabaseError("db down")):
            resp = mw(self.factory.get("/api/public/recap/abc", REMOTE_ADDR="198.51.100.15"))
        assert resp.status_code == 200

    def test_429_preserves_cors_headers_through_django_middleware_stack(self):
        self.settings.ABUSE_HTTP_OAUTH_PER_MINUTE = 1
        self.settings.CORS_ALLOWED_ORIGINS = ["https://app.example.com"]
        self.settings.CORS_ALLOW_ALL_ORIGINS = False

        client = Client()
        headers = {
            "HTTP_ORIGIN": "https://app.example.com",
            "REMOTE_ADDR": "198.51.100.16",
        }
        first = client.post("/oauth/revoke", **headers)
        assert first.status_code != 429

        second = client.post("/oauth/revoke", **headers)
        assert second.status_code == 429
        assert second["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert int(second["Retry-After"]) >= 1
        assert second["Cache-Control"] == "no-store"

    def test_checkin_and_clock_tier_allows_walkup_bursts_above_public_limit(self):
        # Default settings allow 600/min and 10000/hr on checkin/clock routes
        assert self.settings.ABUSE_HTTP_CHECKIN_PER_MINUTE == 600
        assert self.settings.ABUSE_HTTP_CHECKIN_PER_HOUR == 10000
        assert self.settings.ABUSE_HTTP_PUBLIC_PER_MINUTE == 120

        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))
        ip = "198.51.100.17"

        # 150 rapid walk-up / clock calls on one shared Wi-Fi NAT IP must NOT hit 429
        # (exceeds the 120/min public tier, stays well below 600/min checkin tier).
        burst_paths = (
            "/api/public/checkin/WALKUP1/upload-url",
            "/api/public/checkin/WALKUP1/photo-check",
            "/api/public/checkin/WALKUP1/shelf-coach",
            "/api/public/checkin/WALKUP1/receipt-read",
            "/api/public/clock/CLKTOK/in",
        )
        for i in range(150):
            path = burst_paths[i % len(burst_paths)]
            resp = mw(self.factory.post(path, REMOTE_ADDR=ip))
            assert resp.status_code == 200, (i, path, resp.status_code)

        # Meanwhile, regular /api/public/* routes on the same IP still enforce 120/min.
        for i in range(120):
            assert mw(self.factory.get("/api/public/recap/abc", REMOTE_ADDR=ip)).status_code == 200
        assert mw(self.factory.get("/api/public/recap/abc", REMOTE_ADDR=ip)).status_code == 429

    def test_checkin_and_clock_tier_enforces_configured_checkin_limit(self):
        self.settings.ABUSE_HTTP_CHECKIN_PER_MINUTE = 4
        mw = rate_limit_middleware(lambda _req: HttpResponse("ok"))
        ip = "198.51.100.18"

        for path in (
            "/api/public/checkin/CODE1/upload-url",
            "/api/public/checkin/CODE1/photo-check",
            "/api/public/clock/TOK1/in",
            "/api/public/clock/TOK1/out",
        ):
            assert mw(self.factory.post(path, REMOTE_ADDR=ip)).status_code == 200

        blocked = mw(self.factory.post("/api/public/checkin/CODE1/upload-url", REMOTE_ADDR=ip))
        assert blocked.status_code == 429
        assert int(blocked["Retry-After"]) >= 1
        assert blocked["Cache-Control"] == "no-store"
