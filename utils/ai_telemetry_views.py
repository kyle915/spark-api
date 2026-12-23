"""Admin-only REST endpoints for Spark AI spend rollups & live provider diagnostics.

Mounted at:
* ``GET  /api/admin/ai-telemetry?hours=24|168|720`` — rolling spend/cache telemetry.
* ``POST /api/admin/ai-telemetry/requeue-receipts`` — receipts that used up their
  tries while OpenAI was failing. Only lists them, unless ``{"apply": true}``.
* ``POST /api/admin/ai-telemetry/ping`` — live 1-token smoke test against OpenAI
  (frontier reasoning + fast tiers) and Anthropic Claude (when configured) so
  Ignite admins can verify live credentials, model access, and billing from
  ``/settings`` without SSH or Cloud Run log diving.

Strictly gated to Ignite platform admins (:func:`user_grants_ignite_admin`).
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import logging
import re
import time
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from tenants.brand_kit_studio import _authenticated_user
from utils import ai_text, anthropic_text
from utils.ai_telemetry import (
    _hour_key,
    get_ai_telemetry_snapshot,
    read_saved_detail,
    record_ai_usage,
)
from utils.graphql.permissions import user_grants_ignite_admin

logger = logging.getLogger(__name__)

_PING_TIMEOUT_SECONDS = 15.0
_MAX_QUALITY_DAYS = 90
_MAX_CACHE_SCAN_HOURS = 31 * 24
_CACHE_CHUNK_HOURS = 168
_MAX_FEEDBACK_SCAN_ROWS = 200
_MAX_THUMBS_DOWN_CLUSTERS = 8
_MAX_CLUSTER_TOPIC_CHARS = 120
# Feature keys emitted exclusively by Ask Spark (brand_chat.service -> ai_text / anthropic_text).
_ASK_SPARK_FEATURE_KEYS = (
    "chat_tools",
    "responses_stream",
    "anthropic_stream",
    "brand_chat",
    "ask_spark",
)


def _empty_role_bucket() -> dict[str, int]:
    return {
        "turnsTotal": 0,
        "promptTokens": 0,
        "completionTokens": 0,
        "unsupportedTurns": 0,
        "thumbsDown": 0,
    }


def _empty_chat_quality_rollup(days: int) -> dict[str, Any]:
    return {
        "windowDays": days,
        "turnsTotal": 0,
        "promptTokens": 0,
        "cachedTokens": 0,
        "completionTokens": 0,
        "reasoningTokens": 0,
        "cacheHitPct": 0.0,
        "avgReasoningTokens": 0.0,
        "tokensRecorded": False,
        # Nothing saves a thumbs up, so this is "not recorded", not 0.
        "thumbsUp": None,
        "thumbsDown": 0,
        "unsupportedTurns": 0,
        "topThumbsDownClusters": [],
        "byRole": {
            "admin": _empty_role_bucket(),
            "client": _empty_role_bucket(),
        },
    }


def _normalize_utc_now(now: dt.datetime | None) -> dt.datetime:
    if now is None:
        return timezone.now().astimezone(dt.timezone.utc)
    if timezone.is_naive(now):
        return timezone.make_aware(now, dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def _sanitize_cluster_text(raw: str) -> str:
    """Collapse whitespace, redact emails/phones with the shared cleaner, then cap."""
    from spark_mcp.privacy import remove_contact_details

    collapsed = " ".join((raw or "").split())
    if not collapsed:
        return ""
    scrubbed = remove_contact_details(collapsed)
    return " ".join(scrubbed.split())[:_MAX_CLUSTER_TOPIC_CHARS].strip()


def _cluster_topic_key(sanitized: str) -> str:
    from brand_chat.help_knowledge import tokenize

    tokens = tokenize(sanitized)
    if tokens:
        return " ".join(tokens[:16])[:_MAX_CLUSTER_TOPIC_CHARS]
    stripped = re.sub(r"[^a-z0-9\[\]\s]+", " ", sanitized.lower())
    return " ".join(stripped.split())[:_MAX_CLUSTER_TOPIC_CHARS]


def _row_is_ignite_admin(row: dict[str, Any]) -> bool:
    from utils.graphql.permissions import (
        UntrustedIgniteEmail,
        _is_admin_access,
        ignite_domain_account_trusted,
        is_ignite_domain_email,
    )

    role_slug = (row.get("user__role__slug") or "").lower() or None
    is_staff = bool(row.get("user__is_staff"))
    is_superuser = bool(row.get("user__is_superuser"))
    is_active = bool(row.get("user__is_active"))
    email = (row.get("user__email") or "").lower()
    verified = bool(row.get("user__status__verified"))
    if is_ignite_domain_email(email) and not ignite_domain_account_trusted(
        role_slug=role_slug,
        is_active=is_active,
        verified=verified,
    ):
        email = UntrustedIgniteEmail(email)
    return _is_admin_access(role_slug, is_staff, is_superuser, email)


def _read_ask_spark_cache_tokens(*, days: int, now: dt.datetime) -> tuple[int, int]:
    """Read Ask Spark-only cached (and optional per-feature reasoning) tokens from cache buckets.

    Fail-open: returns ``(0, 0)`` if cache is empty or unavailable. Never pulls
    platform-wide ``bucket["reasoning_tokens"]`` because non-chat features also use
    reasoning models.
    """
    hours = min(days * 24, _MAX_CACHE_SCAN_HOURS)
    keys = [_hour_key(now - dt.timedelta(hours=offset)) for offset in range(hours)]
    raw_map: dict[str, Any] = {}
    try:
        for start_idx in range(0, len(keys), _CACHE_CHUNK_HOURS):
            chunk = cache.get_many(keys[start_idx : start_idx + _CACHE_CHUNK_HOURS]) or {}
            raw_map.update(chunk)
    except Exception:  # noqa: BLE001 - cache faults must not break telemetry
        return 0, 0

    cached_tokens = 0
    reasoning_tokens = 0
    for key in keys:
        bucket = raw_map.get(key)
        if not isinstance(bucket, dict):
            continue
        by_feature = bucket.get("by_feature")
        if not isinstance(by_feature, dict):
            continue
        for feat in _ASK_SPARK_FEATURE_KEYS:
            row = by_feature.get(feat)
            if not isinstance(row, dict):
                continue
            cached_tokens += max(0, int(row.get("cached_tokens") or 0))
            reasoning_tokens += max(0, int(row.get("reasoning_tokens") or 0))
    return cached_tokens, reasoning_tokens


def _read_ask_spark_saved_tokens(*, days: int, now: dt.datetime) -> dict[str, int] | None:
    """Ask Spark's saved token counts, or ``None`` when none are saved.

    ``turns`` counts from the first saved hour only: turns from before the
    tokens were saved would pull the average down."""
    from brand_chat.models import BrandChatTurn

    rows = [
        row
        for row in read_saved_detail(hours=min(days * 24, _MAX_CACHE_SCAN_HOURS), now=now) or []
        if row["feature"] in _ASK_SPARK_FEATURE_KEYS and row["calls"]
    ]
    if not rows:
        return None
    try:
        since = max(now - dt.timedelta(days=days), min(row["since"] for row in rows))
        turns = BrandChatTurn.objects.filter(created_at__gte=since, created_at__lte=now).count()
    except Exception:  # noqa: BLE001 - fail gracefully so admin telemetry never 500s
        logger.warning("Ask Spark turn count failed", exc_info=True)
        return None
    return {
        "turns": turns,
        **{
            name: sum(row[name] for row in rows)
            for name in ("input_tokens", "cached_tokens", "reasoning_tokens")
        },
    }


def _ask_spark_turn_role_qs(cutoff: dt.datetime, ref_now: dt.datetime):
    from brand_chat.models import BrandChatTurn

    return (
        BrandChatTurn.objects.filter(created_at__gte=cutoff, created_at__lte=ref_now)
        .values(
            "user__is_staff",
            "user__is_superuser",
            "user__is_active",
            "user__role__slug",
            "user__email",
            "user__status__verified",
        )
        .annotate(
            turns_total=Count("id"),
            prompt_tokens=Coalesce(Sum("prompt_tokens"), 0),
            completion_tokens=Coalesce(Sum("completion_tokens"), 0),
            unsupported_turns=Count(
                "id", filter=Q(status=BrandChatTurn.STATUS_NOT_GROUNDED)
            ),
        )
    )


def _ask_spark_feedback_gap_qs(cutoff: dt.datetime, ref_now: dt.datetime):
    from brand_chat.models import SparkHelpGap

    return SparkHelpGap.objects.filter(
        last_asked_at__gte=cutoff,
        last_asked_at__lte=ref_now,
    ).filter(
        Q(reason=SparkHelpGap.REASON_NOT_HELPFUL)
        | Q(source_surface=SparkHelpGap.SURFACE_FEEDBACK)
    )


def _format_last_seen(value: dt.datetime | None) -> str:
    if value is None:
        return ""
    if timezone.is_naive(value):
        value = timezone.make_aware(value, dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat()


def build_ask_spark_quality_rollup(
    days: int = 7, *, now: dt.datetime | None = None
) -> dict[str, Any]:
    """Build a bounded, Ignite-admin-only Ask Spark quality & token rollup.

    Zero-migration data sources:
    * ``BrandChatTurn`` — ``turnsTotal``, ``promptTokens``, ``completionTokens``,
      ``unsupportedTurns`` (``status="not_grounded"``), and ``byRole`` breakdown.
    * ``utils.ai_telemetry`` saved rows for Ask Spark — ``cachedTokens``,
      ``reasoningTokens`` and the two averages, each over the same saved period.
      Falls back to the hourly cache buckets (``by_feature`` scoped strictly to Ask
      Spark feature keys). ``tokensRecorded`` is False when neither has any.
    * ``SparkHelpGap`` feedback rows (``reason="not_helpful"`` or
      ``source_surface="feedback"``) — ``thumbsDown`` and PII-redacted
      ``topThumbsDownClusters``. ``thumbsUp`` is ``None`` because nothing
      saves a thumbs up.
    """
    bounded_days = max(1, min(_MAX_QUALITY_DAYS, int(days or 7)))
    ref_now = _normalize_utc_now(now)
    cutoff = ref_now - dt.timedelta(days=bounded_days)

    result = _empty_chat_quality_rollup(bounded_days)
    by_role: dict[str, dict[str, int]] = result["byRole"]

    turns_total = 0
    prompt_tokens = 0
    completion_tokens = 0
    unsupported_turns = 0

    try:
        from brand_chat.models import BrandChatTurn

        agg = BrandChatTurn.objects.filter(
            created_at__gte=cutoff, created_at__lte=ref_now
        ).aggregate(
            turns_total=Count("id"),
            prompt_tokens=Coalesce(Sum("prompt_tokens"), 0),
            completion_tokens=Coalesce(Sum("completion_tokens"), 0),
            unsupported_turns=Count(
                "id", filter=Q(status=BrandChatTurn.STATUS_NOT_GROUNDED)
            ),
        )
        turns_total = max(0, int(agg.get("turns_total") or 0))
        prompt_tokens = max(0, int(agg.get("prompt_tokens") or 0))
        completion_tokens = max(0, int(agg.get("completion_tokens") or 0))
        unsupported_turns = max(0, int(agg.get("unsupported_turns") or 0))

        if turns_total > 0:
            for row in _ask_spark_turn_role_qs(cutoff, ref_now):
                role_key = "admin" if _row_is_ignite_admin(row) else "client"
                bucket = by_role[role_key]
                bucket["turnsTotal"] += max(0, int(row.get("turns_total") or 0))
                bucket["promptTokens"] += max(0, int(row.get("prompt_tokens") or 0))
                bucket["completionTokens"] += max(
                    0, int(row.get("completion_tokens") or 0)
                )
                bucket["unsupportedTurns"] += max(
                    0, int(row.get("unsupported_turns") or 0)
                )
    except Exception:  # noqa: BLE001 - fail gracefully so admin telemetry never 500s
        logger.warning("build_ask_spark_quality_rollup turn query failed", exc_info=True)

    raw_cached, raw_reasoning = _read_ask_spark_cache_tokens(
        days=bounded_days, now=ref_now
    )
    cached_tokens = min(raw_cached, prompt_tokens) if prompt_tokens > 0 else 0
    reasoning_tokens = raw_reasoning if turns_total > 0 else 0
    cache_hit_pct = (
        round(100.0 * cached_tokens / prompt_tokens, 1) if prompt_tokens > 0 else 0.0
    )
    avg_reasoning_tokens = (
        round(reasoning_tokens / turns_total, 1) if turns_total > 0 else 0.0
    )
    tokens_recorded = bool(cached_tokens or reasoning_tokens)
    saved = _read_ask_spark_saved_tokens(days=bounded_days, now=ref_now) if turns_total else None
    if saved is not None:
        cached_tokens = saved["cached_tokens"]
        reasoning_tokens = saved["reasoning_tokens"]
        tokens_recorded = True
        input_tokens = saved["input_tokens"]
        cache_hit_pct = round(100.0 * cached_tokens / input_tokens, 1) if input_tokens else 0.0
        avg_reasoning_tokens = (
            round(reasoning_tokens / saved["turns"], 1) if saved["turns"] else 0.0
        )

    thumbs_down = 0
    clusters: dict[str, dict[str, Any]] = {}
    try:
        gap_qs = _ask_spark_feedback_gap_qs(cutoff, ref_now)
        for role_row in gap_qs.values("caller_role").annotate(
            total=Coalesce(Sum("asked_count"), 0)
        ):
            cnt = max(0, int(role_row.get("total") or 0))
            thumbs_down += cnt
            role_key = "admin" if role_row.get("caller_role") == "admin" else "client"
            by_role[role_key]["thumbsDown"] += cnt

        top_rows = (
            gap_qs.order_by("-asked_count", "-last_asked_at", "-id").values(
                "question", "asked_count", "last_asked_at"
            )[:_MAX_FEEDBACK_SCAN_ROWS]
        )
        for gap_row in top_rows:
            sanitized = _sanitize_cluster_text(str(gap_row.get("question") or ""))
            if not sanitized:
                continue
            key = _cluster_topic_key(sanitized)
            if not key:
                continue
            cnt = max(0, int(gap_row.get("asked_count") or 0))
            last_seen = gap_row.get("last_asked_at")
            last_seen_ts = (
                last_seen.timestamp() if isinstance(last_seen, dt.datetime) else 0.0
            )
            existing = clusters.get(key)
            if existing is None:
                clusters[key] = {
                    "topic": sanitized,
                    "count": cnt,
                    "lastSeen": _format_last_seen(last_seen),
                    "_ts": last_seen_ts,
                    "_best_row_cnt": cnt,
                }
            else:
                existing["count"] += cnt
                if cnt > existing["_best_row_cnt"] or (
                    cnt == existing["_best_row_cnt"] and last_seen_ts > existing["_ts"]
                ):
                    existing["topic"] = sanitized
                    existing["_best_row_cnt"] = cnt
                if last_seen_ts > existing["_ts"]:
                    existing["_ts"] = last_seen_ts
                    existing["lastSeen"] = _format_last_seen(last_seen)
    except Exception:  # noqa: BLE001 - fail gracefully if feedback query fails
        logger.warning(
            "build_ask_spark_quality_rollup feedback query failed", exc_info=True
        )
        thumbs_down = 0
        clusters = {}
        by_role["admin"]["thumbsDown"] = 0
        by_role["client"]["thumbsDown"] = 0

    ranked_clusters = sorted(
        clusters.values(),
        key=lambda item: (-item["count"], -item["_ts"], item["topic"]),
    )[:_MAX_THUMBS_DOWN_CLUSTERS]
    top_clusters = [
        {"topic": item["topic"], "count": item["count"], "lastSeen": item["lastSeen"]}
        for item in ranked_clusters
    ]

    result.update(
        {
            "turnsTotal": turns_total,
            "promptTokens": prompt_tokens,
            "cachedTokens": cached_tokens,
            "completionTokens": completion_tokens,
            "reasoningTokens": reasoning_tokens,
            "cacheHitPct": cache_hit_pct,
            "avgReasoningTokens": avg_reasoning_tokens,
            "tokensRecorded": tokens_recorded,
            "thumbsDown": thumbs_down,
            "unsupportedTurns": unsupported_turns,
            "topThumbsDownClusters": top_clusters,
            "byRole": by_role,
        }
    )
    return result


def _mask_key(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "••••"
    return f"{clean[:6]}…{clean[-4:]}"


def _probe_openai_model(
    requested_model: str,
    *,
    tier_label: str,
    small: bool,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    key_hint = _mask_key(api_key)
    if not api_key:
        return {
            "provider": "openai",
            "tier": tier_label,
            "configured": False,
            "ok": False,
            "status": "unconfigured",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": "",
            "error": "OPENAI_API_KEY is not set.",
        }

    def _attempt(model_name: str) -> dict[str, Any]:
        effort = ai_text._resolve_model_effort(
            model_name, explicit_effort="none" if small else "low", small=small
        )
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_completion_tokens": 64 if effort == "none" else 512,
            "store": False,
        }
        if effort and ai_text._supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effort
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        t0 = time.perf_counter()
        body = ai_text._post_json(
            ai_text.OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=_PING_TIMEOUT_SECONDS,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = ai_text._extract_usage_details(body)
        resolved = str(body.get("model") or model_name)
        record_ai_usage(
            kind="diagnostic_ping",
            model=model_name,
            input_tokens=usage["prompt_tokens"],
            cached_tokens=usage["cached_tokens"],
            output_tokens=usage["completion_tokens"],
            reasoning_tokens=usage["reasoning_tokens"],
            latency_ms=latency_ms,
        )
        return {
            "provider": "openai",
            "tier": tier_label,
            "configured": True,
            "ok": True,
            "status": "ok",
            "requestedModel": requested_model,
            "resolvedModel": resolved,
            "latencyMs": latency_ms,
            "promptTokens": usage["prompt_tokens"],
            "completionTokens": usage["completion_tokens"],
            "keyHint": key_hint,
            "error": None,
        }

    try:
        return _attempt(requested_model)
    except ai_text.AiUnavailable as primary_exc:
        primary_err = str(primary_exc)
        if (
            fallback_model
            and fallback_model != requested_model
            and getattr(primary_exc, "allow_fallback", True)
        ):
            try:
                fb_res = _attempt(fallback_model)
                fb_res["status"] = "fallback"
                fb_res["error"] = f"{requested_model} unavailable ({primary_err}); fell back to {fallback_model}."
                return fb_res
            except ai_text.AiUnavailable:
                pass
        return {
            "provider": "openai",
            "tier": tier_label,
            "configured": True,
            "ok": False,
            "status": "error",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": key_hint,
            "error": primary_err,
        }


def _probe_anthropic_model(requested_model: str) -> dict[str, Any]:
    api_key = anthropic_text.anthropic_api_key()
    key_hint = _mask_key(api_key)
    if not api_key:
        return {
            "provider": "anthropic",
            "tier": "prose_and_chat",
            "configured": False,
            "ok": False,
            "status": "standby",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": "",
            "error": None,
        }

    headers = {
        "x-api-key": api_key,
        "anthropic-version": (
            getattr(settings, "ANTHROPIC_API_VERSION", anthropic_text.DEFAULT_ANTHROPIC_VERSION)
            or anthropic_text.DEFAULT_ANTHROPIC_VERSION
        ).strip(),
        "Content-Type": "application/json",
    }
    payload = {
        "model": requested_model,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Reply with OK."}],
    }
    t0 = time.perf_counter()
    try:
        body = ai_text._post_json(
            anthropic_text.anthropic_messages_url(),
            payload,
            headers,
            timeout=_PING_TIMEOUT_SECONDS,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = anthropic_text.extract_anthropic_usage(body)
        resolved = str(body.get("model") or requested_model)
        record_ai_usage(
            kind="diagnostic_ping",
            model=requested_model,
            input_tokens=usage["prompt_tokens"],
            cached_tokens=usage["cached_tokens"],
            output_tokens=usage["completion_tokens"],
            latency_ms=latency_ms,
        )
        return {
            "provider": "anthropic",
            "tier": "prose_and_chat",
            "configured": True,
            "ok": True,
            "status": "ok",
            "requestedModel": requested_model,
            "resolvedModel": resolved,
            "latencyMs": latency_ms,
            "promptTokens": usage["prompt_tokens"],
            "completionTokens": usage["completion_tokens"],
            "keyHint": key_hint,
            "error": None,
        }
    except ai_text.AiUnavailable as exc:
        return {
            "provider": "anthropic",
            "tier": "prose_and_chat",
            "configured": True,
            "ok": False,
            "status": "error",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": int((time.perf_counter() - t0) * 1000),
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": key_hint,
            "error": str(exc),
        }


def run_live_ai_diagnostics() -> dict[str, Any]:
    """Run lightweight parallel live probes against OpenAI (frontier + fast) & Claude."""
    reasoning_model = ai_text._reasoning_model()
    fast_model = ai_text._configured_model()
    claude_model = (
        getattr(settings, "ANTHROPIC_MODEL", anthropic_text.DEFAULT_ANTHROPIC_MODEL)
        or anthropic_text.DEFAULT_ANTHROPIC_MODEL
    ).strip()

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_reasoning = pool.submit(
            _probe_openai_model,
            reasoning_model,
            tier_label="frontier_reasoning",
            small=False,
            fallback_model="gpt-6.2-sol",
        )
        f_fast = pool.submit(
            _probe_openai_model,
            fast_model,
            tier_label="fast_extraction",
            small=True,
            fallback_model="gpt-6-luna",
        )
        f_claude = pool.submit(_probe_anthropic_model, claude_model)
        probes = [f_reasoning.result(), f_fast.result(), f_claude.result()]

    return {
        "probes": probes,
        "providers": anthropic_text.provider_routing_summary(),
        "allConfiguredHealthy": all(
            p["ok"] for p in probes if p.get("configured")
        )
        and any(p.get("configured") for p in probes),
    }


def _deny_unless_ignite_admin(request: HttpRequest) -> JsonResponse | None:
    user = _authenticated_user(request)
    if user is None:
        error, message, status = "authentication_required", "Sign in required.", 401
    elif not user_grants_ignite_admin(user):
        error, message, status = "forbidden", "Ignite admin access required.", 403
    else:
        return None
    resp = JsonResponse({"ok": False, "error": error, "message": message}, status=status)
    resp["Cache-Control"] = "no-store"
    return resp


@csrf_exempt
@require_GET
def admin_ai_telemetry_view(request: HttpRequest) -> JsonResponse:
    """Return rolling 24h / 7d / 30d AI spend, cache, and per-feature/model/brand rows."""
    denied = _deny_unless_ignite_admin(request)
    if denied is not None:
        return denied

    raw_hours = (request.GET.get("hours") or "24").strip()
    try:
        hours = int(raw_hours)
    except (TypeError, ValueError):
        hours = 24
    hours = max(1, min(720, hours))

    snapshot = get_ai_telemetry_snapshot(hours=hours)
    chat_quality = build_ask_spark_quality_rollup(days=max(1, (hours + 23) // 24))
    resp = JsonResponse(
        {"ok": True, "telemetry": snapshot, "chatQuality": chat_quality}
    )
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
async def admin_ai_ping_view(request: HttpRequest) -> JsonResponse:
    """Run live OpenAI & Claude 1-token connectivity diagnostics (Ignite admin only)."""
    user = await sync_to_async(_authenticated_user, thread_sensitive=False)(request)
    if user is None:
        resp = JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    is_admin = await sync_to_async(user_grants_ignite_admin, thread_sensitive=False)(user)
    if not is_admin:
        resp = JsonResponse(
            {
                "ok": False,
                "error": "forbidden",
                "message": "Ignite admin access required.",
            },
            status=403,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    diagnostic = await sync_to_async(run_live_ai_diagnostics, thread_sensitive=False)()
    resp = JsonResponse({"ok": True, "diagnostic": diagnostic})
    resp["Cache-Control"] = "private, no-store"
    return resp


@csrf_exempt
@require_POST
def admin_requeue_receipts_view(request: HttpRequest) -> JsonResponse:
    """List receipts that used up their tries on failed AI calls, or put them
    back in line with ``{"apply": true}`` (Ignite admin only)."""
    denied = _deny_unless_ignite_admin(request)
    if denied is not None:
        return denied
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = {}
    apply = isinstance(body, dict) and body.get("apply") is True

    from recaps.receipt_reader import requeue_failed_receipts

    report = requeue_failed_receipts(apply=apply)
    if apply:
        logger.info("receipts put back in line from the AI card: %s", report["requeued"])
    resp = JsonResponse({"ok": True, "receipts": report})
    resp["Cache-Control"] = "private, no-store"
    return resp
