"""Unit & URL tests for utils.admin_ops_views (auth gating, roster normalization, SQL compile)."""

from __future__ import annotations

import asyncio
from typing import Any

import django
from django.db.models import Count
from django.test import RequestFactory
from django.urls import resolve

from photo_library.models import RecapPhotoTag
from utils.admin_ops_views import (
    admin_field_markets_view,
    admin_system_ops_summary_view,
    admin_workspace_preview_view,
    normalize_market_roster,
)


def test_admin_ops_urls_resolve_cleanly():
    django.setup()
    assert resolve("/api/admin/ops/workspace-preview").url_name == "admin-ops-workspace-preview"
    assert resolve("/api/admin/ops/field-markets").url_name == "admin-ops-field-markets"
    assert resolve("/api/admin/ops/system-ops-summary").url_name == "admin-ops-system-summary"


def test_admin_ops_views_fail_closed_unauthenticated(monkeypatch):
    rf = RequestFactory()
    monkeypatch.setattr("utils.admin_ops_views._authenticated_user", lambda _req: None)

    views: tuple[tuple[Any, str, str], ...] = (
        (admin_workspace_preview_view, "post", "/api/admin/ops/workspace-preview"),
        (admin_field_markets_view, "get", "/api/admin/ops/field-markets?tenantId=1"),
        (admin_system_ops_summary_view, "get", "/api/admin/ops/system-ops-summary"),
    )
    for view, method, path in views:
        req = getattr(rf, method)(path)
        resp = asyncio.run(view(req))
        assert resp.status_code == 401
        assert "no-store" in resp["Cache-Control"]


def test_normalize_market_roster_handles_strings_dicts_and_dupes():
    rows = normalize_market_roster(
        [
            "Midwest",
            {"label": "Midwest", "managerName": "Duplicate"},
            {
                "key": "pacific_nw",
                "label": "Pacific NW",
                "managerName": "Alex Rivera",
                "managerEmail": "alex@example.com",
                "managerPhone": "503-555-0100",
            },
            {"label": ""},
            None,
        ]
    )
    assert rows == [
        {
            "key": "midwest",
            "label": "Midwest",
            "managerName": "",
            "managerEmail": "",
            "managerPhone": "",
        },
        {
            "key": "pacific-nw",
            "label": "Pacific NW",
            "managerName": "Alex Rivera",
            "managerEmail": "alex@example.com",
            "managerPhone": "503-555-0100",
        },
    ]


def test_photo_library_health_queries_compile_cleanly():
    qs1 = RecapPhotoTag.objects.values("status").annotate(count=Count("pk"))
    sql1, _ = qs1.query.get_compiler("default").as_sql()
    assert "GROUP BY" in sql1.upper()

    qs2 = (
        RecapPhotoTag.objects.filter(
            status__in=[RecapPhotoTag.STATUS_EXCLUDED, RecapPhotoTag.STATUS_UNREADABLE]
        )
        .values("status", "excluded_reason")
        .annotate(count=Count("pk"))
        .order_by("-count", "status", "excluded_reason")[:10]
    )
    sql2, _ = qs2.query.get_compiler("default").as_sql()
    assert "GROUP BY" in sql2.upper()
