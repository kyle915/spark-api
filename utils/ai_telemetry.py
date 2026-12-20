"""Zero-migration OpenAI spend, cache-hit, latency, and fallback telemetry.

Aggregates rolling hourly buckets in Django's cache (Redis in production,
LocMemCache locally) keyed by UTC hour (`ai:tel:v1:h:<YYYYMMDDHH>`), so
every single caller of :mod:`utils.ai_text` — not just Ask Spark — reports
calls, tokens, cached-token ratio, estimated USD spend, flex tier usage,
and model fallbacks onto ``/system-health``.

All operations are strictly fail-open: cache failures never interrupt AI calls.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import logging
from typing import Any, Iterator

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models import F, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

_CACHE_PREFIX = "ai:tel:v1:h:"
_BUCKET_TTL_SECONDS = 31 * 86400  # keep 31 days so 7d & 30d rollups retain full detail
_MAX_DIMENSIONS = 64
# Zero-migration DB mirror inside `abuse_usagebucket` (is_admin=True so abuse
# detection ignores it, user_id=0 with db_constraint=False). `response_bytes`
# (BigIntegerField) stores cumulative micro-USD spend per UTC hour so daily
# cap enforcement survives Cloud Run scale-to-zero restarts cleanly.
_DB_SYNTHETIC_USER_ID = 0
_DB_SPEND_OPERATION = "__ai_spend_micro_usd__"
_DB_UPSERT_PG_SQL = """
INSERT INTO abuse_usagebucket
    (hour, user_id, tenant_id, is_admin, operation, request_count, error_count,
     throttled_count, paged_count, response_bytes, ips, user_agents)
VALUES (%s, %s, NULL, TRUE, %s, 1, 0, 0, 0, %s, '[]'::jsonb, '[]'::jsonb)
ON CONFLICT (hour, user_id, operation) DO UPDATE SET
    request_count = abuse_usagebucket.request_count + 1,
    response_bytes = abuse_usagebucket.response_bytes + EXCLUDED.response_bytes
"""

_CTX_FEATURE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "spark_ai_feature", default=""
)
_CTX_TENANT_ID: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "spark_ai_tenant_id", default=None
)
_CTX_TENANT_NAME: contextvars.ContextVar[str] = contextvars.ContextVar(
    "spark_ai_tenant_name", default=""
)

# Conservative USD per 1M token pricing estimates for telemetry visibility.
# (input, cached_input, output)
_MODEL_PRICING_PER_M: dict[str, tuple[float, float, float]] = {
    "gpt-6.3-astra": (8.00, 0.40, 40.00),
    "gpt-6.2-sol": (2.00, 0.20, 8.00),
    "gpt-6.1-terra": (1.00, 0.10, 4.00),
    "gpt-5": (1.25, 0.125, 10.00),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4o": (2.50, 1.25, 10.00),
    "text-embedding-3-small": (0.02, 0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.13, 0.0),
    "gpt-4o-transcribe": (2.50, 2.50, 10.00),
    "gpt-4o-mini-transcribe": (1.25, 1.25, 5.00),
    "whisper-1": (2.50, 2.50, 0.0),
    "gpt-4o-mini-tts": (0.60, 0.60, 12.00),
    "gpt-image-2.6-sunburst": (8.00, 2.00, 30.00),
    "gpt-image-2.6-flare": (8.00, 2.00, 30.00),
    "gpt-image-1.5": (5.00, 1.25, 40.00),
    "gpt-image-1": (5.00, 1.25, 40.00),
    "gpt-image-1-mini": (2.00, 0.50, 8.00),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
    "claude-sonnet-4-6": (3.00, 0.30, 15.00),
    "claude-haiku-4-5": (1.00, 0.10, 5.00),
    "claude-opus-4": (15.00, 1.50, 75.00),
}
_DEFAULT_PRICING = (1.00, 0.10, 4.00)


@contextlib.contextmanager
def ai_telemetry_context(
    *,
    feature: str | None = None,
    tenant_id: int | None = None,
    tenant_name: str | None = None,
) -> Iterator[None]:
    """Attach feature/tenant attribution to nested :mod:`utils.ai_text` calls."""
    t_feat = _CTX_FEATURE.set(feature) if feature is not None else None
    t_tid = _CTX_TENANT_ID.set(tenant_id) if tenant_id is not None else None
    t_tname = _CTX_TENANT_NAME.set(tenant_name) if tenant_name is not None else None
    try:
        yield
    finally:
        if t_feat is not None:
            _CTX_FEATURE.reset(t_feat)
        if t_tid is not None:
            _CTX_TENANT_ID.reset(t_tid)
        if t_tname is not None:
            _CTX_TENANT_NAME.reset(t_tname)


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    service_tier: str | None = None,
) -> float:
    m = (model or "").strip().lower()
    in_p, cached_p, out_p = _DEFAULT_PRICING
    for prefix, rates in _MODEL_PRICING_PER_M.items():
        if m == prefix or m.startswith(prefix):
            in_p, cached_p, out_p = rates
            break
    in_tok = max(0, int(input_tokens or 0))
    cached_tok = min(in_tok, max(0, int(cached_tokens or 0)))
    uncached_tok = max(0, in_tok - cached_tok)
    out_tok = max(0, int(output_tokens or 0))
    usd = (
        (uncached_tok * in_p) + (cached_tok * cached_p) + (out_tok * out_p)
    ) / 1_000_000.0
    if (service_tier or "").strip().lower() in ("flex", "batch"):
        usd *= 0.5
    return round(usd, 6)


def _hour_dt(when: dt.datetime | None = None) -> dt.datetime:
    now = when or timezone.now()
    return now.astimezone(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)


def _db_access_available() -> bool:
    """Return False when pytest-django blocks DB access in non-DB unit tests."""
    ensure = getattr(connection, "ensure_connection", None)
    return getattr(ensure, "__name__", "") != "_blocking_wrapper"


def _cap_state_cache_key(cap: float) -> str:
    return f"spark:ai_cap_exceeded:v1:{cap:.4f}"


def _maybe_close_worker_db_connections() -> None:
    if connection.vendor == "sqlite" or connection.in_atomic_block:
        return
    try:
        close_old_connections()
    except Exception:  # noqa: BLE001
        pass


def _persist_spend_to_db(usd: float, *, when: dt.datetime | None = None) -> None:
    """Fail-open hourly DB mirror for OpenAI spend in ``abuse_usagebucket``."""
    if usd <= 0 or not _db_access_available():
        return
    micro_usd = max(1, int(round(float(usd) * 1_000_000)))
    hour = _hour_dt(when)
    try:
        _maybe_close_worker_db_connections()
        from utils.abuse.models import UsageBucket

        ctx_mgr = transaction.atomic() if connection.in_atomic_block else contextlib.nullcontext()
        with ctx_mgr:
            if connection.vendor == "postgresql":
                with connection.cursor() as cur:
                    cur.execute(
                        _DB_UPSERT_PG_SQL,
                        [hour, _DB_SYNTHETIC_USER_ID, _DB_SPEND_OPERATION, micro_usd],
                    )
            else:
                updated = UsageBucket.objects.filter(
                    hour=hour,
                    user_id=_DB_SYNTHETIC_USER_ID,
                    operation=_DB_SPEND_OPERATION,
                ).update(
                    request_count=F("request_count") + 1,
                    response_bytes=F("response_bytes") + micro_usd,
                )
                if not updated:
                    try:
                        UsageBucket.objects.create(
                            hour=hour,
                            user_id=_DB_SYNTHETIC_USER_ID,
                            tenant_id=None,
                            is_admin=True,
                            operation=_DB_SPEND_OPERATION,
                            request_count=1,
                            response_bytes=micro_usd,
                            ips=[],
                            user_agents=[],
                        )
                    except IntegrityError:
                        UsageBucket.objects.filter(
                            hour=hour,
                            user_id=_DB_SYNTHETIC_USER_ID,
                            operation=_DB_SPEND_OPERATION,
                        ).update(
                            request_count=F("request_count") + 1,
                            response_bytes=F("response_bytes") + micro_usd,
                        )
    except Exception:  # noqa: BLE001 — spend mirror must never break AI calls
        logger.debug("ai telemetry DB spend mirror write skipped", exc_info=True)


def _read_db_spend_usd(
    *, hours: int = 24, now: dt.datetime | None = None
) -> tuple[float, int]:
    """Fail-open read of rolling ``hours`` spend (USD) & calls from DB mirror."""
    if not _db_access_available():
        return 0.0, 0
    end_hour = _hour_dt(now)
    start_hour = end_hour - dt.timedelta(hours=max(1, int(hours)) - 1)
    try:
        _maybe_close_worker_db_connections()
        from utils.abuse.models import UsageBucket

        agg = UsageBucket.objects.filter(
            user_id=_DB_SYNTHETIC_USER_ID,
            operation=_DB_SPEND_OPERATION,
            hour__gte=start_hour,
            hour__lte=end_hour,
        ).aggregate(micro=Sum("response_bytes"), calls=Sum("request_count"))
        micro = int(agg.get("micro") or 0)
        calls = int(agg.get("calls") or 0)
        return round(micro / 1_000_000.0, 6), calls
    except Exception:  # noqa: BLE001 — fail open when DB is unavailable
        logger.debug("ai telemetry DB spend mirror read skipped", exc_info=True)
        return 0.0, 0


def _hour_key(when: dt.datetime | None = None) -> str:
    now = when or timezone.now()
    utc = now.astimezone(dt.timezone.utc)
    return f"{_CACHE_PREFIX}{utc.strftime('%Y%m%d%H')}"


def _empty_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "errors": 0,
        "fallbacks": 0,
        "flex_calls": 0,
        "flex_fallbacks": 0,
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "spend_usd": 0.0,
        "latency_ms": 0,
        "by_feature": {},
        "by_model": {},
        "by_tenant": {},
    }


def _bump_dim(
    target: dict[str, dict[str, Any]],
    key: str,
    *,
    calls: int = 0,
    errors: int = 0,
    fallbacks: int = 0,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    spend_usd: float = 0.0,
) -> None:
    clean = (key or "unknown").strip()[:64] or "unknown"
    if clean not in target:
        if len(target) >= _MAX_DIMENSIONS:
            clean = "other"
        target.setdefault(
            clean,
            {
                "calls": 0,
                "errors": 0,
                "fallbacks": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "spend_usd": 0.0,
            },
        )
    row = target[clean]
    row["calls"] = int(row.get("calls", 0)) + calls
    row["errors"] = int(row.get("errors", 0)) + errors
    row["fallbacks"] = int(row.get("fallbacks", 0)) + fallbacks
    row["input_tokens"] = int(row.get("input_tokens", 0)) + input_tokens
    row["cached_tokens"] = int(row.get("cached_tokens", 0)) + cached_tokens
    row["output_tokens"] = int(row.get("output_tokens", 0)) + output_tokens
    row["spend_usd"] = round(float(row.get("spend_usd", 0.0)) + spend_usd, 6)


def record_ai_usage(
    *,
    kind: str,
    model: str,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    service_tier: str | None = None,
    latency_ms: int = 0,
    tenant_id: int | None = None,
    tenant_name: str | None = None,
    cost_override_usd: float | None = None,
) -> float:
    """Record one successful AI call in the rolling hourly cache bucket."""
    if cost_override_usd is not None:
        usd = round(max(0.0, float(cost_override_usd)), 6)
    else:
        usd = estimate_cost_usd(
            model,
            input_tokens=input_tokens,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
            service_tier=service_tier,
        )
    feature = (_CTX_FEATURE.get() or kind or "unknown").strip()[:64]
    tid = tenant_id if tenant_id is not None else _CTX_TENANT_ID.get()
    tname = (tenant_name or _CTX_TENANT_NAME.get() or "").strip()
    tenant_key = f"{tid}:{tname}" if tid else (tname or "platform")
    try:
        key = _hour_key()
        bucket = cache.get(key)
        if not isinstance(bucket, dict):
            bucket = _empty_bucket()
        bucket["calls"] = int(bucket.get("calls", 0)) + 1
        if (service_tier or "").strip().lower() == "flex":
            bucket["flex_calls"] = int(bucket.get("flex_calls", 0)) + 1
        bucket["input_tokens"] = int(bucket.get("input_tokens", 0)) + int(input_tokens or 0)
        bucket["cached_tokens"] = int(bucket.get("cached_tokens", 0)) + int(cached_tokens or 0)
        bucket["output_tokens"] = int(bucket.get("output_tokens", 0)) + int(output_tokens or 0)
        bucket["reasoning_tokens"] = int(bucket.get("reasoning_tokens", 0)) + int(
            reasoning_tokens or 0
        )
        bucket["spend_usd"] = round(float(bucket.get("spend_usd", 0.0)) + usd, 6)
        bucket["latency_ms"] = int(bucket.get("latency_ms", 0)) + max(0, int(latency_ms or 0))
        _bump_dim(
            bucket.setdefault("by_feature", {}),
            feature,
            calls=1,
            input_tokens=int(input_tokens or 0),
            cached_tokens=int(cached_tokens or 0),
            output_tokens=int(output_tokens or 0),
            spend_usd=usd,
        )
        _bump_dim(
            bucket.setdefault("by_model", {}),
            model or "unknown",
            calls=1,
            input_tokens=int(input_tokens or 0),
            cached_tokens=int(cached_tokens or 0),
            output_tokens=int(output_tokens or 0),
            spend_usd=usd,
        )
        _bump_dim(
            bucket.setdefault("by_tenant", {}),
            tenant_key,
            calls=1,
            input_tokens=int(input_tokens or 0),
            cached_tokens=int(cached_tokens or 0),
            output_tokens=int(output_tokens or 0),
            spend_usd=usd,
        )
        cache.set(key, bucket, timeout=_BUCKET_TTL_SECONDS)
    except Exception:  # noqa: BLE001 — telemetry must never break AI calls
        logger.debug("ai telemetry record skipped", exc_info=True)
    _persist_spend_to_db(usd)
    try:
        cap = float(getattr(settings, "OPENAI_DAILY_SPEND_CAP_USD", 0.0) or 0.0)
        if cap > 0:
            cache.delete(_cap_state_cache_key(cap))
    except Exception:  # noqa: BLE001
        pass
    return usd


def record_ai_event(
    *,
    kind: str = "openai",
    model: str = "",
    error: bool = False,
    fallback: bool = False,
    flex_fallback: bool = False,
) -> None:
    """Record an error, model fallback, or flex-tier fallback event."""
    feature = (_CTX_FEATURE.get() or kind or "unknown").strip()[:64]
    try:
        key = _hour_key()
        bucket = cache.get(key)
        if not isinstance(bucket, dict):
            bucket = _empty_bucket()
        if error:
            bucket["errors"] = int(bucket.get("errors", 0)) + 1
        if fallback:
            bucket["fallbacks"] = int(bucket.get("fallbacks", 0)) + 1
        if flex_fallback:
            bucket["flex_fallbacks"] = int(bucket.get("flex_fallbacks", 0)) + 1
        if error or fallback:
            _bump_dim(
                bucket.setdefault("by_feature", {}),
                feature,
                errors=1 if error else 0,
                fallbacks=1 if fallback else 0,
            )
            if model:
                _bump_dim(
                    bucket.setdefault("by_model", {}),
                    model,
                    errors=1 if error else 0,
                    fallbacks=1 if fallback else 0,
                )
        cache.set(key, bucket, timeout=_BUCKET_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        logger.debug("ai telemetry event skipped", exc_info=True)


def _merge_dims(
    agg: dict[str, dict[str, Any]], incoming: dict[str, Any] | None
) -> None:
    if not isinstance(incoming, dict):
        return
    for key, val in incoming.items():
        if not isinstance(val, dict):
            continue
        _bump_dim(
            agg,
            str(key),
            calls=int(val.get("calls", 0)),
            errors=int(val.get("errors", 0)),
            fallbacks=int(val.get("fallbacks", 0)),
            input_tokens=int(val.get("input_tokens", 0)),
            cached_tokens=int(val.get("cached_tokens", 0)),
            output_tokens=int(val.get("output_tokens", 0)),
            spend_usd=float(val.get("spend_usd", 0.0)),
        )


def _sorted_rows(dim_map: dict[str, dict[str, Any]], *, limit: int = 12) -> list[dict[str, Any]]:
    rows = []
    for key, val in dim_map.items():
        in_tok = int(val.get("input_tokens", 0))
        cached_tok = int(val.get("cached_tokens", 0))
        hit_pct = round((cached_tok / in_tok) * 100.0, 1) if in_tok > 0 else 0.0
        rows.append(
            {
                "key": key,
                "calls": int(val.get("calls", 0)),
                "errors": int(val.get("errors", 0)),
                "fallbacks": int(val.get("fallbacks", 0)),
                "inputTokens": in_tok,
                "cachedTokens": cached_tok,
                "outputTokens": int(val.get("output_tokens", 0)),
                "cacheHitRatePct": hit_pct,
                "spendUsd": round(float(val.get("spend_usd", 0.0)), 4),
            }
        )
    rows.sort(key=lambda r: (-r["spendUsd"], -r["calls"], r["key"]))
    return rows[:limit]


def get_ai_telemetry_snapshot(*, hours: int = 24) -> dict[str, Any]:
    """Return aggregated OpenAI telemetry over the last ``hours`` (1..720, default 24h)."""
    hours = max(1, min(720, int(hours or 24)))
    now = timezone.now().astimezone(dt.timezone.utc)
    keys = [
        _hour_key(now - dt.timedelta(hours=offset))
        for offset in range(hours)
    ]
    raw_map: dict[str, Any] = {}
    try:
        # Chunk cache.get_many so 720-hour (30d) lookups stay nimble on Redis.
        for start_idx in range(0, len(keys), 168):
            chunk = cache.get_many(keys[start_idx : start_idx + 168]) or {}
            raw_map.update(chunk)
    except Exception:  # noqa: BLE001
        raw_map = {}

    total = _empty_bucket()
    by_feature: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_tenant: dict[str, dict[str, Any]] = {}
    rolling_24h_cache_spend = 0.0

    for offset, key in enumerate(keys):
        b = raw_map.get(key)
        if not isinstance(b, dict):
            continue
        for field in (
            "calls",
            "errors",
            "fallbacks",
            "flex_calls",
            "flex_fallbacks",
            "input_tokens",
            "cached_tokens",
            "output_tokens",
            "reasoning_tokens",
            "latency_ms",
        ):
            total[field] += int(b.get(field, 0))
        bucket_spend = float(b.get("spend_usd", 0.0))
        total["spend_usd"] = round(total["spend_usd"] + bucket_spend, 6)
        if offset < 24:
            rolling_24h_cache_spend = round(rolling_24h_cache_spend + bucket_spend, 6)
        _merge_dims(by_feature, b.get("by_feature"))
        _merge_dims(by_model, b.get("by_model"))
        _merge_dims(by_tenant, b.get("by_tenant"))

    in_tok = total["input_tokens"]
    cache_calls = total["calls"]
    db_spend_usd, db_calls = _read_db_spend_usd(hours=hours, now=now)
    calls = max(cache_calls, db_calls)
    cache_hit_rate_pct = round((total["cached_tokens"] / in_tok) * 100.0, 1) if in_tok > 0 else 0.0
    flex_share_pct = round((total["flex_calls"] / cache_calls) * 100.0, 1) if cache_calls > 0 else 0.0
    avg_latency_ms = round(total["latency_ms"] / cache_calls) if cache_calls > 0 else 0
    daily_cap = float(getattr(settings, "OPENAI_DAILY_SPEND_CAP_USD", 50.0) or 50.0)
    window_spend_usd = round(max(float(total["spend_usd"]), db_spend_usd), 4)
    if hours == 24:
        daily_spend_usd = window_spend_usd
    else:
        db_24h_spend, _ = _read_db_spend_usd(hours=24, now=now)
        daily_spend_usd = round(max(rolling_24h_cache_spend, db_24h_spend), 4)

    try:
        from utils.anthropic_text import provider_routing_summary

        providers_meta = provider_routing_summary()
    except Exception:  # noqa: BLE001
        providers_meta = {}

    return {
        "windowHours": hours,
        "calls": calls,
        "errors": total["errors"],
        "fallbacks": total["fallbacks"],
        "flexCalls": total["flex_calls"],
        "flexFallbacks": total["flex_fallbacks"],
        "flexSharePct": flex_share_pct,
        "inputTokens": in_tok,
        "cachedTokens": total["cached_tokens"],
        "outputTokens": total["output_tokens"],
        "reasoningTokens": total["reasoning_tokens"],
        "cacheHitRatePct": cache_hit_rate_pct,
        "avgLatencyMs": avg_latency_ms,
        "windowSpendUsd": window_spend_usd,
        "dailySpendUsd": daily_spend_usd,
        "dailyCapUsd": daily_cap,
        "capExceeded": daily_cap > 0 and daily_spend_usd >= daily_cap,
        "promptCacheRetention": str(
            getattr(settings, "OPENAI_PROMPT_CACHE_RETENTION", "24h") or ""
        ),
        "storeDisabled": not bool(getattr(settings, "OPENAI_STORE_DEFAULT", False)),
        "providers": providers_meta,
        "byFeature": _sorted_rows(by_feature),
        "byModel": _sorted_rows(by_model),
        "byTenant": _sorted_rows(by_tenant),
    }


def is_daily_spend_cap_exceeded() -> bool:
    """True when rolling 24h estimated spend meets/exceeds ``OPENAI_DAILY_SPEND_CAP_USD``.

    Cached in Django's cache for 20 seconds (invalidated on every ``record_ai_usage``)
    so repeated pre-call checks don't execute 24 Redis bucket reads + a Postgres SUM
    query before every OpenAI HTTP request.
    """
    cap = float(getattr(settings, "OPENAI_DAILY_SPEND_CAP_USD", 0.0) or 0.0)
    if cap <= 0:
        return False
    cap_key = _cap_state_cache_key(cap)
    try:
        cached_val = cache.get(cap_key)
        if isinstance(cached_val, bool):
            return cached_val
    except Exception:  # noqa: BLE001
        pass
    snap = get_ai_telemetry_snapshot(hours=24)
    exceeded = bool(snap.get("capExceeded"))
    try:
        cache.set(cap_key, exceeded, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    return exceeded
