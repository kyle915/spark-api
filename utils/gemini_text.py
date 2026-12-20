"""Optional Google Gemini REST client for Spark batch-vision and long-context lanes.

Zero new dependencies: reuses :mod:`utils.ai_text`'s connection-pooled HTTP
session and retry/backoff engine (:func:`utils.ai_text._post_json`), never
installs a Google SDK, and keeps telemetry strictly separated from
:mod:`utils.ai_telemetry` so promotional Gemini credits never trip
``OPENAI_DAILY_SPEND_CAP_USD``.

Design rules:

* **Env-keyed and opt-in (default OFF).** ``settings.GEMINI_API_KEY`` defaults
  to ``""``, ``AI_BATCH_VISION_PROVIDER`` defaults to ``"openai"``, and
  ``AI_LONG_CONTEXT_PROVIDER`` defaults to ``"openai"``. OpenAI stays primary
  everywhere unless explicitly opted in.
* **Never leak credentials.** ``x-goog-api-key`` is attached strictly in
  :func:`gemini_headers` (never in URL query strings, logs, or exceptions).
* **Separate fail-open telemetry.** Hourly usage/error/fallback buckets live
  under ``ai:gemini:v1:h:<YYYYMMDDHH>`` with ``provider="gemini"`` and never
  write to ``abuse_usagebucket`` or OpenAI's daily spend cap.
* **Transparent auto-fallback.** Rate limits (429), 5xx errors, empty replies,
  invalid JSON, and schema mismatches invoke ``fallback_fn`` automatically
  when supplied.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any, TypeVar

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_MODEL_PRO = "gemini-2.5-pro"

_TELEMETRY_PREFIX = "ai:gemini:v1:h:"
_BUCKET_TTL_SECONDS = 31 * 86400

# Conservative USD per 1M token pricing estimates (input, cached_input, output).
_GEMINI_PRICING_PER_M: dict[str, tuple[float, float, float]] = {
    "gemini-2.5-flash": (0.30, 0.075, 2.50),
    "gemini-2.5-pro": (1.25, 0.3125, 10.00),
    "gemini-2.0-flash": (0.10, 0.025, 0.40),
}
_DEFAULT_GEMINI_PRICING = (0.30, 0.075, 2.50)

_T = TypeVar("_T")


def gemini_api_key() -> str:
    return (getattr(settings, "GEMINI_API_KEY", "") or "").strip()


def gemini_configured() -> bool:
    return bool(gemini_api_key())


def gemini_model_name(*, pro: bool = False) -> str:
    if pro:
        return (
            getattr(settings, "GEMINI_MODEL_PRO", DEFAULT_GEMINI_MODEL_PRO)
            or DEFAULT_GEMINI_MODEL_PRO
        ).strip()
    return (
        getattr(settings, "GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        or DEFAULT_GEMINI_MODEL
    ).strip()


def gemini_generate_url(model: str) -> str:
    base = (
        getattr(settings, "GEMINI_API_BASE_URL", DEFAULT_GEMINI_BASE_URL)
        or DEFAULT_GEMINI_BASE_URL
    ).strip()
    clean_model = (model or DEFAULT_GEMINI_MODEL).strip().lstrip("/")
    if clean_model.startswith("models/"):
        clean_model = clean_model[len("models/") :]
    return f"{base.rstrip('/')}/models/{clean_model}:generateContent"


def _provider_pref(setting_name: str) -> str:
    raw = str(getattr(settings, setting_name, "openai") or "openai").strip().lower()
    if raw in ("gemini", "google"):
        return "gemini"
    if raw == "auto":
        return "auto"
    return "openai"


def should_use_gemini_for_batch_vision() -> bool:
    """True when batch vision callers should try Gemini before OpenAI."""
    if not gemini_configured():
        return False
    return _provider_pref("AI_BATCH_VISION_PROVIDER") in ("gemini", "auto")


def should_use_gemini_for_long_context() -> bool:
    """True when long-context synthesis callers should try Gemini first."""
    if not gemini_configured():
        return False
    return _provider_pref("AI_LONG_CONTEXT_PROVIDER") in ("gemini", "auto")


def _hour_key(when: dt.datetime | None = None) -> str:
    now = when or timezone.now()
    utc = now.astimezone(dt.timezone.utc)
    return f"{_TELEMETRY_PREFIX}{utc.strftime('%Y%m%d%H')}"


def _empty_gemini_bucket() -> dict[str, Any]:
    return {
        "provider": "gemini",
        "calls": 0,
        "errors": 0,
        "fallbacks": 0,
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "spend_usd": 0.0,
        "latency_ms": 0,
        "by_kind": {},
        "by_model": {},
    }


def estimate_gemini_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
) -> float:
    m = (model or "").strip().lower()
    in_p, cached_p, out_p = _DEFAULT_GEMINI_PRICING
    for prefix, rates in _GEMINI_PRICING_PER_M.items():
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
    return round(usd, 6)


def extract_gemini_usage(body: dict | None) -> dict[str, int]:
    """Normalize Gemini ``usageMetadata`` into standard token counters."""
    meta = body.get("usageMetadata") if isinstance(body, dict) else None
    if not isinstance(meta, dict):
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
        }
    return {
        "prompt_tokens": int(meta.get("promptTokenCount") or 0),
        "completion_tokens": int(meta.get("candidatesTokenCount") or 0),
        "cached_tokens": int(meta.get("cachedContentTokenCount") or 0),
        "reasoning_tokens": int(meta.get("thoughtsTokenCount") or 0),
    }


def record_gemini_usage(
    *,
    kind: str,
    model: str,
    usage: dict[str, int] | None = None,
    latency_ms: int = 0,
    error: bool = False,
    fallback: bool = False,
) -> float:
    """Record Gemini telemetry in its own fail-open hourly cache bucket.

    Never writes to :mod:`utils.ai_telemetry` or ``abuse_usagebucket`` so
    promotional Gemini credits never count toward ``OPENAI_DAILY_SPEND_CAP_USD``.
    """
    details = usage or {}
    in_tok = int(details.get("prompt_tokens") or 0)
    cached_tok = int(details.get("cached_tokens") or 0)
    out_tok = int(details.get("completion_tokens") or 0)
    reasoning_tok = int(details.get("reasoning_tokens") or 0)
    usd = (
        0.0
        if (error or fallback) and in_tok == 0 and out_tok == 0
        else estimate_gemini_cost_usd(
            model,
            input_tokens=in_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
        )
    )
    try:
        key = _hour_key()
        bucket = cache.get(key)
        if not isinstance(bucket, dict):
            bucket = _empty_gemini_bucket()
        bucket["provider"] = "gemini"
        if not error and not fallback:
            bucket["calls"] = int(bucket.get("calls", 0)) + 1
        if error:
            bucket["errors"] = int(bucket.get("errors", 0)) + 1
        if fallback:
            bucket["fallbacks"] = int(bucket.get("fallbacks", 0)) + 1
        bucket["input_tokens"] = int(bucket.get("input_tokens", 0)) + in_tok
        bucket["cached_tokens"] = int(bucket.get("cached_tokens", 0)) + cached_tok
        bucket["output_tokens"] = int(bucket.get("output_tokens", 0)) + out_tok
        bucket["reasoning_tokens"] = int(bucket.get("reasoning_tokens", 0)) + reasoning_tok
        bucket["spend_usd"] = round(float(bucket.get("spend_usd", 0.0)) + usd, 6)
        bucket["latency_ms"] = int(bucket.get("latency_ms", 0)) + max(0, int(latency_ms or 0))

        for map_key, dim_name in (("by_kind", kind or "unknown"), ("by_model", model or "unknown")):
            dim_map = bucket.setdefault(map_key, {})
            row = dim_map.setdefault(
                str(dim_name)[:64],
                {
                    "provider": "gemini",
                    "calls": 0,
                    "errors": 0,
                    "fallbacks": 0,
                    "spend_usd": 0.0,
                },
            )
            if not error and not fallback:
                row["calls"] = int(row.get("calls", 0)) + 1
            if error:
                row["errors"] = int(row.get("errors", 0)) + 1
            if fallback:
                row["fallbacks"] = int(row.get("fallbacks", 0)) + 1
            row["spend_usd"] = round(float(row.get("spend_usd", 0.0)) + usd, 6)

        cache.set(key, bucket, timeout=_BUCKET_TTL_SECONDS)
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("gemini telemetry record skipped", exc_info=True)
    return usd


def get_gemini_telemetry_snapshot(*, hours: int = 24) -> dict[str, Any]:
    """Read-only rolling snapshot of isolated Gemini credit-lane telemetry."""
    hours = max(1, min(720, int(hours or 24)))
    now = timezone.now().astimezone(dt.timezone.utc)
    keys = [_hour_key(now - dt.timedelta(hours=offset)) for offset in range(hours)]
    raw_map: dict[str, Any] = {}
    try:
        for start_idx in range(0, len(keys), 168):
            chunk = cache.get_many(keys[start_idx : start_idx + 168]) or {}
            raw_map.update(chunk)
    except Exception:  # noqa: BLE001
        raw_map = {}

    total = _empty_gemini_bucket()
    rolling_24h_spend = 0.0
    for offset, key in enumerate(keys):
        b = raw_map.get(key)
        if not isinstance(b, dict):
            continue
        for field in (
            "calls",
            "errors",
            "fallbacks",
            "input_tokens",
            "cached_tokens",
            "output_tokens",
            "reasoning_tokens",
            "latency_ms",
        ):
            total[field] += int(b.get(field, 0))
        spend = float(b.get("spend_usd", 0.0))
        total["spend_usd"] = round(total["spend_usd"] + spend, 6)
        if offset < 24:
            rolling_24h_spend = round(rolling_24h_spend + spend, 6)

    credit_cap = float(getattr(settings, "AI_GEMINI_DAILY_CREDIT_USD", 0.0) or 0.0)
    window_spend = round(float(total["spend_usd"]), 4)
    daily_spend = window_spend if hours == 24 else round(rolling_24h_spend, 4)
    return {
        "provider": "gemini",
        "windowHours": hours,
        "calls": total["calls"],
        "errors": total["errors"],
        "fallbacks": total["fallbacks"],
        "inputTokens": total["input_tokens"],
        "cachedTokens": total["cached_tokens"],
        "outputTokens": total["output_tokens"],
        "reasoningTokens": total["reasoning_tokens"],
        "windowSpendUsd": window_spend,
        "dailySpendUsd": daily_spend,
        "dailyCreditUsd": credit_cap,
        "creditExhausted": credit_cap > 0 and daily_spend >= credit_cap,
    }


def _gemini_credit_exhausted() -> bool:
    cap = float(getattr(settings, "AI_GEMINI_DAILY_CREDIT_USD", 0.0) or 0.0)
    if cap <= 0:
        return False
    try:
        snap = get_gemini_telemetry_snapshot(hours=24)
        return bool(snap.get("creditExhausted"))
    except Exception:  # noqa: BLE001 — fail open
        return False


def gemini_headers() -> dict[str, str]:
    """Build Gemini REST headers (key stays in header, never in URL)."""
    from utils import ai_text

    key = gemini_api_key()
    if not key:
        raise ai_text.AiUnavailable(
            "Gemini is not configured (set GEMINI_API_KEY).",
            allow_fallback=False,
        )
    if _gemini_credit_exhausted():
        raise ai_text.AiUnavailable(
            "Daily Gemini credit budget reached.",
            allow_fallback=True,
        )
    return {
        "x-goog-api-key": key,
        "Content-Type": "application/json",
    }


def _sanitize_schema_for_gemini(schema: Any) -> Any:
    """Convert OpenAI strict JSON Schema quirks into Gemini ``responseSchema`` shape."""
    if isinstance(schema, list):
        return [_sanitize_schema_for_gemini(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    out: dict[str, Any] = {}
    nullable = False
    for key, val in schema.items():
        if key in ("additionalProperties", "strict", "$schema"):
            continue
        if key == "type" and isinstance(val, list):
            non_null = [t for t in val if t != "null"]
            if "null" in val:
                nullable = True
            if len(non_null) == 1:
                out["type"] = non_null[0]
            elif non_null:
                out["type"] = non_null[0]
            continue
        out[key] = _sanitize_schema_for_gemini(val)
    if nullable:
        out["nullable"] = True
    return out


def _matches_required_schema(payload: dict[str, Any], schema: dict[str, Any] | None) -> bool:
    """Lightweight top-level required-key & type sanity check."""
    if not isinstance(payload, dict):
        return False
    if not isinstance(schema, dict):
        return True
    required = schema.get("required") or []
    props = schema.get("properties") or {}
    for key in required:
        if key not in payload:
            return False
        val = payload[key]
        prop_spec = props.get(key) if isinstance(props, dict) else None
        if isinstance(prop_spec, dict):
            expected = prop_spec.get("type")
            types = expected if isinstance(expected, list) else ([expected] if expected else [])
            if types:
                if val is None:
                    if "null" not in types and not prop_spec.get("nullable"):
                        return False
                elif "string" in types and not isinstance(val, str):
                    if not (set(types) - {"string", "null"}):
                        return False
                elif "array" in types and not isinstance(val, list):
                    if not (set(types) - {"array", "null"}):
                        return False
                elif "object" in types and not isinstance(val, dict):
                    if not (set(types) - {"object", "null"}):
                        return False
                elif "boolean" in types and not isinstance(val, bool):
                    if not (set(types) - {"boolean", "null"}):
                        return False
                elif ("number" in types or "integer" in types) and (
                    isinstance(val, bool) or not isinstance(val, (int, float))
                ):
                    if not (set(types) - {"number", "integer", "null"}):
                        return False
    return True


def _extract_gemini_text(body: dict[str, Any]) -> str:
    candidates = body.get("candidates") if isinstance(body, dict) else None
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts") or []
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
            texts.append(part["text"])
    return "".join(texts).strip()


def _build_payload(
    system: str,
    user: str,
    *,
    max_tokens: int,
    images: Sequence[tuple[bytes, str]] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [{"text": (user or "").strip() or "Respond."}]
    for raw_bytes, mime_type in images or ():
        if not raw_bytes:
            continue
        parts.append(
            {
                "inlineData": {
                    "mimeType": (mime_type or "image/jpeg").strip(),
                    "data": base64.b64encode(raw_bytes).decode("ascii"),
                }
            }
        )
    gen_cfg: dict[str, Any] = {"maxOutputTokens": max(128, int(max_tokens))}
    if response_schema is not None:
        gen_cfg["responseMimeType"] = "application/json"
        gen_cfg["responseSchema"] = _sanitize_schema_for_gemini(response_schema)
    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_cfg,
    }
    clean_sys = (system or "").strip()
    if clean_sys:
        payload["systemInstruction"] = {"parts": [{"text": clean_sys}]}
    return payload


def _call_with_fallback(
    *,
    kind: str,
    model: str,
    run: Callable[[], _T],
    fallback_fn: Callable[[], _T] | None,
) -> _T:
    from utils import ai_text

    try:
        return run()
    except ai_text.AiUnavailable as exc:
        if fallback_fn is not None:
            logger.warning(
                "Gemini %s failed (%s); falling back to primary provider",
                kind,
                exc,
            )
            record_gemini_usage(kind=kind, model=model, fallback=True)
            return fallback_fn()
        record_gemini_usage(kind=kind, model=model, error=True)
        raise


def gemini_generate_text(
    system: str,
    user: str,
    *,
    max_tokens: int = 1024,
    pro: bool = False,
    timeout: float | None = None,
    images: Sequence[tuple[bytes, str]] | None = None,
    fallback_fn: Callable[[], str] | None = None,
) -> str:
    """Generate plain text via Gemini REST using ``ai_text``'s pooled HTTP session."""
    from utils import ai_text

    model = gemini_model_name(pro=pro)
    req_timeout = timeout or ai_text.DEFAULT_TIMEOUT_SECONDS

    def _run() -> str:
        headers = gemini_headers()
        payload = _build_payload(
            system,
            user,
            max_tokens=max_tokens,
            images=images,
        )
        t0 = time.perf_counter()
        body = ai_text._post_json(
            gemini_generate_url(model), payload, headers, timeout=req_timeout
        )
        usage = extract_gemini_usage(body)
        text = _extract_gemini_text(body)
        if not text:
            raise ai_text.AiUnavailable("Gemini returned an empty response.")
        record_gemini_usage(
            kind="text",
            model=model,
            usage=usage,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        return text

    return _call_with_fallback(
        kind="text",
        model=model,
        run=_run,
        fallback_fn=fallback_fn,
    )


def gemini_generate_json(
    system: str,
    user: str,
    *,
    schema: dict[str, Any],
    max_tokens: int = 2000,
    pro: bool = False,
    timeout: float | None = None,
    images: Sequence[tuple[bytes, str]] | None = None,
    fallback_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate a schema-checked JSON object via Gemini REST with auto-fallback."""
    from utils import ai_text

    model = gemini_model_name(pro=pro)
    req_timeout = timeout or ai_text.DEFAULT_TIMEOUT_SECONDS

    def _run() -> dict[str, Any]:
        headers = gemini_headers()
        payload = _build_payload(
            system,
            user,
            max_tokens=max_tokens,
            images=images,
            response_schema=schema,
        )
        t0 = time.perf_counter()
        body = ai_text._post_json(
            gemini_generate_url(model), payload, headers, timeout=req_timeout
        )
        usage = extract_gemini_usage(body)
        raw_text = _extract_gemini_text(body)
        if not raw_text:
            raise ai_text.AiUnavailable("Gemini returned an empty JSON response.")
        try:
            parsed = json.loads(raw_text)
        except ValueError as exc:
            raise ai_text.AiUnavailable("Gemini returned invalid JSON.") from exc
        if not isinstance(parsed, dict) or not _matches_required_schema(parsed, schema):
            raise ai_text.AiUnavailable(
                "Gemini JSON response did not match required schema."
            )
        record_gemini_usage(
            kind="json",
            model=model,
            usage=usage,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        return parsed

    return _call_with_fallback(
        kind="json",
        model=model,
        run=_run,
        fallback_fn=fallback_fn,
    )
