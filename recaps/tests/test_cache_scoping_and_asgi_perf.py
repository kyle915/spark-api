"""Regression & SQL-compilation tests for Backend Worker 3 perf & isolation upgrades.

Covers:
1. Tenant-scoped report cache & sidebar counts cache invalidation
   (`recaps/report_cache.py`, `utils/sidebar_counts_cache.py`).
2. Unblocking Hypercorn's single sync ASGI thread:
   - async SSE `brand_chat/views.py:brand_chat_stream` + rate-limit + Legal gate
   - async `utils/thumb_views.py:thumb` + positive immutable existence cache
   - cache-backed read-only media rate limiter in `utils/abuse/middleware.py`
   - end-of-request ephemeral connection teardown in `utils/jwt_middleware.py`
3. Check-in submit N+1 elimination & bounded SQL store scans
   (`ambassadors/checkin_web.py`).
4. Cached Insights resolvers + off-thread execution + `logger.exception` logging
   (`recaps/report_types.py`) and SQL-aggregated `brand_chat/service.py:list_sessions`.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import uuid
from datetime import date, datetime, timedelta, timezone as dt_tz
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.db.models.query import QuerySet
from django.http import HttpResponse
from django.test import AsyncRequestFactory, RequestFactory, override_settings
from django.utils import timezone
from gqlauth.core.middlewares import UserOrError
from PIL import Image

from ambassadors import checkin_web
from brand_chat import service as brand_chat_service
from brand_chat import views as brand_chat_views
from recaps import report_cache, report_types
from utils import jwt_middleware, sidebar_counts_cache, thumb_views
from utils.abuse.limiter import RateLimitResult
from utils.abuse.middleware import rate_limit_middleware


# ─── 1. Tenant-Scoped Report Cache & Sidebar Counts Cache ──────────


def test_report_cache_tenant_isolation_and_ignores_unrelated_models():
    cache.clear()
    report_cache.bump_tenant_report_cache(None)

    stamp_calls = {101: 0, 202: 0}

    class _FakeCursor:
        def __init__(self):
            self._tid = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, _sql, params):
            self._tid = int(params[0])
            stamp_calls[self._tid] = stamp_calls.get(self._tid, 0) + 1

        def fetchone(self):
            return (f"db-stamp-{self._tid}-{stamp_calls[self._tid]}",)

    compute_calls = {101: 0, 202: 0}

    def _compute(tid: int):
        compute_calls[tid] += 1
        return {"tenant": tid, "run": compute_calls[tid]}

    with (
        override_settings(REPORT_CACHE_STAMP_TTL_SECONDS=30.0),
        patch.object(
            report_cache.connection, "cursor", side_effect=lambda: _FakeCursor()
        ),
    ):
        # Prime both Tenant A (101) and Tenant B (202).
        a1 = report_cache.cached_tenant_report("kpi", 101, {"y": 2026}, lambda: _compute(101))
        b1 = report_cache.cached_tenant_report("kpi", 202, {"y": 2026}, lambda: _compute(202))
        assert a1 == {"tenant": 101, "run": 1}
        assert b1 == {"tenant": 202, "run": 1}
        assert stamp_calls == {101: 1, 202: 1}

        # Unrelated models (User.last_login, RefreshToken, PushNotification,
        # AuditLogEntry, AbuseAuditEvent) must NOT bust either tenant's report
        # cache or _STAMP_MEMO.
        global_epoch_before = report_cache._REPORT_MUTATION_EPOCH
        for model_name in (
            "User",
            "RefreshToken",
            "PushNotification",
            "AuditLogEntry",
            "AbuseAuditEvent",
            "Session",
        ):
            fake_sender = type(model_name, (), {})
            report_cache._on_any_model_mutation(
                sender=fake_sender, instance=SimpleNamespace(pk=1, tenant_id=101)
            )

        assert report_cache._REPORT_MUTATION_EPOCH == global_epoch_before
        assert report_cache.cached_tenant_report("kpi", 101, {"y": 2026}, lambda: _compute(101)) == a1
        assert report_cache.cached_tenant_report("kpi", 202, {"y": 2026}, lambda: _compute(202)) == b1
        assert compute_calls == {101: 1, 202: 1}
        assert stamp_calls == {101: 1, 202: 1}

        # Tenant A mutation (CustomRecap with tenant_id=101) invalidates ONLY Tenant A.
        report_cache._on_any_model_mutation(
            sender=type("CustomRecap", (), {}),
            instance=SimpleNamespace(tenant_id=101),
        )
        assert (101, "all") not in report_cache._STAMP_MEMO
        assert (202, "all") in report_cache._STAMP_MEMO

        # Tenant B still hits BOTH _STAMP_MEMO and report cache!
        b2 = report_cache.cached_tenant_report("kpi", 202, {"y": 2026}, lambda: _compute(202))
        assert b2 == {"tenant": 202, "run": 1}
        assert compute_calls[202] == 1
        assert stamp_calls[202] == 1

        # Tenant A recomputes fresh!
        a2 = report_cache.cached_tenant_report("kpi", 101, {"y": 2026}, lambda: _compute(101))
        assert a2 == {"tenant": 101, "run": 2}
        assert compute_calls[101] == 2
        assert stamp_calls[101] == 2

        # Nested relation resolution without DB queries (CustomFieldValue -> custom_recap.tenant_id).
        nested_inst = SimpleNamespace(custom_recap=SimpleNamespace(tenant_id=101))
        report_cache._on_any_model_mutation(
            sender=type("CustomFieldValue", (), {}), instance=nested_inst
        )
        assert (101, "all") not in report_cache._STAMP_MEMO
        assert (202, "all") in report_cache._STAMP_MEMO

        # Cache key must NOT depend on process-local global _REPORT_MUTATION_EPOCH
        # when a real DB stamp is present (shared Redis cache compatibility).
        key_before = report_cache.build_tenant_report_cache_key("kpi", 202, {"y": 2026})
        with report_cache._LOCK:
            report_cache._REPORT_MUTATION_EPOCH += 7
            # Keep Tenant 202's DB stamp identical by seeding memo with new global epoch.
            report_cache._STAMP_MEMO[(202, "all")] = (
                report_cache.time.monotonic() + 30.0,
                (report_cache._REPORT_MUTATION_EPOCH, report_cache._TENANT_MUTATION_EPOCH.get(202, 0)),
                "db-stamp-202-1",
            )
        key_after = report_cache.build_tenant_report_cache_key("kpi", 202, {"y": 2026})
        assert key_before == key_after


def test_sidebar_counts_cache_tenant_scoping_and_model_allowlist():
    sidebar_counts_cache.invalidate_sidebar_counts()

    calls = {"a": 0, "b": 0, "admin": 0, "walkup_a": 0, "walkup_b": 0}

    def _inc(label: str):
        calls[label] += 1
        return calls[label]

    with override_settings(SIDEBAR_COUNTS_CACHE_TTL_SECONDS=60.0):
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", 101), lambda: _inc("a")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", 202), lambda: _inc("b")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", None), lambda: _inc("admin")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("pending_walkup_count", ("admin", 101)), lambda: _inc("walkup_a")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("pending_walkup_count", ("admin", 202)), lambda: _inc("walkup_b")) == 1

        # Unrelated models (User.last_login, PushNotification, RefreshToken, BrandInsight)
        # must NEVER clear any sidebar count!
        for unrelated in ("User", "PushNotification", "RefreshToken", "AbuseAuditEvent", "BrandInsight"):
            sidebar_counts_cache.invalidate_sidebar_counts(
                sender=type(unrelated, (), {}),
                instance=SimpleNamespace(tenant_id=101),
            )
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", 101), lambda: _inc("a")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", 202), lambda: _inc("b")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", None), lambda: _inc("admin")) == 1

        # Saving a sidebar-relevant model (Request) for Tenant 101 invalidates
        # Tenant 101 + global admin (None), while Tenant 202 stays warm!
        sidebar_counts_cache.invalidate_sidebar_counts(
            sender=type("Request", (), {}),
            instance=SimpleNamespace(tenant_id=101),
        )
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", 101), lambda: _inc("a")) == 2
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", None), lambda: _inc("admin")) == 2
        assert sidebar_counts_cache.cached_sidebar_value(("pending_walkup_count", ("admin", 101)), lambda: _inc("walkup_a")) == 2
        # Tenant 202 was NOT touched!
        assert sidebar_counts_cache.cached_sidebar_value(("sidebar_request_counts", 202), lambda: _inc("b")) == 1
        assert sidebar_counts_cache.cached_sidebar_value(("pending_walkup_count", ("admin", 202)), lambda: _inc("walkup_b")) == 1


# ─── 2. Async ASGI Views, Thumb Cache, Media Rate Limit, JWT Middleware ─


def test_brand_chat_stream_is_async_and_enforces_rate_limit_and_legal_gate():
    assert inspect.iscoroutinefunction(brand_chat_views.brand_chat_stream)

    arf = AsyncRequestFactory()
    fake_user = SimpleNamespace(pk=7, is_authenticated=True)
    fake_tenant = SimpleNamespace(id=42, name="Alpha Brew")

    # 1) Async SSE streaming on ASGIRequest produces async StreamingHttpResponse.
    def _fake_ask_stream(
        _u, _t, _q, _c, *, current_path=None, ops_mode=False, states=None, chains=None
    ):
        yield ("status", {"stage": "thinking", "label": "Checking…"})
        yield ("delta", {"text": "Hello from Spark."})
        yield ("done", {"ok": True, "turn": {"status": "answered"}})

    req_ok = arf.post(
        "/api/brand-chat/stream",
        data=json.dumps({"tenantId": "42", "question": "How did we do?"}),
        content_type="application/json",
        HTTP_ACCEPT_ENCODING="gzip, br",
    )

    async def _run_ok():
        with (
            patch("brand_chat.views._authenticated_user", return_value=fake_user),
            patch("brand_chat.views._resolve_ops_and_tenant", return_value=(False, fake_tenant)),
            patch("brand_chat.service.ask_stream", side_effect=_fake_ask_stream),
        ):
            resp = await brand_chat_views.brand_chat_stream(req_ok)
            assert resp.status_code == 200
            assert resp.is_async is True
            assert resp["Content-Type"].startswith("text/event-stream")
            assert resp["Cache-Control"] == "no-cache, no-transform"
            assert resp["X-Accel-Buffering"] == "no"
            chunks = [part async for part in resp.streaming_content]
            return b"".join(chunks).decode("utf-8")

    body = asyncio.run(_run_ok())
    assert "event: status" in body
    assert "event: delta" in body
    assert "event: done" in body
    assert "HTTP_ACCEPT_ENCODING" not in req_ok.META

    # 2) Rate limit returns 429 + Retry-After + Cache-Control: no-store.
    req_rl = arf.post(
        "/api/brand-chat/stream",
        data=json.dumps({"tenantId": "42", "question": "Spam"}),
        content_type="application/json",
    )
    blocked = RateLimitResult(False, 61, 60, 60, 45, key="http:brand_chat:ip1.2.3.4:1m")
    with patch("brand_chat.views._check_rate_limit", return_value=blocked):
        resp_429 = asyncio.run(brand_chat_views.brand_chat_stream(req_rl))
    assert resp_429.status_code == 429
    assert resp_429["Retry-After"] == "45"
    assert resp_429["Cache-Control"] == "no-store"

    # 3) Legal acceptance gate blocks unaccepted users with 403 LEGAL_ACCEPTANCE_REQUIRED.
    req_legal = arf.post(
        "/api/brand-chat/stream",
        data=json.dumps({"tenantId": "42", "question": "How did we do?"}),
        content_type="application/json",
    )
    with (
        override_settings(LEGAL_ACCEPTANCE_ENFORCED=True),
        patch("brand_chat.views._check_rate_limit", return_value=None),
        patch("brand_chat.views._authenticated_user", return_value=fake_user),
        patch("legal.service.needs_acceptance", return_value=True),
    ):
        resp_403 = asyncio.run(brand_chat_views.brand_chat_stream(req_legal))
    assert resp_403.status_code == 403
    payload_403 = json.loads(resp_403.content.decode("utf-8"))
    assert payload_403["error"] == "LEGAL_ACCEPTANCE_REQUIRED"


def test_thumb_views_is_async_and_caches_positive_immutable_existence(monkeypatch):
    assert inspect.iscoroutinefunction(thumb_views.thumb)
    cache.clear()

    img = Image.new("RGB", (1200, 800), (40, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()

    store = {"recaps/gallery-1.jpg": jpeg_bytes}
    exists_calls: list[str] = []

    def _spy_exists(name: str) -> bool:
        exists_calls.append(name)
        return name in store

    def _fake_upload(name: str, data: bytes, content_type: str = "", **_kwargs) -> None:
        store[name] = data

    monkeypatch.setattr(thumb_views, "blob_exists", _spy_exists)
    monkeypatch.setattr(thumb_views, "download_blob_bytes", lambda name: store.get(name))
    monkeypatch.setattr(thumb_views, "upload_bytes", _fake_upload)
    monkeypatch.setattr(thumb_views, "public_url", lambda name: f"https://gcs/{name}")

    arf = AsyncRequestFactory()
    req1 = arf.get("/api/public/img/thumb", {"path": "recaps/gallery-1.jpg", "w": "400"})
    resp1 = asyncio.run(thumb_views.thumb(req1))
    assert resp1.status_code == 302
    assert resp1["Location"] == "https://gcs/thumbs/w400/recaps/gallery-1.jpg.webp"
    assert resp1["Cache-Control"] == "public, max-age=31536000, immutable"
    assert "Accept" in resp1["Vary"]
    assert len(exists_calls) == 1

    # Second & third gallery loads MUST hit positive cache with ZERO extra GCS blob_exists RPCs!
    for _ in range(2):
        req_n = arf.get("/api/public/img/thumb", {"path": "recaps/gallery-1.jpg", "w": "400"})
        resp_n = asyncio.run(thumb_views.thumb(req_n))
        assert resp_n.status_code == 302
        assert resp_n["Location"] == "https://gcs/thumbs/w400/recaps/gallery-1.jpg.webp"
        assert resp_n["Cache-Control"] == "public, max-age=31536000, immutable"
    assert len(exists_calls) == 1


def test_media_rate_limit_uses_cache_without_postgres_writes():
    cache.clear()
    rf = RequestFactory()
    ip = "203.0.113.55"

    with override_settings(
        ABUSE_GUARDRAILS_ENABLED=True,
        ABUSE_HTTP_RATE_LIMIT_ENABLED=True,
        ABUSE_HTTP_MEDIA_PER_MINUTE=3,
        ABUSE_HTTP_MEDIA_PER_HOUR=100,
    ):
        with (
            patch(
                "utils.abuse.middleware.hit_many",
                side_effect=AssertionError("Postgres hit_many must not run on media GET"),
            ),
            patch(
                "utils.abuse.middleware.ahit_many",
                side_effect=AssertionError("Postgres ahit_many must not run on media GET"),
            ),
        ):
            # Sync middleware branch
            mw_sync = rate_limit_middleware(lambda _r: HttpResponse("ok"))
            for path in (
                "/api/public/img/thumb?path=a.jpg",
                "/api/public/media/o/tok/a.jpg",
                "/api/public/img/thumb?path=b.jpg",
            ):
                assert mw_sync(rf.get(path, REMOTE_ADDR=ip)).status_code == 200
            blocked_sync = mw_sync(rf.get("/api/public/img/thumb", REMOTE_ADDR=ip))
            assert blocked_sync.status_code == 429
            assert int(blocked_sync["Retry-After"]) >= 1
            assert blocked_sync["Cache-Control"] == "no-store"

            # Async middleware branch
            cache.clear()

            async def _async_ok(_r):
                return HttpResponse("ok")

            mw_async = rate_limit_middleware(_async_ok)
            for _ in range(3):
                assert (
                    asyncio.run(mw_async(rf.get("/api/public/img/thumb", REMOTE_ADDR=ip))).status_code
                    == 200
                )
            blocked_async = asyncio.run(
                mw_async(rf.get("/api/public/media/play", REMOTE_ADDR=ip))
            )
            assert blocked_async.status_code == 429


def test_jwt_middleware_releases_ephemeral_connections_in_finally_not_mid_request():
    rf = RequestFactory()
    ok = UserOrError()
    events_order: list[str] = []

    def _make_conn(max_age: int):
        conn = MagicMock(settings_dict={"CONN_MAX_AGE": max_age}, in_atomic_block=False)
        conn.close.side_effect = lambda: events_order.append(f"close:{max_age}")
        return conn

    # 1) Sync: connection stays open during get_response, closes after in finally.
    eph = _make_conn(0)
    pers = _make_conn(60)

    def _sync_view(_req):
        events_order.append("view")
        assert eph.close.call_count == 0
        return HttpResponse("ok")

    mw_sync = jwt_middleware.django_jwt_middleware(_sync_view)
    with (
        patch("utils.jwt_middleware._get_user_or_error_resilient", return_value=ok),
        patch("utils.jwt_middleware.connections") as mock_conns,
    ):
        mock_conns.all.return_value = [eph, pers]
        resp = mw_sync(
            rf.get("/api/v615204/graphql/clients", HTTP_AUTHORIZATION="JWT test-token")
        )
    assert resp.status_code == 200
    assert events_order == ["view", "close:0"]
    pers.close.assert_not_called()

    # 2) Async: connection stays open during async get_response and closes even on exception.
    events_order.clear()
    eph_async = _make_conn(0)

    async def _async_boom(_req):
        events_order.append("async_view")
        assert eph_async.close.call_count == 0
        raise RuntimeError("resolver boom")

    mw_async = jwt_middleware.django_jwt_middleware(_async_boom)
    with (
        patch("utils.jwt_middleware._get_user_or_error_resilient", return_value=ok),
        patch("utils.jwt_middleware.connections") as mock_conns,
    ):
        mock_conns.all.return_value = [eph_async]
        with pytest.raises(RuntimeError, match="resolver boom"):
            asyncio.run(
                mw_async(
                    rf.get(
                        "/api/v615204/graphql/clients",
                        HTTP_AUTHORIZATION="JWT test-token",
                    )
                )
            )
    assert events_order == ["async_view", "close:0"]


# ─── 3. SQL Compilation & Bounded Query Checks (Fast <1s) ──────────


def test_list_sessions_and_checkin_store_queries_compile_and_are_bounded():
    compiled_sql: list[str] = []

    def _compile(qs: QuerySet) -> str:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()
        compiled_sql.append(sql)
        return sql

    def _fake_fetch_all(self: QuerySet) -> None:
        if self._result_cache is None:
            _compile(self)
            self._result_cache = []

    with patch.object(QuerySet, "_fetch_all", _fake_fetch_all):
        # 1) brand_chat.service.list_sessions: SQL GROUP BY + LIMIT.
        assert brand_chat_service.list_sessions(user_id=7, tenant_id=42, limit=15) == []
        assert len(compiled_sql) == 1
        ls_sql = compiled_sql[0].upper()
        assert "GROUP BY" in ls_sql
        assert "LIMIT 15" in ls_sql

        # Also verify title lookup SQL compiles when agg_rows returns a row.
        compiled_sql.clear()
        fake_cid = uuid.uuid4()
        now_ts = datetime(2026, 12, 9, 12, 0, tzinfo=dt_tz.utc)
        call_n = {"n": 0}

        def _fake_fetch_with_row(self: QuerySet) -> None:
            if self._result_cache is None:
                _compile(self)
                call_n["n"] += 1
                if call_n["n"] == 1:
                    self._result_cache = [
                        {
                            "conversation": fake_cid,
                            "turn_count": 4,
                            "last_at": now_ts,
                            "first_non_empty_id": 99,
                        }
                    ]
                else:
                    self._result_cache = [(fake_cid, "  How did Whole Foods perform?  ")]

        with patch.object(QuerySet, "_fetch_all", _fake_fetch_with_row):
            sessions = brand_chat_service.list_sessions(user_id=7, tenant_id=42, limit=15)
        assert len(sessions) == 1
        assert sessions[0] == {
            "conversation_id": str(fake_cid),
            "title": "How did Whole Foods perform?",
            "turn_count": 4,
            "last_at": now_ts.isoformat(),
        }
        assert len(compiled_sql) == 2

        # 2) checkin_store_options: Request, Retailer, Event queries all bounded <= 200.
        compiled_sql.clear()
        fake_tenant = SimpleNamespace(pk=42, id=42, _meta=SimpleNamespace(model_name="tenant"))
        from tenants.models import Tenant

        tenant_stub = Tenant(id=42, name="Alpha Brew")
        _ = fake_tenant
        assert checkin_web.checkin_store_options(tenant_stub, limit=200) == []
        assert len(compiled_sql) == 3
        for sql in compiled_sql:
            assert "LIMIT 200" in sql.upper()

        # 3) suggest_store_matches: Retailer + Request queries SQL-filtered & bounded <= 200.
        compiled_sql.clear()
        assert (
            checkin_web.suggest_store_matches(
                tenant_stub,
                "Total Wine Lees Summit",
                "1648 NW Chipman Road, Lee's Summit, MO 64081",
            )
            == []
        )
        assert len(compiled_sql) == 2
        for sql in compiled_sql:
            upper = sql.upper()
            assert "LIMIT 200" in upper
            assert "LIKE" in upper or "ILIKE" in upper


# ─── 4. Report Resolvers Caching, Off-Thread & Error Logging ───────


def test_report_resolvers_cache_metro_and_log_exceptions(caplog):
    cache.clear()
    report_cache.bump_tenant_report_cache(None)

    start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=dt_tz.utc)
    end_dt = datetime(2026, 11, 30, 0, 0, tzinfo=dt_tz.utc)
    fake_payload = {
        "metros": ["Austin"],
        "weeks": [
            {
                "iso_year": 2026,
                "iso_week": 45,
                "week_start": date(2026, 11, 2),
                "cells": {
                    "Austin": {
                        "event_count": 2,
                        "recap_count": 2,
                        "consumers_reached": 200,
                        "samples_distributed": 120,
                        "products_sold": 30,
                        "total_engagements": 150,
                    }
                },
            }
        ],
    }

    with patch(
        "recaps.report_types.tenant_metro_breakdown", return_value=fake_payload
    ) as spy_metro:
        m1 = report_types._build_metro_breakdown(42, start_dt, end_dt, None)
        m2 = report_types._build_metro_breakdown(42, start_dt, end_dt, None)
    assert spy_metro.call_count == 1
    assert m1.metros == ["Austin"]
    assert m2.metros == ["Austin"]

    # Verify _run_report_offthread passes thread_sensitive=False on PostgreSQL.
    seen_ts: list[bool] = []

    def _spy_s2a(fn, *, thread_sensitive=True):
        seen_ts.append(thread_sensitive)

        async def _call(*args, **kwargs):
            return fn(*args, **kwargs)

        return _call

    with (
        patch.object(report_types, "connection", SimpleNamespace(vendor="postgresql", in_atomic_block=False)),
        patch.object(report_types, "fresh_db_connection", side_effect=lambda f: f),
        patch.object(report_types, "sync_to_async", side_effect=_spy_s2a),
    ):
        assert asyncio.run(report_types._run_report_offthread(lambda: "ok")) == "ok"
    assert seen_ts == [False]

    # Verify silent except blocks now emit logger.exception on failure.
    q = report_types.CampaignReportQueries()
    with (
        patch.object(
            report_types._CampaignReportService,
            "resolve_target_tenant_id",
            return_value=42,
        ),
        patch.object(
            report_types,
            "_run_report_offthread",
            side_effect=RuntimeError("synthetic breakdown boom"),
        ),
        caplog.at_level("ERROR", logger="recaps.report_types"),
    ):
        res_ab = asyncio.run(q.tenant_activation_breakdown(MagicMock(), "42"))
        res_ph = asyncio.run(q.tenant_program_health(MagicMock(), "42"))
        res_mb = asyncio.run(
            q.tenant_metro_breakdown(MagicMock(), "42", "2026-11-01", "2026-11-30")
        )
    assert res_ab.by_type == []
    assert res_ph.scheduled == 0
    assert res_mb.metros == []
    assert "tenant_activation_breakdown failed" in caplog.text
    assert "tenant_program_health failed" in caplog.text
    assert "tenant_metro_breakdown failed" in caplog.text


def test_checkin_preload_custom_fields_query_compiles():
    from recaps import models as rmodels

    qs = rmodels.CustomField.objects.select_related(
        "custom_field_type", "recap_section"
    ).filter(custom_recap_template_id=123)
    sql, params = qs.query.get_compiler("default").as_sql()
    assert "recaps_customfield" in sql.lower()
    assert 123 in params


# ─── 5. PostgreSQL CI Integration Tests ────────────────────────────


@pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="ArrayField migrations run on PostgreSQL CI shard suite",
)
@pytest.mark.django_db(transaction=True)
def test_pg_list_sessions_and_store_matches_end_to_end():
    from brand_chat.models import BrandChatTurn
    from events.models import Request, RequestStatus, RequestType, Retailer
    from tenants.models import Role, Tenant, User

    role, _ = Role.objects.get_or_create(slug="client", defaults={"name": "Client"})
    user = User.objects.create_user(
        username="worker3-pg@example.com",
        email="worker3-pg@example.com",
        password="pw",
        role=role,
    )
    tenant = Tenant.objects.create(
        name="Worker3 PG Brand", request_url_name="worker3-pg-brand", created_by=user
    )

    c1 = uuid.uuid4()
    c2 = uuid.uuid4()
    t1 = BrandChatTurn.objects.create(
        tenant=tenant, user=user, conversation=c1, question="First question"
    )
    BrandChatTurn.objects.create(
        tenant=tenant, user=user, conversation=c1, question="Follow up"
    )
    t2 = BrandChatTurn.objects.create(
        tenant=tenant, user=user, conversation=c2, question="Newer thread"
    )
    now = timezone.now()
    BrandChatTurn.objects.filter(id=t1.id).update(created_at=now - timedelta(hours=2))
    BrandChatTurn.objects.filter(id=t2.id).update(created_at=now + timedelta(minutes=5))

    sessions = brand_chat_service.list_sessions(user.pk, tenant.id, limit=15)
    assert [s["conversation_id"] for s in sessions] == [str(c2), str(c1)]
    assert sessions[0]["title"] == "Newer thread"
    assert sessions[0]["turn_count"] == 1
    assert sessions[1]["title"] == "First question"
    assert sessions[1]["turn_count"] == 2

    ret = Retailer.objects.create(
        tenant=tenant,
        name="Whole Foods Market",
        address="525 N Lamar Blvd, Austin, TX 78703",
        is_national=True,
        created_by=user,
    )
    rt = RequestType.objects.create(tenant=tenant, name="Demo", created_by=user)
    st = RequestStatus.objects.create(
        tenant=tenant, name="Approved", slug="approved", created_by=user
    )
    Request.objects.create(
        tenant=tenant,
        name="WF Lamar",
        address="525 N Lamar Blvd, Austin, TX 78703",
        retailer=ret,
        request_type=rt,
        status=st,
        created_by=user,
    )

    opts = checkin_web.checkin_store_options(tenant, limit=200)
    assert len(opts) == 1
    assert "525 N Lamar" in opts[0]["address"]

    matches = checkin_web.suggest_store_matches(
        tenant, "Whole Foods Lamar", "525 N Lamar Blvd, Austin, TX 78703"
    )
    assert matches and matches[0]["uuid"] == str(ret.uuid)
