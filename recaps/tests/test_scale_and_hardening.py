"""Pure-Python & request-factory tests for Cloud Tasks offloading, rate-limit
parity, buyer inquiry limiter kwargs, and schema drift guardrails.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest import mock

from django.test import RequestFactory

from events.checkin_views import _over_limit
from tasks.views import generate_thumbs_view, sheets_mirror_request_view
from utils import sheets_mirror, thumb_views
from utils.abuse.limiter import RateLimitResult


def test_schedule_request_sheet_mirror_enqueues_cloud_task_on_commit(monkeypatch):
    committed: list = []
    monkeypatch.setattr("django.db.transaction.on_commit", lambda fn: committed.append(fn))
    monkeypatch.setattr("utils.cloud_tasks._is_enabled", lambda: True)
    enqueued: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "utils.cloud_tasks.enqueue_or_background",
        lambda path, payload, fallback: enqueued.append((path, payload)),
    )

    fake_req = SimpleNamespace(
        id=42,
        tenant=SimpleNamespace(linked_sheet_url="https://docs.google.com/spreadsheets/d/abc123/edit"),
    )
    ok = sheets_mirror.schedule_request_sheet_mirror(fake_req)
    assert ok is True
    assert len(committed) == 1
    assert enqueued == []  # deferred until DB commit
    committed[0]()
    assert enqueued == [("/api/tasks/sheets-mirror-request", {"request_id": 42})]


def test_schedule_request_sheet_mirror_skips_when_no_sheet_url(monkeypatch):
    monkeypatch.setattr("utils.cloud_tasks._is_enabled", lambda: True)
    fake_req = SimpleNamespace(id=99, tenant=SimpleNamespace(linked_sheet_url=""))
    assert sheets_mirror.schedule_request_sheet_mirror(fake_req) is False


def test_sheets_mirror_task_endpoint_requires_secret_and_dispatches(settings, monkeypatch):
    settings.CLOUD_TASKS_SECRET = "s3cr3t-tasks-token"
    rf = RequestFactory()

    # Missing / wrong secret → 403
    bad_req = rf.post(
        "/api/tasks/sheets-mirror-request",
        data=json.dumps({"request_id": 7}),
        content_type="application/json",
    )
    assert asyncio.run(sheets_mirror_request_view(bad_req)).status_code == 403

    called: list[int] = []
    monkeypatch.setattr(
        "utils.sheets_mirror.mirror_request_by_id",
        lambda rid: called.append(rid) or True,
    )
    good_req = rf.post(
        "/api/tasks/sheets-mirror-request",
        data=json.dumps({"request_id": 7}),
        content_type="application/json",
        HTTP_X_TASKS_SECRET="s3cr3t-tasks-token",
    )
    resp = asyncio.run(sheets_mirror_request_view(good_req))
    assert resp.status_code == 200
    assert json.loads(resp.content)["ok"] is True
    assert called == [7]


def test_thumb_cold_miss_offloads_to_cloud_task_without_pillow(monkeypatch):
    monkeypatch.setattr("utils.cloud_tasks._is_enabled", lambda: True)
    monkeypatch.setattr(thumb_views, "blob_exists", lambda _b: False)

    def fail_download(_b):
        raise AssertionError("live GET must not download original when Cloud Tasks is enabled")

    monkeypatch.setattr(thumb_views, "download_blob_bytes", fail_download)
    enqueued: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "utils.cloud_tasks.enqueue",
        lambda path, payload: enqueued.append((path, payload)) or True,
    )
    from django.core.cache import cache

    cache.clear()
    target = thumb_views.resolve_thumb_blob("recaps/sample-photo.jpg", 400)
    assert target == "recaps/sample-photo.jpg"
    assert enqueued == [
        (
            "/api/tasks/generate-thumbs",
            {"blobs": ["recaps/sample-photo.jpg"], "widths": [400, 800], "prefer_webp": True},
        )
    ]

    # Second concurrent cold miss within 120s is deduplicated (no duplicate Cloud Task).
    target2 = thumb_views.resolve_thumb_blob("recaps/sample-photo.jpg", 800)
    assert target2 == "recaps/sample-photo.jpg"
    assert len(enqueued) == 1


def test_generate_thumbs_task_endpoint_auth_and_batch(settings, monkeypatch):
    settings.CLOUD_TASKS_SECRET = "thumb-secret"
    rf = RequestFactory()

    bad = rf.post(
        "/api/tasks/generate-thumbs",
        data=json.dumps({"blobs": ["recaps/a.jpg"]}),
        content_type="application/json",
        HTTP_X_TASKS_SECRET="wrong",
    )
    assert asyncio.run(generate_thumbs_view(bad)).status_code == 403

    seen: list[tuple[str, tuple[int, ...], bool]] = []
    monkeypatch.setattr(
        thumb_views,
        "ensure_photo_thumbs",
        lambda blob, widths=(400, 800), prefer_webp=True: (
            seen.append((blob, widths, prefer_webp)) or [f"thumbs/w400/{blob}.webp"]
        ),
    )
    ok_req = rf.post(
        "/api/tasks/generate-thumbs",
        data=json.dumps({"blobs": ["recaps/a.jpg", "recaps/a.jpg", "recaps/b.jpg"], "widths": [400, 9999]}),
        content_type="application/json",
        HTTP_X_TASKS_SECRET="thumb-secret",
    )
    ok = asyncio.run(generate_thumbs_view(ok_req))
    assert ok.status_code == 200
    body = json.loads(ok.content)
    assert body["ok"] is True
    assert body["generated"] == 2
    assert seen == [
        ("recaps/a.jpg", (400,), True),
        ("recaps/b.jpg", (400,), True),
    ]


def test_over_limit_routes_through_postgres_abuse_limiter(monkeypatch):
    calls: list[tuple[str, int, int]] = []

    def fake_hit(key: str, limit: int, window_seconds: int):
        calls.append((key, limit, window_seconds))
        allowed = len(calls) <= limit
        return RateLimitResult(
            allowed=allowed,
            count=len(calls),
            limit=limit,
            window_seconds=window_seconds,
            retry_after=0 if allowed else window_seconds,
            key=key,
        )

    monkeypatch.setattr("utils.abuse.limiter.hit", fake_hit)
    assert _over_limit("clock-in-ip", "203.0.113.9", limit=2, window=300) is False
    assert _over_limit("clock-in-ip", "203.0.113.9", limit=2, window=300) is False
    assert _over_limit("clock-in-ip", "203.0.113.9", limit=2, window=300) is True
    assert calls[0] == ("checkin:rl:clock-in-ip:203.0.113.9", 2, 300)


def test_public_inquiry_views_pass_window_seconds_to_hit():
    """Guard against window_s kwarg mismatch on public pitch/program inquiry POSTs."""
    from brand_insights import pitch_views
    from recaps import program_views

    rf = RequestFactory()
    req = rf.post(
        "/api/public/pitch/tok123/inquiry",
        data=json.dumps({"name": "Buyer", "email": "buyer@retailer.com"}),
        content_type="application/json",
    )

    fake_deck = SimpleNamespace(
        title="Whole Foods Deck",
        created_by=SimpleNamespace(email="owner@brand.com"),
        tenant=SimpleNamespace(name="Brand Co", recap_recipient_emails=[]),
    )
    lim_ok = RateLimitResult(
        allowed=True, count=1, limit=10, window_seconds=3600, retry_after=0
    )
    with (
        mock.patch.object(pitch_views, "resolve_public_pitch_deck", return_value=(fake_deck, None, 200)),
        mock.patch.object(pitch_views, "hit", return_value=lim_ok) as pitch_hit,
        mock.patch.object(pitch_views, "send_public_buyer_inquiry", return_value=True),
    ):
        resp = pitch_views.public_pitch_inquiry_view(req, "tok123")
    assert resp.status_code == 200
    assert all("window_seconds" in c.kwargs for c in pitch_hit.call_args_list)

    fake_tenant = SimpleNamespace(
        id=11,
        name="Brand Co",
        program_share_expires_at=None,
        recap_recipient_emails=[],
    )
    from tenants.models import Tenant

    with (
        mock.patch.object(program_views, "verify_program_token", return_value=11),
        mock.patch.object(
            Tenant.objects,
            "filter",
            return_value=SimpleNamespace(first=lambda: fake_tenant),
        ),
        mock.patch("utils.abuse.limiter.hit", return_value=lim_ok) as prog_hit,
        mock.patch("brand_insights.pitch_views.send_public_buyer_inquiry", return_value=True),
    ):
        resp2 = program_views.public_program_inquiry_view(req, "prog-tok")
    assert resp2.status_code == 200
    assert all("window_seconds" in c.kwargs for c in prog_hit.call_args_list)
