"""Unit & SQL-compilation tests for Wave 49 Track 2 Ask Spark quality telemetry."""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.db import OperationalError
from django.test import RequestFactory

from utils import ai_telemetry, ai_telemetry_views


def _mock_turn_qs(agg_result: dict, role_rows: list[dict]):
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.aggregate.return_value = agg_result
    qs.values.return_value = qs
    qs.annotate.return_value = role_rows
    return qs


def _mock_gap_qs(role_rows: list[dict], top_rows: list[dict]):
    qs = MagicMock()
    qs.filter.return_value = qs
    role_qs = MagicMock()
    role_qs.annotate.return_value = role_rows
    qs.values.return_value = role_qs
    order_qs = MagicMock()
    vals_qs = MagicMock()
    vals_qs.__getitem__.return_value = top_rows
    order_qs.values.return_value = vals_qs
    qs.order_by.return_value = order_qs
    return qs


def test_orm_queries_compile_cleanly_on_default_backend():
    now = dt.datetime(2026, 12, 21, 18, 0, tzinfo=dt.timezone.utc)
    cutoff = now - dt.timedelta(days=7)

    turn_sql, turn_params = (
        ai_telemetry_views._ask_spark_turn_role_qs(cutoff, now)
        .query.get_compiler("default")
        .as_sql()
    )
    assert "brand_chat_brandchatturn" in turn_sql.lower()
    assert "not_grounded" in turn_params

    gap_sql, gap_params = (
        ai_telemetry_views._ask_spark_feedback_gap_qs(cutoff, now)
        .query.get_compiler("default")
        .as_sql()
    )
    assert "brand_chat_sparkhelpgap" in gap_sql.lower()
    assert "not_helpful" in gap_params
    assert "feedback" in gap_params


def test_empty_rollup_returns_safe_zeros():
    cache.clear()
    now = dt.datetime(2026, 12, 21, 18, 0, tzinfo=dt.timezone.utc)
    empty_turn_qs = _mock_turn_qs(
        {
            "turns_total": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "unsupported_turns": 0,
        },
        [],
    )
    empty_gap_qs = _mock_gap_qs([], [])

    # Even if cache holds chat_tools tokens, zero turns/prompt must keep rollup zeroed.
    cache.set(
        ai_telemetry._hour_key(now),
        {
            "by_feature": {
                "chat_tools": {"cached_tokens": 500, "reasoning_tokens": 120}
            },
            "reasoning_tokens": 9000,
        },
        timeout=300,
    )

    with (
        patch("brand_chat.models.BrandChatTurn.objects", empty_turn_qs),
        patch(
            "utils.ai_telemetry_views._ask_spark_feedback_gap_qs",
            return_value=empty_gap_qs,
        ),
    ):
        rollup = ai_telemetry_views.build_ask_spark_quality_rollup(days=7, now=now)

    assert rollup == {
        "windowDays": 7,
        "turnsTotal": 0,
        "promptTokens": 0,
        "cachedTokens": 0,
        "completionTokens": 0,
        "reasoningTokens": 0,
        "cacheHitPct": 0.0,
        "avgReasoningTokens": 0.0,
        "tokensRecorded": False,
        "thumbsUp": None,
        "thumbsDown": 0,
        "unsupportedTurns": 0,
        "topThumbsDownClusters": [],
        "byRole": {
            "admin": {
                "turnsTotal": 0,
                "promptTokens": 0,
                "completionTokens": 0,
                "unsupportedTurns": 0,
                "thumbsDown": 0,
            },
            "client": {
                "turnsTotal": 0,
                "promptTokens": 0,
                "completionTokens": 0,
                "unsupportedTurns": 0,
                "thumbsDown": 0,
            },
        },
    }


def test_rollup_metrics_clusters_pii_redaction_and_by_role():
    cache.clear()
    now = dt.datetime(2026, 12, 21, 18, 0, tzinfo=dt.timezone.utc)

    turn_qs = _mock_turn_qs(
        {
            "turns_total": 4,
            "prompt_tokens": 1000,
            "completion_tokens": 250,
            "unsupported_turns": 1,
        },
        [
            {
                "user__is_staff": True,
                "user__is_superuser": False,
                "user__is_active": True,
                "user__role__slug": "spark-admin",
                "user__email": "ops@igniteproductions.co",
                "user__status__verified": True,
                "turns_total": 1,
                "prompt_tokens": 600,
                "completion_tokens": 150,
                "unsupported_turns": 0,
            },
            {
                "user__is_staff": False,
                "user__is_superuser": False,
                "user__is_active": True,
                "user__role__slug": "client",
                "user__email": "buyer@acme.example",
                "user__status__verified": True,
                "turns_total": 2,
                "prompt_tokens": 300,
                "completion_tokens": 70,
                "unsupported_turns": 1,
            },
            # Unverified ignite-domain account must NOT be misclassified as admin.
            {
                "user__is_staff": False,
                "user__is_superuser": False,
                "user__is_active": True,
                "user__role__slug": "client",
                "user__email": "lookalike@igniteproductions.co",
                "user__status__verified": False,
                "turns_total": 1,
                "prompt_tokens": 100,
                "completion_tokens": 30,
                "unsupported_turns": 0,
            },
        ],
    )

    # Seed Ask Spark feature buckets + unrelated feature & top-level reasoning tokens.
    cache.set(
        ai_telemetry._hour_key(now),
        {
            "reasoning_tokens": 50000,
            "by_feature": {
                "chat_tools": {"cached_tokens": 350, "reasoning_tokens": 80},
                "responses_stream": {"cached_tokens": 150, "reasoning_tokens": 20},
                "report_brief": {"cached_tokens": 9999, "reasoning_tokens": 9999},
            },
        },
        timeout=300,
    )

    # Two PII-bearing questions that normalize to the same cluster + 9 distinct extras
    # (10 clusters total -> must cap output at 8).
    long_pii_tail = ("Store shelf check " * 7) + "contact secret@brand.example now"
    gap_rows = [
        {
            "question": "How do I export recaps? Email alice@brand.com or call (415) 555-0199",
            "asked_count": 2,
            "last_asked_at": now - dt.timedelta(hours=3),
        },
        {
            "question": "how do i export recaps email bob@other.com or call 212-555-0144?",
            "asked_count": 1,
            "last_asked_at": now - dt.timedelta(hours=1),
        },
        {
            "question": long_pii_tail,
            "asked_count": 5,
            "last_asked_at": now - dt.timedelta(hours=2),
        },
    ] + [
        {
            "question": f"Unique issue topic number {idx}",
            "asked_count": 1,
            "last_asked_at": now - dt.timedelta(minutes=idx * 5),
        }
        for idx in range(1, 9)
    ]

    gap_qs = _mock_gap_qs(
        [
            {"caller_role": "client", "total": 12},
            {"caller_role": "admin", "total": 4},
        ],
        gap_rows,
    )

    with (
        patch("brand_chat.models.BrandChatTurn.objects", turn_qs),
        patch(
            "utils.ai_telemetry_views._ask_spark_turn_role_qs",
            return_value=turn_qs.annotate.return_value,
        ),
        patch(
            "utils.ai_telemetry_views._ask_spark_feedback_gap_qs",
            return_value=gap_qs,
        ),
    ):
        rollup = ai_telemetry_views.build_ask_spark_quality_rollup(days=7, now=now)

    assert rollup["windowDays"] == 7
    assert rollup["turnsTotal"] == 4
    assert rollup["promptTokens"] == 1000
    assert rollup["cachedTokens"] == 500
    assert rollup["completionTokens"] == 250
    assert rollup["reasoningTokens"] == 100
    assert rollup["cacheHitPct"] == 50.0
    assert rollup["avgReasoningTokens"] == 25.0
    assert rollup["tokensRecorded"] is True
    assert rollup["thumbsUp"] is None
    assert rollup["thumbsDown"] == 16
    assert rollup["unsupportedTurns"] == 1

    clusters = rollup["topThumbsDownClusters"]
    assert len(clusters) == 8
    assert clusters[0]["count"] == 5
    assert "secret@brand.example" not in clusters[0]["topic"]
    assert len(clusters[0]["topic"]) <= 120

    assert clusters[1]["count"] == 3
    assert "alice@brand.com" not in clusters[1]["topic"]
    assert "bob@other.com" not in clusters[1]["topic"]
    assert "415" not in clusters[1]["topic"]
    assert "212" not in clusters[1]["topic"]
    assert "[email removed]" in clusters[1]["topic"]
    assert "[phone removed]" in clusters[1]["topic"]
    assert clusters[1]["lastSeen"].startswith("2026-12-21T17:00:00")

    assert rollup["byRole"] == {
        "admin": {
            "turnsTotal": 1,
            "promptTokens": 600,
            "completionTokens": 150,
            "unsupportedTurns": 0,
            "thumbsDown": 4,
        },
        "client": {
            "turnsTotal": 3,
            "promptTokens": 400,
            "completionTokens": 100,
            "unsupportedTurns": 1,
            "thumbsDown": 12,
        },
    }


def test_rollup_clamps_cached_tokens_and_days_bounds():
    cache.clear()
    now = dt.datetime(2026, 12, 21, 18, 0, tzinfo=dt.timezone.utc)
    cache.set(
        ai_telemetry._hour_key(now),
        {"by_feature": {"anthropic_stream": {"cached_tokens": 5000}}},
        timeout=300,
    )
    turn_qs = _mock_turn_qs(
        {
            "turns_total": 1,
            "prompt_tokens": 200,
            "completion_tokens": 40,
            "unsupported_turns": 0,
        },
        [],
    )
    with (
        patch("brand_chat.models.BrandChatTurn.objects", turn_qs),
        patch(
            "utils.ai_telemetry_views._ask_spark_turn_role_qs",
            return_value=[],
        ),
        patch(
            "utils.ai_telemetry_views._ask_spark_feedback_gap_qs",
            return_value=_mock_gap_qs([], []),
        ),
    ):
        rollup = ai_telemetry_views.build_ask_spark_quality_rollup(days=999, now=now)

    assert rollup["windowDays"] == 90
    assert rollup["cachedTokens"] == 200
    assert rollup["cacheHitPct"] == 100.0
    assert rollup["reasoningTokens"] == 0
    assert rollup["avgReasoningTokens"] == 0.0


def test_admin_ai_telemetry_view_gates_and_includes_chat_quality():
    rf = RequestFactory()
    view = cast(Any, ai_telemetry_views.admin_ai_telemetry_view)
    fake_user = SimpleNamespace(pk=1, is_authenticated=True, is_active=True)

    # 1. Unauthenticated -> 401
    with patch("utils.ai_telemetry_views._authenticated_user", return_value=None):
        resp_401 = view(rf.get("/api/admin/ai-telemetry?hours=168"))
    assert resp_401.status_code == 401
    assert "chatQuality" not in json.loads(resp_401.content)

    # 2. Non-admin -> 403
    with (
        patch("utils.ai_telemetry_views._authenticated_user", return_value=fake_user),
        patch("utils.ai_telemetry_views.user_grants_ignite_admin", return_value=False),
    ):
        resp_403 = view(rf.get("/api/admin/ai-telemetry?hours=168"))
    assert resp_403.status_code == 403
    assert "chatQuality" not in json.loads(resp_403.content)

    # 3. Admin -> 200 preserving telemetry keys + additive chatQuality
    expected_quality = ai_telemetry_views._empty_chat_quality_rollup(7)
    expected_quality["turnsTotal"] = 5
    fake_snapshot = {"windowHours": 168, "calls": 12, "windowSpendUsd": 0.42}
    with (
        patch("utils.ai_telemetry_views._authenticated_user", return_value=fake_user),
        patch("utils.ai_telemetry_views.user_grants_ignite_admin", return_value=True),
        patch(
            "utils.ai_telemetry_views.get_ai_telemetry_snapshot",
            return_value=fake_snapshot,
        ),
        patch(
            "utils.ai_telemetry_views.build_ask_spark_quality_rollup",
            return_value=expected_quality,
        ) as mock_rollup,
    ):
        resp_200 = view(rf.get("/api/admin/ai-telemetry?hours=168"))
    assert resp_200.status_code == 200
    assert resp_200["Cache-Control"] == "private, no-store"
    body = json.loads(resp_200.content)
    assert body["ok"] is True
    assert body["telemetry"] == fake_snapshot
    assert body["chatQuality"] == expected_quality
    mock_rollup.assert_called_once_with(days=7)

    # 4. DB failure inside rollup -> still 200 with safe empty defaults
    with (
        patch("utils.ai_telemetry_views._authenticated_user", return_value=fake_user),
        patch("utils.ai_telemetry_views.user_grants_ignite_admin", return_value=True),
        patch(
            "utils.ai_telemetry_views.get_ai_telemetry_snapshot",
            return_value=fake_snapshot,
        ),
        patch(
            "brand_chat.models.BrandChatTurn.objects.filter",
            side_effect=OperationalError("db down"),
        ),
        patch(
            "utils.ai_telemetry_views._ask_spark_feedback_gap_qs",
            side_effect=OperationalError("db down"),
        ),
    ):
        resp_degraded = view(rf.get("/api/admin/ai-telemetry?hours=24"))
    assert resp_degraded.status_code == 200
    degraded_body = json.loads(resp_degraded.content)
    assert degraded_body["ok"] is True
    assert degraded_body["telemetry"] == fake_snapshot
    assert degraded_body["chatQuality"] == ai_telemetry_views._empty_chat_quality_rollup(1)
