"""Wave 23 backend unit & SQL-compilation tests (runs locally under SQLite and on Postgres CI)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.test import RequestFactory

from brand_chat.service import _scope_context_note
from brand_chat.views import brand_chat_stream
from events import admin_payloads
from recaps import models as rm
from tenants.schema import QueryClients, QuerySpark


def test_done_30d_sql_includes_walkups_today_and_unarchived():
    captured_sql: list[str] = []
    real_recap_filter = rm.Recap.objects.filter
    real_custom_filter = rm.CustomRecap.objects.filter

    def _capture_qs(qs):
        orig_filter = qs.filter

        def _wrapped_filter(*args, **kwargs):
            return _capture_qs(orig_filter(*args, **kwargs))

        qs.filter = _wrapped_filter  # type: ignore[method-assign]

        def _count():
            captured_sql.append(str(qs.query))
            return 3

        qs.count = _count  # type: ignore[method-assign]
        return qs

    fake_qs = MagicMock()
    fake_qs.values.return_value = [11, 22]
    fake_qs.aggregate.return_value = {
        "tracker": 2,
        "approvals": 1,
        "approvals_sla_breach": 0,
        "upcoming": 1,
    }
    now = datetime(2026, 12, 13, 18, 0, tzinfo=dt_timezone.utc)

    with (
        patch.object(
            admin_payloads,
            "missing_recap_events_queryset",
            return_value=MagicMock(count=MagicMock(return_value=0)),
        ),
        patch.object(
            rm.Recap.objects,
            "filter",
            side_effect=lambda *a, **kw: _capture_qs(real_recap_filter(*a, **kw)),
        ),
        patch.object(
            rm.CustomRecap.objects,
            "filter",
            side_effect=lambda *a, **kw: _capture_qs(real_custom_filter(*a, **kw)),
        ),
    ):
        data = admin_payloads.compute_sidebar_request_counts(
            fake_qs, now=now, tenant_id=42
        )

    assert data.done_30d == 6
    assert len(captured_sql) == 2
    for sql in captured_sql:
        low = sql.lower()
        assert "archived_at" in low and "is null" in low
        assert "tenant_id" in low and "42" in low
        assert "request_id" in low and "deleted_at" in low
        assert "<=" in low


def test_tenant_resolver_falls_back_to_uuid_when_passed_in_id():
    target_uuid = str(uuid.uuid4())
    fake_tenant = SimpleNamespace(id=7, uuid=target_uuid, name="Motions Xpress")

    class _FakeQS:
        def __init__(self):
            self.seen_kwargs = None
            self.filtered_kwargs = None

        def filter(self, **kwargs):
            self.filtered_kwargs = kwargs
            return self

        async def aget(self, **kwargs):
            self.seen_kwargs = kwargs
            return fake_tenant

    qs_spark = _FakeQS()
    qs_clients = _FakeQS()
    info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(pk=1)))
    )

    with patch(
        "tenants.schema._scoped_single_tenant_queryset",
        new=AsyncMock(return_value=qs_spark),
    ):
        result_spark = asyncio.run(QuerySpark().tenant(info=info, id=target_uuid))

    with patch(
        "tenants.schema._scoped_single_tenant_queryset",
        new=AsyncMock(return_value=qs_clients),
    ):
        result_clients = asyncio.run(QueryClients().tenant(info=info, id=target_uuid))

    assert result_spark is fake_tenant
    assert qs_spark.seen_kwargs == {"uuid": target_uuid}
    assert result_clients is fake_tenant
    assert qs_clients.filtered_kwargs == {"uuid": target_uuid}


def test_scope_context_note_includes_reporting_window_and_validates_dates():
    note = _scope_context_note(
        ["TX", "CA"],
        ["Total Wine"],
        None,
        reporting_period="90d",
        start_date="2026-09-15",
        end_date="2026-12-13",
    )
    assert "States=TX, CA" in note
    assert "Chains=Total Wine" in note
    assert "ReportingWindow=90d (2026-09-15..2026-12-13)" in note
    assert "default tool date arguments" in note

    bad_note = _scope_context_note(
        None,
        None,
        None,
        reporting_period="ytd",
        start_date="not-a-date",
        end_date="2026-99-99",
    )
    assert "ReportingWindow=ytd" in bad_note
    assert "not-a-date" not in bad_note

    assert _scope_context_note(None, None, None) == ""


@pytest.mark.asyncio
async def test_brand_chat_stream_forwards_reporting_window_kwargs():
    rf = RequestFactory()
    body = json.dumps(
        {
            "tenantId": "1",
            "question": "How did we perform?",
            "reportingPeriod": "90d",
            "startDate": "2026-09-15",
            "endDate": "2026-12-13",
        }
    ).encode("utf-8")
    req = rf.post(
        "/api/v615204/brand-chat/stream",
        data=body,
        content_type="application/json",
    )
    fake_user = SimpleNamespace(pk=1, is_authenticated=True)
    fake_tenant = SimpleNamespace(id=1, name="Test Brand")
    captured: dict[str, object] = {}

    def fake_ask_stream(user, tenant, question, conversation_id, **kwargs):
        captured.update(kwargs)
        yield ("done", {"ok": True, "reason": None})

    with (
        patch("brand_chat.views._check_rate_limit", return_value=None),
        patch("brand_chat.views._check_legal_acceptance_blocked", return_value=False),
        patch("brand_chat.views._authenticated_user", return_value=fake_user),
        patch("brand_chat.views._resolve_ops_and_tenant", return_value=(False, fake_tenant)),
        patch("brand_chat.views.service.ask_stream", side_effect=fake_ask_stream),
    ):
        resp = await brand_chat_stream(req)
        assert resp.status_code == 200
        if hasattr(resp.streaming_content, "__aiter__"):
            chunks = [chunk async for chunk in resp.streaming_content]
        else:
            chunks = list(resp.streaming_content)
        assert chunks

    assert captured["reporting_period"] == "90d"
    assert captured["start_date"] == "2026-09-15"
    assert captured["end_date"] == "2026-12-13"
