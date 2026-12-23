"""Spark's OpenAI client: plain REST calls, no SDK.

* Writing and sorting: :func:`generate_summary`, :func:`generate_json`.
* Photos and receipts: :func:`generate_vision_json`,
  :func:`generate_multi_vision_json`. Only the configured model reads them.
* Ask Spark: :func:`iter_responses_chat_with_tools` streams the answer and
  :func:`chat_with_tools` is its backup without streaming.
* Voice: :func:`transcribe_audio`, :func:`create_realtime_client_secret`,
  :func:`generate_speech_audio`.

:data:`MODEL_CLOSING_DATES` lists when OpenAI turns each older model off.

Design rules:

* **Env-keyed, never hardcoded.** The API key comes from
  ``settings.OPENAI_API_KEY`` (default ``""``). When it's empty we raise
  :class:`AiUnavailable` *before* making any network call, so the feature
  degrades to a clear "not configured" state instead of a 401.
* **No new dependency.** Uses ``requests`` (already vendored as a
  transitive dependency, present in ``uv.lock``). If it ever stops being
  importable we fall back to the stdlib ``urllib.request`` automatically.
* **Never leak the key or a stack trace.** Every HTTP / parse failure is
  caught and re-raised as :class:`AiUnavailable` with a short,
  human-readable reason. The Authorization header is never echoed back.

The resolver that calls this catches :class:`AiUnavailable` (and any
other ``Exception``) and turns it into ``ok=false`` + ``reason=…`` rather
than letting it bubble out of GraphQL.
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextvars
import datetime as dt
import hashlib
import inspect
import json
import logging
import random
import re
import threading
import time
from collections.abc import Iterator, Sequence
from typing import Callable, TypeVar

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"
OPENAI_FILES_URL = "https://api.openai.com/v1/files"
OPENAI_BATCHES_URL = "https://api.openai.com/v1/batches"
OPENAI_MODERATIONS_URL = "https://api.openai.com/v1/moderations"
OPENAI_AUDIO_SPEECH_URL = "https://api.openai.com/v1/audio/speech"
OPENAI_REALTIME_CLIENT_SECRETS_URL = "https://api.openai.com/v1/realtime/client_secrets"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
DEFAULT_MODERATION_MODEL = "omni-moderation-latest"
DEFAULT_TTS_MODEL = "gpt-4o-mini-tts"
DEFAULT_TTS_VOICE = "coral"
DEFAULT_REALTIME_MODEL = "gpt-realtime-2.1-mini"
_LEGACY_REALTIME_MODEL = "gpt-realtime-mini"

# Generous enough for the model to "think" + return 2–3 short paragraphs,
# tight enough that a hung upstream can't wedge the request loop.
DEFAULT_TIMEOUT_SECONDS = 30.0

# A caller that gives a call less time than this has no time left for a second
# answer. Running out of it says nothing about how OpenAI is doing, so Claude
# does not take over.
_SHORT_TIMEOUT_SECONDS = 5.0

# Fallback for writing and sorting when the configured model is unavailable
# OR refuses a requested feature (e.g. structured outputs). It is OpenAI's
# named replacement for gpt-4o-mini, which stays behind it until it closes.
_FALLBACK_MODEL = "gpt-6-luna"
_LEGACY_FALLBACK_MODEL = "gpt-4o-mini"

# The day OpenAI turns each model off (UTC), from
# https://developers.openai.com/api/docs/deprecations, read 2026-12-21.
# :func:`_open_models` stops using a model on its day, so an old fallback or
# an old name left in an environment setting never reaches a closed model.
MODEL_CLOSING_DATES: dict[str, dt.date] = {
    "gpt-4o-mini-tts": dt.date(2027, 1, 6),
    "tts-1": dt.date(2027, 1, 6),
    "tts-1-hd": dt.date(2027, 1, 6),
    "gpt-4o-mini": dt.date(2027, 1, 14),
    "gpt-4.1": dt.date(2027, 1, 14),
    "gpt-4.1-mini": dt.date(2027, 1, 14),
    "gpt-realtime-mini": dt.date(2027, 1, 20),
    "gpt-4o-transcribe": dt.date(2027, 2, 26),
    "gpt-4o-mini-transcribe": dt.date(2027, 2, 26),
    "whisper-1": dt.date(2027, 2, 26),
}
_DATED_SNAPSHOT_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")

# Transient HTTP errors retried with exponential backoff on the SAME model
# (instead of silently downgrading to the fallback model on transient blips).
# Includes 529 (Anthropic overloaded) for shared transport retry behavior.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504, 529})
_MAX_HTTP_RETRIES = 2
_VALID_VISION_DETAILS = frozenset({"low", "high", "auto"})

# Thread-safe connection-pooled requests.Session shared across OpenAI calls.
_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None
_UNSET = object()
_LAST_EFFECTIVE_TIER: contextvars.ContextVar[object] = contextvars.ContextVar(
    "spark_ai_last_effective_tier", default=_UNSET
)


def _effective_service_tier(
    body: dict | None, requested_tier: str | None
) -> str | None:
    """Resolve the billed service tier after any Flex -> standard fallback."""
    if isinstance(body, dict):
        reported = str(body.get("service_tier") or "").strip().lower()
        if reported:
            return None if reported in ("default", "auto") else reported
    last = _LAST_EFFECTIVE_TIER.get()
    if last is not _UNSET:
        return str(last) if last else None
    return requested_tier

# Reasoning models (the GPT-5 and GPT-6 families) spend part of
# ``max_completion_tokens`` thinking before they write. A small cap, sized
# for the visible answer alone, can be used up before any text comes back,
# which reads as an empty completion and drops the call to the fallback
# model. The cap is a ceiling, not a spend: short answers still cost what
# they use.
_MIN_COMPLETION_TOKENS = 4000

_T = TypeVar("_T")


def _today() -> dt.date:
    """Today in UTC. Its own function so tests can move the date."""
    return timezone.now().date()


def _model_is_closed(model_name: str) -> bool:
    """True from the day OpenAI turns ``model_name`` (or a dated snapshot of
    it, such as ``gpt-4o-mini-2024-07-18``) off."""
    base = _DATED_SNAPSHOT_RE.sub("", (model_name or "").strip().lower())
    closes = MODEL_CLOSING_DATES.get(base)
    return closes is not None and _today() >= closes


def _open_models(names: Sequence[str | None]) -> list[str]:
    """``names`` in order, without blanks, repeats or models that have closed."""
    out: list[str] = []
    for name in names:
        clean = (name or "").strip()
        if clean and clean not in out and not _model_is_closed(clean):
            out.append(clean)
    return out


def _http_session():
    """Return a shared connection-pooled ``requests.Session`` for OpenAI calls."""
    global _HTTP_SESSION
    if _HTTP_SESSION is not None:
        return _HTTP_SESSION
    import requests  # noqa: PLC0415 — present in uv.lock
    from requests.adapters import HTTPAdapter  # noqa: PLC0415

    with _HTTP_SESSION_LOCK:
        if _HTTP_SESSION is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _HTTP_SESSION = sess
        return _HTTP_SESSION


def _completion_cap(max_tokens: int, *, effort: str | None = None) -> int:
    """The completion ceiling to send: never below the reasoning floor unless reasoning is off."""
    if effort == "none":
        return max(int(max_tokens), 256)
    return max(int(max_tokens), _MIN_COMPLETION_TOKENS)


def _supports_reasoning_effort(model_name: str) -> bool:
    """True when the target OpenAI model accepts ``reasoning_effort``."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4"))


def _supports_none_reasoning(model_name: str) -> bool:
    """True when the target reasoning model accepts ``reasoning_effort='none'``."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-6.1-terra", "gpt-6-luna", "gpt-6-sol"))


def _resolve_model_effort(
    model_name: str, *, explicit_effort: str | None, small: bool
) -> str | None:
    """Choose reasoning effort per candidate model (``none`` for fast small jobs where allowed)."""
    if explicit_effort:
        if explicit_effort == "none" and not _supports_none_reasoning(model_name):
            return "low"
        return explicit_effort
    if small:
        return "none" if _supports_none_reasoning(model_name) else "low"
    return None


def _supports_prompt_cache_key(model_name: str) -> bool:
    """True when the target OpenAI model supports ``prompt_cache_key`` routing."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-6", "gpt-5", "gpt-4.1"))


def _resolve_prompt_cache_retention(model_name: str) -> str | None:
    """Return configured extended prompt cache retention (e.g. ``'24h'``) when supported."""
    m = (model_name or "").strip().lower()
    # GPT-6.3 Astra supports 30m default / 12h cache retention (not "24h");
    # omit the parameter so OpenAI applies automatic prompt caching with no 400 retry.
    if m.startswith("gpt-6.3"):
        return None
    retention = str(
        getattr(settings, "OPENAI_PROMPT_CACHE_RETENTION", "24h") or ""
    ).strip().lower()
    if retention not in ("24h", "in_memory"):
        return None
    return retention if _supports_prompt_cache_key(model_name) else None


def _default_store_flag() -> bool:
    """Privacy default for stateless OpenAI calls (False unless explicitly opted in)."""
    return bool(getattr(settings, "OPENAI_STORE_DEFAULT", False))


def _apply_cache_and_privacy(
    payload: dict,
    *,
    model_name: str,
    kind: str,
    system_seed: str,
    prompt_cache_key: str | None = None,
    store: bool | None = None,
) -> None:
    """Attach prompt cache key, 24h retention, and explicit ``store`` privacy flag."""
    if _supports_prompt_cache_key(model_name):
        payload["prompt_cache_key"] = _resolve_prompt_cache_key(
            prompt_cache_key, kind=kind, system_seed=system_seed
        )
        retention = _resolve_prompt_cache_retention(model_name)
        if retention:
            payload["prompt_cache_retention"] = retention
    effective_store = _default_store_flag() if store is None else bool(store)
    if not effective_store:
        payload["store"] = False


def _supports_service_tier(model_name: str) -> bool:
    """True when the target OpenAI model supports ``service_tier='flex'``.

    The GPT-6.2 models don't, so asking them for it only costs a refusal."""
    m = (model_name or "").strip().lower()
    if m.startswith(("gpt-6.2", "gpt-6.3")):
        return False
    return m.startswith(("gpt-6", "gpt-5", "o3", "o4"))


def _resolve_service_tier(service_tier: str | None, model_name: str) -> str | None:
    """Validate and gate ``service_tier`` for ``model_name``."""
    clean = (service_tier or "").strip().lower()
    if not clean:
        return None
    if clean == "flex":
        if not bool(getattr(settings, "OPENAI_FLEX_TIER_ENABLED", True)):
            return None
        return "flex" if _supports_service_tier(model_name) else None
    if clean in ("auto", "default", "priority"):
        return clean
    return None


def _resolve_prompt_cache_key(
    explicit_key: str | None,
    *,
    kind: str,
    system_seed: str,
) -> str:
    """Build a bounded <=64-char ASCII ``prompt_cache_key`` for KV prefix reuse."""
    clean = (explicit_key or "").strip()
    if clean:
        return clean[:64]
    digest = hashlib.sha256((system_seed or "").encode("utf-8")).hexdigest()[:16]
    return f"spark:{kind}:{digest}"[:64]


def _extract_usage_details(body: dict | None) -> dict[str, int]:
    """Extract normalized token telemetry (incl. cached & reasoning tokens)
    from either Chat Completions or Responses API response payloads."""
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
        }
    prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion_tokens = int(
        usage.get("completion_tokens") or usage.get("output_tokens") or 0
    )
    prompt_details = (
        usage.get("prompt_tokens_details")
        or usage.get("input_tokens_details")
        or {}
    )
    completion_details = (
        usage.get("completion_tokens_details")
        or usage.get("output_tokens_details")
        or {}
    )
    cached_tokens = int(
        (prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else 0)
        or 0
    )
    reasoning_tokens = int(
        (
            completion_details.get("reasoning_tokens")
            if isinstance(completion_details, dict)
            else 0
        )
        or 0
    )
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "reasoning_tokens": reasoning_tokens,
    }


def _estimate_usage_details(sent: object, received: str) -> dict[str, int]:
    """Tokens of a paid call whose usage never arrived, at about four
    characters a token, from what was sent and what had come back."""
    size = len(json.dumps(sent, default=str, ensure_ascii=False))
    return {
        "prompt_tokens": size // 4,
        "completion_tokens": len(received) // 4,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
    }


def _log_usage(
    kind: str,
    model_name: str,
    details: dict[str, int],
    *,
    service_tier: str | None = None,
    latency_ms: int = 0,
    cost_override_usd: float | None = None,
) -> None:
    if details["prompt_tokens"] or details["completion_tokens"]:
        logger.debug(
            "openai usage kind=%s model=%s tier=%s in=%s cached=%s out=%s reasoning=%s",
            kind,
            model_name,
            service_tier or "auto",
            details["prompt_tokens"],
            details["cached_tokens"],
            details["completion_tokens"],
            details["reasoning_tokens"],
        )
    try:
        from utils.ai_telemetry import record_ai_usage

        record_ai_usage(
            kind=kind,
            model=model_name,
            input_tokens=details["prompt_tokens"],
            cached_tokens=details["cached_tokens"],
            output_tokens=details["completion_tokens"],
            reasoning_tokens=details["reasoning_tokens"],
            service_tier=service_tier,
            latency_ms=latency_ms,
            cost_override_usd=cost_override_usd,
        )
    except Exception:  # noqa: BLE001
        pass


class AiUnavailable(Exception):
    """Raised when the AI text service is unconfigured or the call fails.

    Carries a short, user-safe message (no key, no stack trace) suitable
    for surfacing straight to the client as a degradation reason.
    ``allow_fallback=False`` marks transient rate-limit / 5xx / timeout /
    auth errors so :func:`_with_model_fallback` does not silently downgrade
    a configured flagship model to :data:`_FALLBACK_MODEL`. ``code`` is the
    provider's own error code or type, when it sent one. ``timed_out`` marks a
    call that ran out of the time the caller gave it.
    """

    def __init__(
        self,
        message: str = "",
        *,
        retryable: bool = False,
        status_code: int | None = None,
        allow_fallback: bool = True,
        code: str = "",
        timed_out: bool = False,
    ):
        super().__init__(message)
        self.timed_out = timed_out
        self.retryable = retryable
        self.status_code = status_code
        self.allow_fallback = allow_fallback
        self.code = (code or "").strip().lower()

    @property
    def kind(self) -> str:
        """Why the call failed, for callers that wait and retry.

        ``quota``: the credits ran out or a billing limit was reached.
        ``outage``: timeout, connection error, 5xx or rate limiting.
        ``cap``: Spark's own daily stop. ``access``: the key was rejected, has
        no access, or the model does not exist. ``refused``: this request was
        turned down (400/404). ``other``: anything else.
        """
        text = str(self).lower()
        if "daily ai spend cap" in text:
            return "cap"
        if (
            self.status_code == 402
            or self.code in _QUOTA_ERROR_CODES
            or any(phrase in text for phrase in _QUOTA_ERROR_PHRASES)
        ):
            return "quota"
        status = self.status_code
        if self.retryable or self.code in _OUTAGE_ERROR_CODES or (
            status is not None and (status in _RETRYABLE_STATUS_CODES or status >= 500)
        ):
            return "outage"
        if status in (401, 403) or self.code in _ACCESS_ERROR_CODES:
            return "access"
        if status in (400, 404, 422) or self.code in _REFUSED_ERROR_CODES:
            return "refused"
        return "other"


# Error codes and types from https://developers.openai.com/api/docs/guides/error-codes.
# The phrases cover a reply with no code (Claude reports empty credits as a 400).
_QUOTA_ERROR_CODES = frozenset(
    {
        "insufficient_quota",
        "billing_error",
        "billing_not_active",
        "billing_hard_limit_reached",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
    }
)
_QUOTA_ERROR_PHRASES = ("exceeded your current quota", "credit balance is too low")
_OUTAGE_ERROR_CODES = frozenset(
    {"rate_limit_exceeded", "slow_down", "server_error", "server_is_overloaded", "overloaded_error"}
)
# Claude calls a missing model "not_found_error".
_ACCESS_ERROR_CODES = frozenset({"invalid_api_key", "model_not_found", "not_found_error"})
_REFUSED_ERROR_CODES = frozenset({"invalid_request_error"})


def _error_code(err: object) -> str:
    """The provider's error code from an ``error`` object. ``type`` stands in
    when there is no code, or when only the type says the credits ran out."""
    if not isinstance(err, dict):
        return ""
    code = str(err.get("code") or "").strip().lower()
    kind = str(err.get("type") or "").strip().lower()
    return kind if kind in _QUOTA_ERROR_CODES or not code else code


def _http_error(
    status_code: int, raw_body: str, *, allow_fallback: bool = True, retryable: bool = False
) -> AiUnavailable:
    """An :class:`AiUnavailable` for an HTTP error reply."""
    try:
        body = json.loads(raw_body) if raw_body else {}
    except (TypeError, ValueError):
        body = {}
    return AiUnavailable(
        _http_error_reason(status_code, raw_body),
        retryable=retryable,
        status_code=status_code,
        allow_fallback=allow_fallback,
        code=_error_code(body.get("error") if isinstance(body, dict) else None),
    )


def _body_error(err: object) -> AiUnavailable:
    """An :class:`AiUnavailable` for an ``error`` inside a 200 reply or stream."""
    message = err.get("message") if isinstance(err, dict) else str(err)
    return AiUnavailable(
        f"AI service error: {message or 'unknown error'}", code=_error_code(err)
    )


def _enforce_daily_spend_cap() -> None:
    """Central AI daily spend circuit breaker.

    Checks :func:`utils.ai_telemetry.is_daily_spend_cap_exceeded` before any
    outbound AI API call. Fails open on DB / cache / telemetry errors (e.g.
    unmigrated in-memory sqlite unit tests) so mocked tests and telemetry
    outages never break callers.
    """
    try:
        from utils.ai_telemetry import is_daily_spend_cap_exceeded

        exceeded = bool(is_daily_spend_cap_exceeded())
    except Exception:  # noqa: BLE001 — fail open when DB/cache unavailable
        logger.debug("daily AI spend cap check skipped (fail-open)", exc_info=True)
        return
    if exceeded:
        logger.warning("Daily AI spend cap exceeded — blocking outbound AI call")
        raise AiUnavailable("Daily AI spend cap exceeded", allow_fallback=False)


def _auth_headers(*, bypass_cap: bool = False) -> dict:
    """Build the OpenAI request headers, raising if the key is unset or the
    daily spend cap is exceeded.

    Centralises the one place the API key is read and the spend cap is
    enforced so every caller shares the exact same :class:`AiUnavailable`
    guard. The Authorization header is built here and never echoed back.
    """
    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if not api_key:
        raise AiUnavailable(
            "OpenAI is not configured (set OPENAI_API_KEY).",
            allow_fallback=False,
        )
    if not bypass_cap:
        _enforce_daily_spend_cap()
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _configured_model() -> str:
    """The configured chat model, defaulting to :data:`_FALLBACK_MODEL`."""
    return (getattr(settings, "OPENAI_MODEL", "") or "").strip() or _FALLBACK_MODEL


def _small_model() -> str:
    """The model for short sorting jobs (is this a store name, which bucket
    is this photo, does this number look wrong). These run many times and
    need no long reasoning, so they use a smaller, cheaper model than the
    one that writes summaries and answers questions."""
    return (
        getattr(settings, "OPENAI_MODEL_SMALL", "") or ""
    ).strip() or _configured_model()


def _reasoning_model() -> str:
    """Higher-reasoning model for Ask Spark, Executive Summaries, and Sales
    Assist drafts. Falls back to :func:`_configured_model` when unset."""
    return (
        getattr(settings, "OPENAI_MODEL_REASONING", "") or ""
    ).strip() or _configured_model()


def _model_candidates(
    *,
    small: bool = False,
    reasoning: bool = False,
    model: str | None = None,
) -> list[str]:
    """Ordered, deduplicated chain of open models for fallback resolution."""
    if reasoning:
        raw = [_reasoning_model(), "gpt-6.2-sol", _configured_model()]
    elif small:
        raw = [_small_model()]
    else:
        raw = [_configured_model()]
    return _open_models([model, *raw, _FALLBACK_MODEL, _LEGACY_FALLBACK_MODEL])


def _record_model_failure(
    model_name: str, *, can_next: bool = False, kind: str = "openai"
) -> None:
    """Count a failed OpenAI call, and email staff when the credits ran out or
    OpenAI does not accept the key or the model.

    Call it inside the ``except`` block: the reason is read from the error."""
    try:
        from utils.ai_telemetry import record_ai_event

        record_ai_event(kind=kind, model=model_name, error=not can_next, fallback=can_next)
    except Exception:  # noqa: BLE001
        pass


def _with_model_fallback(
    ask: Callable[[str], _T],
    *,
    small: bool = False,
    reasoning: bool = False,
    same_model_only: bool = False,
) -> _T:
    """Run ``ask(model)`` down the candidate chain until one succeeds.

    ``same_model_only`` stops after the first model. Photo and receipt
    reading uses it: a refused photo must come back as unread, not as an
    answer from a weaker model that nobody knows was used.

    Transient HTTP errors (429/5xx/timeouts with ``allow_fallback=False``)
    are retried inside :func:`_post_json` on the SAME model and propagated
    immediately if retries are exhausted — they never silently downgrade a
    configured GPT-6 model to :data:`_FALLBACK_MODEL`. Model-unavailability
    errors (e.g. 404 model_not_found, 400 unsupported feature, empty
    completion) walk the chain cleanly.
    """
    candidates = _model_candidates(small=small, reasoning=reasoning)
    if same_model_only:
        candidates = candidates[:1]
    last_exc: AiUnavailable | None = None
    for idx, model_name in enumerate(candidates):
        try:
            return ask(model_name)
        except AiUnavailable as exc:
            last_exc = exc
            can_next = getattr(exc, "allow_fallback", True) and idx < len(candidates) - 1
            _record_model_failure(model_name, can_next=can_next)
            if not can_next:
                raise
    assert last_exc is not None
    raise last_exc


def _post_json_with_tier(
    url: str,
    payload: dict,
    headers: dict,
    *,
    timeout: float,
) -> dict:
    """POST ``payload`` via :func:`_post_json`, transparently stripping
    optional ``service_tier='flex'`` or ``prompt_cache_retention`` if rejected."""
    try:
        body = _post_json(url, payload, headers, timeout=timeout)
        _LAST_EFFECTIVE_TIER.set(payload.get("service_tier"))
        return body
    except AiUnavailable as exc:
        msg = str(exc).lower()
        status = getattr(exc, "status_code", None)
        has_flex = payload.get("service_tier") == "flex"
        has_ret = "prompt_cache_retention" in payload
        strip_flex = has_flex and exc.kind != "quota" and (
            status in (400, 404, 422, 429, 503) or "service_tier" in msg or "flex" in msg
        )
        strip_ret = has_ret and (
            status in (400, 422)
            and ("prompt_cache_retention" in msg or "cache_retention" in msg or "unknown parameter" in msg)
        )
        if strip_flex or strip_ret:
            fallback_payload = dict(payload)
            if strip_flex:
                fallback_payload.pop("service_tier", None)
                logger.info(
                    "openai flex tier rejected/throttled (status=%s); retrying auto tier",
                    status,
                )
                try:
                    from utils.ai_telemetry import record_ai_event

                    record_ai_event(
                        model=str(payload.get("model") or ""),
                        flex_fallback=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
            if strip_ret:
                fallback_payload.pop("prompt_cache_retention", None)
                logger.info(
                    "openai prompt_cache_retention rejected (status=%s); retrying without retention",
                    status,
                )
            body = _post_json(url, fallback_payload, headers, timeout=timeout)
            _LAST_EFFECTIVE_TIER.set(fallback_payload.get("service_tier"))
            return body
        raise


def _chat_messages(system: str, user: str) -> list[dict]:
    """The standard two-message system+user chat payload."""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _record_provider_failover(from_provider: str, to_provider: str, kind: str) -> None:
    logger.warning(
        "AI provider failover %s -> %s (kind=%s)", from_provider, to_provider, kind
    )
    try:
        from utils.ai_telemetry import record_ai_event

        record_ai_event(
            kind=f"failover:{kind}",
            model=f"{from_provider}->{to_provider}",
            fallback=True,
        )
    except Exception:  # noqa: BLE001
        pass


def generate_summary(
    system: str,
    user: str,
    *,
    max_tokens: int = 500,
    small: bool = False,
    reasoning: bool = False,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    bypass_cap: bool = False,
) -> str:
    """Generate a short piece of text from a system + user prompt.

    OpenAI answers first unless ``AI_PROSE_PROVIDER`` is ``"anthropic"``. With
    ``ANTHROPIC_API_KEY`` set and ``AI_CROSS_PROVIDER_FAILOVER`` on, the other
    provider answers when the first one cannot.

    Raises:
        AiUnavailable: If no configured provider succeeds or the daily spend
            cap is exceeded. The message is always safe to show a user.
    """
    from utils import anthropic_text

    def _run_openai() -> str:
        headers = _auth_headers(bypass_cap=bypass_cap)

        def _ask(model_name: str) -> str:
            effort = _resolve_model_effort(
                model_name, explicit_effort=reasoning_effort, small=small
            )
            payload = {
                "model": model_name,
                "messages": _chat_messages(system, user),
                "max_completion_tokens": _completion_cap(max_tokens, effort=effort),
            }
            if effort and _supports_reasoning_effort(model_name):
                payload["reasoning_effort"] = effort
            _apply_cache_and_privacy(
                payload,
                model_name=model_name,
                kind="sum",
                system_seed=system,
                prompt_cache_key=prompt_cache_key,
            )
            tier = _resolve_service_tier(service_tier, model_name)
            if tier:
                payload["service_tier"] = tier
            t0 = time.perf_counter()
            _LAST_EFFECTIVE_TIER.set(_UNSET)
            body = _post_json_with_tier(
                OPENAI_CHAT_COMPLETIONS_URL,
                payload,
                headers,
                timeout=DEFAULT_TIMEOUT_SECONDS,
            )
            _log_usage(
                "summary",
                model_name,
                _extract_usage_details(body),
                service_tier=_effective_service_tier(body, tier),
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )
            return _extract_message_text(body)

        return _with_model_fallback(_ask, small=small, reasoning=reasoning)

    use_claude = anthropic_text.should_use_anthropic_for_prose() or (
        anthropic_text.anthropic_configured() and not anthropic_text.openai_configured()
    )
    if use_claude:
        try:
            return anthropic_text.anthropic_generate_summary(
                system,
                user,
                max_tokens=max_tokens,
                small=small,
                reasoning=reasoning,
                bypass_cap=bypass_cap,
            )
        except AiUnavailable as exc:
            if (
                anthropic_text.is_spend_cap_error(exc)
                or not anthropic_text.cross_provider_failover_enabled()
                or not anthropic_text.openai_configured()
            ):
                raise
            _record_provider_failover("anthropic", "openai", "summary")
            return _run_openai()

    try:
        return _run_openai()
    except AiUnavailable as exc:
        if (
            anthropic_text.is_spend_cap_error(exc)
            or not anthropic_text.cross_provider_failover_enabled()
            or not anthropic_text.anthropic_configured()
        ):
            raise
        _record_provider_failover("openai", "anthropic", "summary")
        return anthropic_text.anthropic_generate_summary(
            system,
            user,
            max_tokens=max_tokens,
            small=small,
            reasoning=reasoning,
            bypass_cap=bypass_cap,
        )


# JSON Schema for the structured Q&A response (OpenAI "structured outputs").
# The model MUST return an object with a text ``answer`` plus an optional
# ``chart`` (null when no visualization is warranted). ``strict`` mode
# requires every object to set ``additionalProperties: false`` and list ALL
# of its properties in ``required`` — nullable fields express "optional" via
# a union type (e.g. ``["object", "null"]``), NOT by omission.
_AI_ANSWER_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "chart"],
    "properties": {
        "answer": {"type": "string"},
        "chart": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["type", "title", "labels", "series"],
            "properties": {
                "type": {"type": "string", "enum": ["bar", "line"]},
                "title": {"type": ["string", "null"]},
                "labels": {"type": "array", "items": {"type": "string"}},
                "series": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["label", "data"],
                        "properties": {
                            "label": {"type": "string"},
                            "data": {
                                "type": "array",
                                "items": {"type": "number"},
                            },
                        },
                    },
                },
            },
        },
    },
}


def generate_structured_answer(
    system: str,
    user: str,
    *,
    max_tokens: int = 8000,
    reasoning: bool = False,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    bypass_cap: bool = False,
) -> tuple[str, dict | None]:
    """Generate a text answer plus an OPTIONAL structured chart spec.

    Asks OpenAI for a JSON object — ``{"answer": str, "chart": object|null}``
    — using **structured outputs** (``response_format`` json_schema, strict),
    so a question best answered by a visualization can come back with a chart
    the frontend renders, while everything else just gets text.

    Args:
        system: The system prompt (must instruct the model on when/how to
            emit a ``chart``; see the answer system prompts in
            ``recaps.report_types``).
        user: The user prompt (the data + the question).
        max_tokens: Cap on the completion length.

    Returns:
        A ``(answer, chart)`` tuple. ``answer`` is the stripped text answer;
        ``chart`` is the parsed chart dict, or ``None`` when the model
        omitted it (or anything about the structured path failed).

    Raises:
        AiUnavailable: ONLY when the service is unconfigured (no
            ``OPENAI_API_KEY``) or the daily AI spend cap is exceeded. Every
            OTHER failure — an HTTP/model error, a model that doesn't support
            ``json_schema``, or unparseable JSON — is swallowed and the call
            FALLS BACK to plain :func:`generate_summary`, returning
            ``(text, None)``. The text answer must always work; the chart is
            a bonus.
    """
    from utils import anthropic_text

    use_claude = anthropic_text.should_use_anthropic_for_prose() or (
        anthropic_text.anthropic_configured() and not anthropic_text.openai_configured()
    )
    if use_claude:
        # Validate Anthropic key + daily spend cap up front before catching errors.
        anthropic_text.anthropic_headers(bypass_cap=bypass_cap)
        try:
            return anthropic_text.anthropic_generate_structured_answer(
                system,
                user,
                max_tokens=max_tokens,
                reasoning=reasoning,
                bypass_cap=bypass_cap,
            )
        except Exception as exc:
            if anthropic_text.is_spend_cap_error(exc):
                raise
            if (
                anthropic_text.cross_provider_failover_enabled()
                and anthropic_text.openai_configured()
            ):
                _record_provider_failover("anthropic", "openai", "structured_answer")
            else:
                fallback_kwargs_claude: dict = {
                    "max_tokens": max_tokens,
                    "reasoning": reasoning,
                    "service_tier": service_tier,
                    "prompt_cache_key": prompt_cache_key,
                }
                if bypass_cap:
                    fallback_kwargs_claude["bypass_cap"] = True
                return (
                    generate_summary(system, user, **fallback_kwargs_claude),
                    None,
                )

    # Read the key and enforce the spend cap up front so an unconfigured /
    # over-cap service raises AiUnavailable *before* we attempt (and then
    # swallow) the structured call — otherwise the fallback would just
    # re-raise the same error.
    headers = _auth_headers(bypass_cap=bypass_cap)

    def _ask(model_name: str) -> tuple[str, dict | None]:
        payload = {
            "model": model_name,
            "messages": _chat_messages(system, user),
            "max_completion_tokens": _completion_cap(max_tokens),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "ai_answer",
                    "strict": True,
                    "schema": _AI_ANSWER_JSON_SCHEMA,
                },
            },
        }
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="ans",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        _log_usage(
            "structured_answer",
            model_name,
            _extract_usage_details(body),
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        content = _extract_message_text(body)
        parsed = json.loads(content)  # JSONDecodeError handled below
        if not isinstance(parsed, dict):
            raise ValueError("structured answer was not a JSON object")
        answer = parsed.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("structured answer missing text")
        chart = parsed.get("chart")
        return answer.strip(), (chart if isinstance(chart, dict) else None)

    try:
        return _with_model_fallback(_ask, reasoning=reasoning)
    except Exception:
        if (
            not use_claude
            and anthropic_text.cross_provider_failover_enabled()
            and anthropic_text.anthropic_configured()
        ):
            _record_provider_failover("openai", "anthropic", "structured_answer")
            try:
                return anthropic_text.anthropic_generate_structured_answer(
                    system,
                    user,
                    max_tokens=max_tokens,
                    reasoning=reasoning,
                    bypass_cap=bypass_cap,
                )
            except Exception:
                logger.warning(
                    "Anthropic structured-answer call failed; falling back",
                    exc_info=True,
                )
        # ANY structured-path failure (HTTP/model error incl. a model that
        # rejects json_schema, empty completion, bad/garbled JSON) degrades
        # to the plain text answer. We deliberately catch broadly — the text
        # answer MUST always work. AiUnavailable from the *unconfigured*
        # guard already raised above, before we got here, so it still
        # propagates; only mid-flight failures land in this fallback.
        fallback_kwargs: dict = {
            "max_tokens": max_tokens,
            "reasoning": reasoning,
            "service_tier": service_tier,
            "prompt_cache_key": prompt_cache_key,
        }
        if bypass_cap:
            fallback_kwargs["bypass_cap"] = True
        return (
            generate_summary(
                system,
                user,
                **fallback_kwargs,
            ),
            None,
        )


def generate_json(
    system: str,
    user: str,
    *,
    schema: dict,
    schema_name: str = "structured_json",
    max_tokens: int = 2000,
    small: bool = False,
    reasoning: bool = False,
    timeout: float | None = None,
    models: Sequence[str] | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    bypass_cap: bool = False,
) -> dict | None:
    """Generate a strict-JSON object matching ``schema`` (structured outputs).

    The general-purpose sibling of :func:`generate_structured_answer`: where
    that one is hard-wired to the ``{answer, chart}`` shape, this takes an
    arbitrary caller-supplied JSON Schema and returns the parsed object. Uses
    OpenAI **structured outputs** (``response_format`` json_schema, strict),
    reusing the same shared auth + model-fallback path every other helper here
    uses, so a not-yet-enabled configured model retries against
    :data:`_FALLBACK_MODEL`.

    Args:
        system: The system prompt (role/persona + constraints).
        user: The user prompt (the data the model reasons over).
        schema: A JSON Schema for the response object. For strict mode it must
            set ``additionalProperties: false`` and list ALL properties in
            ``required`` at every object level (nullable fields express
            "optional" via a union type, e.g. ``["string", "null"]``).
        max_tokens: Cap on the completion length.
        timeout: Seconds to wait on each HTTP attempt. Defaults to
            :data:`DEFAULT_TIMEOUT_SECONDS`. A caller someone is waiting on
            (the recap check on the check-in form) passes a short one. The
            model fallback can make a second attempt, so a caller with a hard
            limit must also bound the whole call itself. When a call runs out
            of less than :data:`_SHORT_TIMEOUT_SECONDS`, Claude is not asked.

    Returns:
        The parsed JSON object (a ``dict``) on success, or **None** on ANY
        mid-flight failure — an HTTP/model error (including a model that
        rejects ``json_schema``), an empty completion, or unparseable / non-
        object JSON. Callers degrade gracefully on ``None``.

    Raises:
        AiUnavailable: ONLY when the service is unconfigured (no
            ``OPENAI_API_KEY``) or the daily AI spend cap is exceeded. Every
            other failure returns ``None`` instead of raising, so a caller can
            fall back to an empty result without a try/except around the parse
            path.
    """
    from utils import anthropic_text

    # When only Anthropic is configured (no OpenAI key), serve JSON via Claude directly.
    if (
        models is None
        and not anthropic_text.openai_configured()
        and anthropic_text.anthropic_configured()
    ):
        anthropic_text.anthropic_headers(bypass_cap=bypass_cap)
        try:
            return anthropic_text.anthropic_generate_json(
                system,
                user,
                schema=schema,
                schema_name=schema_name,
                max_tokens=max_tokens,
                small=small,
                reasoning=reasoning,
                timeout=timeout,
                bypass_cap=bypass_cap,
            )
        except Exception:
            return None

    # Read the key and enforce the spend cap up front so an unconfigured /
    # over-cap service raises AiUnavailable here rather than being swallowed
    # into the None return below.
    headers = _auth_headers(bypass_cap=bypass_cap)
    clean_schema_name = (
        re.sub(r"[^a-zA-Z0-9_-]", "_", (schema_name or "").strip())[:64]
        or "structured_json"
    )

    def _ask(model_name: str) -> dict:
        effort = _resolve_model_effort(
            model_name, explicit_effort=reasoning_effort, small=small
        )
        payload = {
            "model": model_name,
            "messages": _chat_messages(system, user),
            "max_completion_tokens": _completion_cap(max_tokens, effort=effort),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": clean_schema_name,
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effort
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="json",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
        _log_usage(
            "json",
            model_name,
            _extract_usage_details(body),
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        content = _extract_message_text(body)
        parsed = json.loads(content)  # JSONDecodeError caught below
        if not isinstance(parsed, dict):
            raise ValueError("structured JSON was not an object")
        return parsed

    try:
        if models is not None:
            for candidate in _open_models(models):
                try:
                    return _ask(candidate)
                except AiUnavailable as exc:
                    if not getattr(exc, "allow_fallback", True):
                        return None
                    continue
                except Exception:
                    continue
            return None
        return _with_model_fallback(_ask, small=small, reasoning=reasoning)
    except Exception as exc:
        gave_up_early = (
            getattr(exc, "timed_out", False)
            and (timeout or DEFAULT_TIMEOUT_SECONDS) < _SHORT_TIMEOUT_SECONDS
        )
        if (
            not gave_up_early
            and not anthropic_text.is_spend_cap_error(exc)
            and models is None
            and anthropic_text.cross_provider_failover_enabled()
            and anthropic_text.anthropic_configured()
        ):
            _record_provider_failover("openai", "anthropic", "json")
            try:
                return anthropic_text.anthropic_generate_json(
                    system,
                    user,
                    schema=schema,
                    schema_name=schema_name,
                    max_tokens=max_tokens,
                    small=small,
                    reasoning=reasoning,
                    timeout=timeout,
                    bypass_cap=bypass_cap,
                )
            except Exception:
                return None
        # ANY mid-flight failure (HTTP/model error incl. a model that rejects
        # json_schema, empty completion, bad/garbled JSON, non-object result)
        # degrades to None. The unconfigured-key guard already raised
        # AiUnavailable above, before we got here, so it still propagates.
        return None


_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_VISION_DOWNSCALE_THRESHOLD_BYTES = 600_000
_VISION_DOWNSCALE_MAX_DIM = 1600


def _accepts_kwarg(fn: object, name: str) -> bool:
    """True when ``fn`` (or a mock's callable ``side_effect``) explicitly accepts ``name``."""
    target = getattr(fn, "side_effect", None)
    probe = target if callable(target) else fn
    try:
        return name in inspect.signature(probe).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _normalize_vision_image(
    image_bytes: bytes, content_type: str | None
) -> tuple[bytes, str]:
    """Ensure OpenAI vision payloads never send raw `.HEIC`/`.HEIF` bytes,
    oversized multi-MB camera JPEGs/PNGs/WebPs, or a mismatched MIME header."""
    raw = image_bytes or b""
    ct_raw = (content_type or "").strip()
    ct_lower = ct_raw.lower()
    is_heic = (
        (len(raw) >= 12 and raw[4:8] == b"ftyp" and raw[8:12] in _HEIF_BRANDS)
        or "heic" in ct_lower
        or "heif" in ct_lower
    )
    if is_heic and raw:
        try:
            from recaps.pdf import downscale_image_bytes

            converted = downscale_image_bytes(
                raw, max_dim=1280, quality=80, force_jpeg=True
            )
            if converted:
                raw = converted
        except Exception:  # noqa: BLE001
            pass

    if raw.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        mime = "image/webp"
    elif raw[:6] in (b"GIF87a", b"GIF89a"):
        mime = "image/gif"
    elif ct_raw.startswith("image/") and "hei" not in ct_lower:
        mime = ct_raw
    else:
        mime = "image/jpeg"

    if (
        not is_heic
        and len(raw) > _VISION_DOWNSCALE_THRESHOLD_BYTES
        and mime in ("image/jpeg", "image/png", "image/webp")
    ):
        try:
            from recaps.pdf import downscale_image_bytes

            shrunk = downscale_image_bytes(
                raw, max_dim=_VISION_DOWNSCALE_MAX_DIM, quality=82
            )
            if shrunk and len(shrunk) < len(raw):
                raw = shrunk
                if raw.startswith(b"\xff\xd8\xff"):
                    mime = "image/jpeg"
        except Exception:  # noqa: BLE001
            pass
    return raw, mime


def _read_photo(
    ask: Callable[[str], dict], *, small: bool, meta: dict | None, what: str
) -> dict | None:
    """Run one photo read on the configured model only, or return ``None``.

    There is no step down to a weaker model: its misreads would sit next to
    good readings with nothing to tell them apart. The reason goes in the log
    and in ``meta["error_kind"]`` (see :attr:`AiUnavailable.kind`), so a
    caller can tell an outage, which is worth retrying, from a refused photo.
    """
    try:
        return _with_model_fallback(ask, small=small, same_model_only=True)
    except Exception as exc:
        kind = exc.kind if isinstance(exc, AiUnavailable) else "other"
        logger.warning(
            "AI %s read failed kind=%s status=%s",
            what,
            kind,
            getattr(exc, "status_code", None),
        )
        if meta is not None:
            meta["error_kind"] = kind
        return None


def generate_vision_json(
    system: str,
    user: str,
    *,
    image_bytes: bytes,
    content_type: str,
    schema: dict,
    max_tokens: int = 400,
    small: bool = False,
    timeout: float | None = None,
    deadline: float | None = None,
    meta: dict | None = None,
    detail: str | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    bypass_cap: bool = False,
) -> dict | None:
    """Classify one image with a strict JSON schema.

    Same auth path as :func:`generate_json`, but only the configured model is
    asked (see :func:`_read_photo`). The image is sent as a data URL on the
    user message. Callers must not ask the model
    to identify people — this helper does not add a face feature of its own.
    ``timeout`` is seconds per HTTP attempt (default
    :data:`DEFAULT_TIMEOUT_SECONDS`), for a caller someone is waiting on.
    ``deadline``, when given as a ``time.monotonic()`` timestamp, bounds the
    whole read, so no request starts once the budget expires.
    ``detail`` sets OpenAI vision resolution (``"high"``, ``"low"``, or
    ``"auto"``) on the ``image_url`` block.
    ``meta``, when given, is filled with the model that answered and its
    token usage (``model``, ``input_tokens``, ``output_tokens``,
    ``cached_tokens``, ``reasoning_tokens``), or with ``error_kind`` when the
    read failed.

    Raises:
        AiUnavailable: When ``OPENAI_API_KEY`` is unset or the daily AI spend
            cap is exceeded.

    Returns:
        The parsed object, or ``None`` on any mid-flight failure.
    """
    headers = _auth_headers(bypass_cap=bypass_cap)
    norm_bytes, mime = _normalize_vision_image(image_bytes, content_type)
    data_url = "data:" + mime + ";base64," + base64.b64encode(norm_bytes).decode("ascii")
    clean_detail = (detail or "").strip().lower()
    image_url_obj: dict = {"url": data_url}
    if clean_detail in _VALID_VISION_DETAILS:
        image_url_obj["detail"] = clean_detail

    def _ask(model_name: str) -> dict:
        attempt_timeout = timeout or DEFAULT_TIMEOUT_SECONDS
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise AiUnavailable("Vision deadline expired.", allow_fallback=False)
            attempt_timeout = min(attempt_timeout, remaining)
        effort = _resolve_model_effort(
            model_name, explicit_effort=reasoning_effort, small=small
        )
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user},
                        {"type": "image_url", "image_url": image_url_obj},
                    ],
                },
            ],
            "max_completion_tokens": _completion_cap(max_tokens, effort=effort),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "vision_json",
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effort
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="vis",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=attempt_timeout,
        )
        details = _extract_usage_details(body)
        _log_usage(
            "vision",
            model_name,
            details,
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        if meta is not None:
            usage = body.get("usage") if isinstance(body, dict) else None
            usage = usage if isinstance(usage, dict) else {}
            meta["model"] = str(body.get("model") or model_name)[:64]
            meta["input_tokens"] = usage.get("prompt_tokens")
            meta["output_tokens"] = usage.get("completion_tokens")
            meta["cached_tokens"] = details["cached_tokens"]
            meta["reasoning_tokens"] = details["reasoning_tokens"]
        content = _extract_message_text(body)
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("vision JSON was not an object")
        return parsed

    return _read_photo(_ask, small=small, meta=meta, what="photo")


OPENAI_TRANSCRIPTIONS_URL = "https://api.openai.com/v1/audio/transcriptions"
# Speech-to-text. The configured model first, then the one before it until
# that closes.
DEFAULT_TRANSCRIBE_MODEL = "gpt-transcribe"
_LEGACY_TRANSCRIBE_MODEL = "gpt-4o-transcribe"
# gpt-transcribe is billed by the minute, not by the token
# (https://developers.openai.com/api/docs/pricing, read 2026-12-21).
_TRANSCRIBE_USD_PER_MINUTE = {"gpt-transcribe": 0.0045}
# What the check-in page records at. Only used to work out the length of a
# recording when OpenAI's reply doesn't give it.
_RECORDING_BYTES_PER_SECOND = 32_000 / 8
# OpenAI refuses files over 25 MB; callers cap well under that.
_TRANSCRIBE_MAX_BYTES = 25 * 1024 * 1024
_TRANSCRIBE_EXTENSIONS = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "video/mp4": "mp4",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}


def transcription_extension(content_type: str) -> str | None:
    """The file extension OpenAI expects for this audio type, or None when
    the type is not one it reads. Codec parameters are ignored."""
    base = (content_type or "").split(";", 1)[0].strip().lower()
    return _TRANSCRIBE_EXTENSIONS.get(base)


def _transcribe_models() -> list[str]:
    """Open speech-to-text models, in the order to try them."""
    return _open_models(
        [
            getattr(settings, "OPENAI_TRANSCRIBE_MODEL", "") or "",
            DEFAULT_TRANSCRIBE_MODEL,
            _LEGACY_TRANSCRIBE_MODEL,
        ]
    )


def _transcribe_cost_usd(model_name: str, body: dict, audio_bytes: int) -> float | None:
    """The cost of a recording on a model billed by the minute, else ``None``."""
    per_minute = _TRANSCRIBE_USD_PER_MINUTE.get(model_name)
    if per_minute is None:
        return None
    usage = body.get("usage")
    seconds = usage.get("seconds") if isinstance(usage, dict) else None
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        seconds = audio_bytes / _RECORDING_BYTES_PER_SECOND
    return per_minute * seconds / 60


def transcribe_audio(
    audio: bytes,
    *,
    content_type: str,
    prompt: str = "",
    language: str = "en",
    timeout: float | None = None,
    bypass_cap: bool = False,
) -> str:
    """Speech to text for one short recording. The audio is sent once and
    not kept: nothing here writes it anywhere.

    ``prompt`` is a short list of words to spell correctly (product names).

    Raises:
        AiUnavailable: When the key is unset, the audio type is not one
            OpenAI reads, the file is empty or too big, or the call fails.
            The message is safe to show.
    """
    headers = _auth_headers(bypass_cap=bypass_cap)
    headers.pop("Content-Type", None)  # multipart sets its own boundary
    ext = transcription_extension(content_type)
    if ext is None:
        raise AiUnavailable("That recording format can't be read.")
    if not audio or len(audio) > _TRANSCRIBE_MAX_BYTES:
        raise AiUnavailable("That recording is empty or too long.")
    base_type = content_type.split(";", 1)[0].strip().lower()

    def _ask(model_name: str) -> str:
        fields: dict = {"model": model_name, "response_format": "json"}
        if language:
            # gpt-transcribe takes a list and refuses the older single field.
            if model_name.startswith("gpt-transcribe"):
                fields["languages[]"] = [language]
            else:
                fields["language"] = language
        if prompt:
            fields["prompt"] = prompt[:800]
        t0 = time.perf_counter()
        body = _post_multipart(
            OPENAI_TRANSCRIPTIONS_URL,
            fields,
            ("file", f"recording.{ext}", audio, base_type),
            headers,
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
        if not isinstance(body, dict):
            raise AiUnavailable("Speech service returned an unexpected response.")
        err = body.get("error")
        if err:
            raise AiUnavailable("Speech service error.")
        text = body.get("text")
        if not isinstance(text, str):
            raise AiUnavailable("Speech service returned no text.")
        clean_text = text.strip()
        usage = _extract_usage_details(body)
        if (
            usage["prompt_tokens"] == 0
            and usage["completion_tokens"] == 0
            and model_name not in _TRANSCRIBE_USD_PER_MINUTE
        ):
            usage = {
                "prompt_tokens": max(25, len(audio) // 320),
                "completion_tokens": max(1, len(clean_text) // 4),
                "cached_tokens": 0,
                "reasoning_tokens": 0,
            }
        _log_usage(
            "transcribe",
            model_name,
            usage,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            cost_override_usd=_transcribe_cost_usd(model_name, body, len(audio)),
        )
        return clean_text

    models = _transcribe_models()
    for model_name in models[:-1]:
        try:
            return _ask(model_name)
        except AiUnavailable as exc:
            if not exc.allow_fallback:
                raise
            logger.warning(
                "speech model %s failed (kind=%s); trying the next one", model_name, exc.kind
            )
    return _ask(models[-1])


def _post_multipart(
    url: str,
    fields: dict,
    file: tuple[str, str, bytes, str],
    headers: dict,
    *,
    timeout: float,
) -> dict:
    """POST form fields plus one file as multipart; return the decoded JSON.

    ``file`` is ``(form_name, filename, bytes, content_type)``. Uses the shared
    connection-pooled session with exponential backoff on 429/5xx/timeouts.
    Errors are re-raised as :class:`AiUnavailable` with a short reason, like
    :func:`_post_json`.
    """
    import requests  # noqa: PLC0415 — present in uv.lock

    name, filename, data, ctype = file
    session = _http_session()
    budget_end = time.monotonic() + max(float(timeout), 1.0)
    last_exc: AiUnavailable | None = None
    for attempt in range(_MAX_HTTP_RETRIES + 1):
        remaining = budget_end - time.monotonic()
        attempt_timeout = max(0.5, min(float(timeout), remaining)) if attempt > 0 else timeout
        try:
            response = session.post(
                url,
                data=fields,
                files={name: (filename, data, ctype)},
                headers=headers,
                timeout=attempt_timeout,
            )
        except requests.exceptions.Timeout as exc:
            last_exc = AiUnavailable(
                "Speech service timed out.", retryable=True, allow_fallback=False
            )
            delay = _retry_delay(attempt, None, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc from exc
        except requests.exceptions.ConnectionError as exc:
            last_exc = AiUnavailable(
                "Speech service request failed.", retryable=True, allow_fallback=False
            )
            delay = _retry_delay(attempt, None, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc from exc
        except requests.exceptions.RequestException as exc:
            raise AiUnavailable(
                "Speech service request failed.", retryable=True, allow_fallback=False
            ) from exc

        if response.status_code in _RETRYABLE_STATUS_CODES:
            last_exc = _http_error(
                response.status_code, response.text, retryable=True, allow_fallback=False
            )
            if last_exc.kind == "quota":
                raise last_exc  # asking again can't bring credits back
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            delay = _retry_delay(attempt, retry_after, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc

        if response.status_code >= 400:
            raise _http_error(
                response.status_code,
                response.text,
                allow_fallback=response.status_code not in (401, 403),
            )
        try:
            return response.json()
        except ValueError as exc:
            raise AiUnavailable("Speech service returned invalid JSON.") from exc
    assert last_exc is not None
    raise last_exc
# ─── Tool calling (function tools) ───────────────────────────────────


class ToolRun:
    """One tool call the model asked for and what came back."""

    __slots__ = ("name", "args", "output", "ok")

    def __init__(self, name: str, args: dict, output: str, ok: bool):
        self.name = name
        self.args = args
        self.output = output
        self.ok = ok


class ChatResult:
    """The model's last message plus everything that led to it.

    ``text`` is the final assistant content (empty when the model gave
    none). ``stopped`` says why the loop ended: ``answered``,
    ``tool_cap`` (the per-turn tool-call cap was hit and the model was made
    to answer without more tools) or ``deadline``.
    """

    def __init__(self):
        self.text = ""
        self.runs: list[ToolRun] = []
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cached_tokens = 0
        self.reasoning_tokens = 0
        self.model = ""
        self.stopped = "answered"
        self.requests = 0
        # The whole conversation as sent, tool results included, so a
        # caller can ask a follow-up (e.g. "use only the figures given").
        self.messages: list[dict] = []
        # Stdout/logs produced by OpenAI Responses code_interpreter calls.
        self.code_interpreter_outputs: list[str] = []
        self.code_interpreter_sessions: int = 0

    def add_usage(self, model_name: str, details: dict[str, int]) -> None:
        """Count one paid request."""
        self.requests += 1
        self.model = model_name
        self.prompt_tokens += details["prompt_tokens"]
        self.completion_tokens += details["completion_tokens"]
        self.cached_tokens += details["cached_tokens"]
        self.reasoning_tokens += details["reasoning_tokens"]


def strict_function_tool(name: str, description: str, parameters: dict) -> dict:
    """A Chat Completions function tool with a strict schema.

    Strict mode needs every property listed in ``required`` and
    ``additionalProperties: false``; an optional argument is a nullable
    union instead. Bounds (``minimum`` …) are dropped: the tool checks its
    own arguments and says what was wrong.
    """
    props: dict = {}
    for key, spec in (parameters.get("properties") or {}).items():
        kind = spec.get("type", "string")
        out = {"type": [kind, "null"] if isinstance(kind, str) else [*kind, "null"]}
        if spec.get("description"):
            out["description"] = spec["description"]
        if spec.get("enum"):
            out["enum"] = [*spec["enum"], None]
        props[key] = out
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "strict": True,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": list(props),
                "additionalProperties": False,
            },
        },
    }


def _should_parallelize_tool_batch(
    batch_len: int, parallel_tools: bool | None
) -> bool:
    """Return True when a multi-tool batch can safely execute concurrently.

    Auto mode (``parallel_tools=None``) enables thread-pool fan-out only when
    ``OPENAI_PARALLEL_TOOL_EXECUTION`` is truthy and Django's default DB is
    PostgreSQL outside an atomic block (SQLite / transactional tests share one
    connection and stay serial).
    """
    if batch_len <= 1:
        return False
    if parallel_tools is False:
        return False
    if parallel_tools is True:
        return True
    if not bool(getattr(settings, "OPENAI_PARALLEL_TOOL_EXECUTION", True)):
        return False
    try:
        from django.db import connection  # noqa: PLC0415

        return bool(
            connection.vendor == "postgresql" and not connection.in_atomic_block
        )
    except Exception:  # noqa: BLE001
        return False


def _run_tool_batch(
    calls_to_run: list[tuple[str, str, dict]],
    run_tool: Callable[[str, dict], tuple[str, bool]],
    *,
    parallel_tools: bool | None = None,
) -> list[tuple[str, str, dict, str, bool]]:
    """Run a batch of ``(call_id, name, args)`` tool calls in exact input order.

    Executes inline on the caller thread when
    :func:`_should_parallelize_tool_batch` is False; otherwise fans out across
    a bounded thread pool (max 4 workers) and cleans up worker DB connections
    in ``finally``.
    """
    if not calls_to_run:
        return []
    if not _should_parallelize_tool_batch(len(calls_to_run), parallel_tools):
        results: list[tuple[str, str, dict, str, bool]] = []
        for call_id, name, args in calls_to_run:
            output, ok = run_tool(name, args)
            results.append((call_id, name, args, output, ok))
        return results

    def _run_one(
        call_id: str, name: str, args: dict
    ) -> tuple[str, str, dict, str, bool]:
        try:
            output, ok = run_tool(name, args)
            return call_id, name, args, output, ok
        except Exception:  # noqa: BLE001
            logger.exception("AI tool execution failed name=%s", name)
            return (
                call_id,
                name,
                args,
                json.dumps({"error": "Tool execution failed."}),
                False,
            )
        finally:
            try:
                from django.db import close_old_connections, connection  # noqa: PLC0415

                if connection.connection is not None:
                    close_old_connections()
            except Exception:  # noqa: BLE001
                pass

    max_workers = min(4, len(calls_to_run))
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="spark-ai-tool",
    ) as executor:
        futures = [
            executor.submit(_run_one, call_id, name, args)
            for call_id, name, args in calls_to_run
        ]
        return [f.result() for f in futures]


def _tools_need_responses(model_name: str) -> bool:
    """True for models that only take tools on the Responses API.

    OpenAI refuses tools on Chat Completions for GPT-6.1 and GPT-6.2, and
    takes them for gpt-6-luna only with reasoning off.
    """
    return (model_name or "").strip().lower().startswith("gpt-6")


def _responses_input(messages: list[dict]) -> tuple[str, list[dict]]:
    """Split a Chat Completions conversation into Responses API
    ``(instructions, input items)``."""
    instructions: list[str] = []
    items: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "system":
            instructions.append(str(content or ""))
        elif role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id") or "",
                    "output": content or "",
                }
            )
        else:
            if content:
                items.append({"role": role, "content": content})
            for call in msg.get("tool_calls") or []:
                fn = (call or {}).get("function") or {}
                items.append(
                    {
                        "type": "function_call",
                        "call_id": (call or {}).get("id") or "",
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    }
                )
    return "\n\n".join(p for p in instructions if p), items


def _responses_message(body: dict) -> dict:
    """A Responses API reply in the shape of a Chat Completions message."""
    text, calls, _citations = _extract_responses_output(body)
    if not text and not isinstance(body.get("output"), list):
        raise AiUnavailable("AI service returned no completion.")
    return {
        "content": text,
        "tool_calls": [
            {
                "id": call["call_id"],
                "type": "function",
                "function": {"name": call["name"], "arguments": call["arguments"]},
            }
            for call in calls
        ],
    }


def chat_with_tools(
    messages: list[dict],
    tools: list[dict],
    run_tool: Callable[[str, dict], tuple[str, bool]],
    *,
    max_tool_calls: int = 6,
    max_rounds: int = 4,
    max_tokens: int = 1500,
    timeout: float | None = None,
    deadline_seconds: float = 60.0,
    response_schema: dict | None = None,
    allow_tools: bool = True,
    reasoning: bool = False,
    reasoning_effort: str | None = None,
    tool_reasoning_effort: str | None = None,
    model: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    bypass_cap: bool = False,
    parallel_tools: bool | None = None,
) -> ChatResult:
    """Run a conversation with function tools, one reply at a time.

    Sent to the Responses API for models that only take tools there (see
    :func:`_tools_need_responses`) and to Chat Completions for the rest.
    ``messages`` and ``ChatResult.messages`` are Chat Completions messages
    either way. The model may call tools for up to ``max_rounds`` rounds and
    ``max_tool_calls`` calls in all. ``run_tool(name, args)`` runs one and
    returns ``(text for the model, ok)``; it must never raise. Calls past
    the cap are answered with a "limit reached" note and the model is then
    asked once more with ``tool_choice: "none"`` so it answers from what it
    has. Past ``deadline_seconds`` the same last call is made.

    ``response_schema`` (strict JSON schema) shapes the final message.
    ``allow_tools=False`` sends the tools but forbids calling them (a
    follow-up that must answer from results already in ``messages``).
    ``tool_reasoning_effort`` (e.g. ``"low"``) lowers reasoning latency on the
    initial tool-selection turn while preserving full reasoning on synthesis.

    Raises :class:`AiUnavailable` when the service is unconfigured or the
    first request fails across the candidate model chain.
    Later failures end the loop with whatever text there is (possibly
    none); the caller decides what to show.
    """
    import time as _time

    from utils import anthropic_text

    def _run_claude_chat() -> ChatResult:
        claude_kwargs: dict = {
            "max_tool_calls": max_tool_calls,
            "max_rounds": max_rounds,
            "max_tokens": max_tokens,
            "timeout": timeout,
            "deadline_seconds": deadline_seconds,
            "response_schema": response_schema,
            "allow_tools": allow_tools,
            "reasoning": reasoning,
            "bypass_cap": bypass_cap,
        }
        if parallel_tools is not None and _accepts_kwarg(
            anthropic_text.anthropic_chat_with_tools, "parallel_tools"
        ):
            claude_kwargs["parallel_tools"] = parallel_tools
        return anthropic_text.anthropic_chat_with_tools(
            messages,
            tools,
            run_tool,
            **claude_kwargs,
        )

    use_claude_chat = anthropic_text.should_use_anthropic_for_chat() or (
        anthropic_text.anthropic_configured() and not anthropic_text.openai_configured()
    )
    if use_claude_chat:
        try:
            return _run_claude_chat()
        except AiUnavailable as exc:
            if (
                anthropic_text.is_spend_cap_error(exc)
                or not anthropic_text.cross_provider_failover_enabled()
                or not anthropic_text.openai_configured()
            ):
                raise
            _record_provider_failover("anthropic", "openai", "chat_tools")

    headers = _auth_headers(bypass_cap=bypass_cap)
    result = ChatResult()
    started = _time.monotonic()
    convo = list(messages)
    result.messages = convo
    per_request = timeout or DEFAULT_TIMEOUT_SECONDS

    def _payload(model: str, *, allow_tools: bool, is_initial_tool_round: bool) -> dict:
        answer_format = {"name": "chat_answer", "strict": True, "schema": response_schema}
        payload: dict = {
            "model": model,
            "tool_choice": "auto" if allow_tools else "none",
        }
        use_responses = bool(tools) and _tools_need_responses(model)
        if use_responses:
            instructions, items = _responses_input(convo)
            payload["instructions"] = instructions
            payload["input"] = items
            payload["max_output_tokens"] = _completion_cap(max_tokens)
            payload["tools"] = _responses_tools(tools)
            if response_schema is not None:
                payload["text"] = {"format": {"type": "json_schema", **answer_format}}
        else:
            payload["messages"] = convo
            payload["max_completion_tokens"] = _completion_cap(max_tokens)
            payload["tools"] = tools
            if response_schema is not None:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": answer_format,
                }
        if allow_tools:
            payload["parallel_tool_calls"] = True
        raw_effort = (
            tool_reasoning_effort
            if (is_initial_tool_round and allow_tools and tool_reasoning_effort)
            else reasoning_effort
        )
        effort = _resolve_model_effort(model, explicit_effort=raw_effort, small=False)
        if effort and _supports_reasoning_effort(model):
            if use_responses:
                payload["reasoning"] = {"effort": effort}
            else:
                payload["reasoning_effort"] = effort
        sys_seed = str((convo[0].get("content") if convo else "") or "")
        _apply_cache_and_privacy(
            payload,
            model_name=model,
            kind="chat",
            system_seed=sys_seed,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model)
        if tier:
            payload["service_tier"] = tier
        return payload

    def _send(model: str, *, allow_tools: bool, is_initial_tool_round: bool) -> dict:
        payload = _payload(
            model, allow_tools=allow_tools, is_initial_tool_round=is_initial_tool_round
        )
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        use_responses = "input" in payload
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL if use_responses else OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=per_request,
        )
        if not isinstance(body, dict):
            raise AiUnavailable("AI service returned an unexpected response.")
        if use_responses:
            reply = _responses_message(body)
        else:
            if body.get("error"):
                raise _body_error(body["error"])
            choices = body.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise AiUnavailable("AI service returned no completion.")
            reply = choices[0].get("message") or {}
        result.requests += 1
        details = _extract_usage_details(body)
        result.prompt_tokens += details["prompt_tokens"]
        result.completion_tokens += details["completion_tokens"]
        result.cached_tokens += details["cached_tokens"]
        result.reasoning_tokens += details["reasoning_tokens"]
        _log_usage(
            "chat_tools",
            model,
            details,
            service_tier=_effective_service_tier(body, payload.get("service_tier")),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        return reply

    # First request walks the candidate chain (reasoning -> configured -> fallback),
    # stopping immediately if a transient error exhausted retries (allow_fallback=False).
    candidates = _model_candidates(reasoning=reasoning, model=model)
    model = candidates[0]
    message = None
    for idx, candidate in enumerate(candidates):
        try:
            model = candidate
            message = _send(
                model,
                allow_tools=allow_tools,
                is_initial_tool_round=bool(tools and allow_tools),
            )
            break
        except AiUnavailable as exc:
            can_next = getattr(exc, "allow_fallback", True) and idx < len(candidates) - 1
            _record_model_failure(model, can_next=can_next, kind="chat_tools")
            if not can_next:
                if (
                    not use_claude_chat
                    and not anthropic_text.is_spend_cap_error(exc)
                    and anthropic_text.cross_provider_failover_enabled()
                    and anthropic_text.anthropic_configured()
                ):
                    _record_provider_failover("openai", "anthropic", "chat_tools")
                    return _run_claude_chat()
                raise
    assert message is not None
    result.model = model

    used = 0
    rounds = 0
    while True:
        calls = message.get("tool_calls") or []
        if not calls:
            content = message.get("content")
            result.text = content.strip() if isinstance(content, str) else ""
            return result
        rounds += 1
        convo.append(
            {
                "role": "assistant",
                "content": message.get("content") or None,
                "tool_calls": calls,
            }
        )
        capped = False
        calls_to_run: list[tuple[str, str, dict]] = []
        capped_call_ids: list[str] = []
        for call in calls:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            call_id = (call or {}).get("id") or ""
            if used >= max_tool_calls:
                capped = True
                capped_call_ids.append(call_id)
                continue
            used += 1
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except ValueError:
                args = {}
            calls_to_run.append((call_id, name, args))

        batch_results = _run_tool_batch(
            calls_to_run, run_tool, parallel_tools=parallel_tools
        )
        for call_id, name, args, output, ok in batch_results:
            result.runs.append(ToolRun(name, args, output, ok))
            convo.append({"role": "tool", "tool_call_id": call_id, "content": output})
        if capped_call_ids:
            limit_msg = json.dumps(
                {
                    "error": "Tool call limit for this question reached. Answer from the results you have."
                }
            )
            for call_id in capped_call_ids:
                convo.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": limit_msg,
                    }
                )

        out_of_time = (_time.monotonic() - started) >= deadline_seconds
        last_round = capped or used >= max_tool_calls or rounds >= max_rounds or out_of_time
        if last_round:
            result.stopped = "deadline" if out_of_time else "tool_cap"
        try:
            message = _send(model, allow_tools=not last_round, is_initial_tool_round=False)
        except AiUnavailable:
            _record_model_failure(model, kind="chat_tools")
            result.text = ""
            result.stopped = "error"
            return result
        if last_round:
            content = message.get("content")
            result.text = content.strip() if isinstance(content, str) else ""
            return result


# ─── Responses API (web_search + streaming function-tool chat) ───────


def _extract_responses_output(body: dict) -> tuple[str, list[dict], list[str]]:
    """Parse an OpenAI Responses API JSON body into
    ``(output_text, function_calls, citation_urls)``."""
    if not isinstance(body, dict):
        raise AiUnavailable("AI service returned an unexpected response.")
    err = body.get("error")
    if err:
        raise _body_error(err)

    text_parts: list[str] = []
    function_calls: list[dict] = []
    citations: list[str] = []
    seen_urls: set[str] = set()

    for item in body.get("output") or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            function_calls.append(
                {
                    "call_id": str(item.get("call_id") or item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "arguments": str(item.get("arguments") or "{}"),
                }
            )
        elif item_type == "message":
            for block in item.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in ("output_text", "text") and isinstance(
                    block.get("text"), str
                ):
                    text_parts.append(block["text"])
                for ann in block.get("annotations") or []:
                    if not isinstance(ann, dict):
                        continue
                    url = str(ann.get("url") or "").strip()
                    if url and url.startswith(("http://", "https://")) and url not in seen_urls:
                        seen_urls.add(url)
                        citations.append(url)

    top_text = body.get("output_text")
    if isinstance(top_text, str) and top_text.strip():
        output_text = top_text.strip()
    else:
        output_text = "\n".join(p for p in text_parts if p).strip()
    return output_text, function_calls, citations


def _web_search_cost_usd(
    body: object, model_name: str, details: dict[str, int], tier: str | None
) -> float:
    """Tokens plus OpenAI's fee for each search. Opening or reading a page the
    search found is a ``web_search_call`` too, but only searches are billed."""
    from utils.ai_telemetry import WEB_SEARCH_USD_PER_CALL, estimate_cost_usd

    searches = 0
    for item in (body.get("output") if isinstance(body, dict) else None) or []:
        if isinstance(item, dict) and item.get("type") == "web_search_call":
            action = item.get("action")
            kind = action.get("type") if isinstance(action, dict) else None
            searches += kind in (None, "search")
    return searches * WEB_SEARCH_USD_PER_CALL + estimate_cost_usd(
        model_name,
        input_tokens=details["prompt_tokens"],
        cached_tokens=details["cached_tokens"],
        output_tokens=details["completion_tokens"],
        service_tier=tier,
    )


def generate_web_search_json(
    system: str,
    user: str,
    *,
    schema: dict,
    max_tokens: int = 1500,
    timeout: float = 45.0,
    reasoning: bool = False,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    bypass_cap: bool = False,
) -> tuple[dict | None, list[str]]:
    """Run OpenAI Responses API with built-in ``web_search`` + strict JSON
    schema output.

    Returns ``(parsed_dict, citation_urls)`` on success, or ``(None, [])`` on
    any mid-flight failure. Raises :class:`AiUnavailable` when
    ``OPENAI_API_KEY`` is unset or the daily AI spend cap is exceeded.
    """
    headers = _auth_headers(bypass_cap=bypass_cap)

    def _ask(model_name: str) -> tuple[dict, list[str]]:
        payload: dict = {
            "model": model_name,
            "instructions": system,
            "input": user,
            "tools": [{"type": "web_search"}],
            "max_output_tokens": _completion_cap(max_tokens),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "web_search_json",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        if reasoning_effort and _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": reasoning_effort}
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="web",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL,
            payload,
            headers,
            timeout=timeout,
        )
        details = _extract_usage_details(body)
        used_tier = _effective_service_tier(body, tier)
        _log_usage(
            "web_search",
            model_name,
            details,
            service_tier=used_tier,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            cost_override_usd=_web_search_cost_usd(body, model_name, details, used_tier),
        )
        output_text, _calls, citations = _extract_responses_output(body)
        if not output_text:
            raise AiUnavailable("AI web search returned an empty response.")
        parsed = json.loads(output_text)
        if not isinstance(parsed, dict):
            raise ValueError("web search JSON was not an object")
        return parsed, citations

    try:
        return _with_model_fallback(_ask, reasoning=reasoning)
    except Exception:
        return None, []


def _responses_tools(chat_tools: list[dict]) -> list[dict]:
    """Convert Chat Completions tool definitions to Responses API format."""
    out: list[dict] = []
    for tool in chat_tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
            out.append(
                {
                    "type": "function",
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "strict": bool(fn.get("strict", True)),
                    "parameters": fn.get("parameters", {}),
                }
            )
        else:
            out.append(tool)
    return out


_UTF8_LATIN1_RUN_RE = re.compile(r"[\u00c2-\u00f4][\u0080-\u00bf]+")


def repair_utf8_mojibake(text: str) -> str:
    """Losslessly repair UTF-8 byte sequences that were mis-decoded as ISO-8859-1."""
    if not text or not any(
        marker in text for marker in ("\u00e2\u0080", "\u00e2\u0086", "\u00c3", "\u00c2")
    ):
        return text

    def _fix_run(match: re.Match[str]) -> str:
        chunk = match.group(0)
        try:
            return chunk.encode("latin-1").decode("utf-8")
        except UnicodeError:
            return chunk

    return _UTF8_LATIN1_RUN_RE.sub(_fix_run, text)


def _post_sse_events(
    url: str,
    payload: dict,
    headers: dict,
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
    on_open: Callable[[], None] | None = None,
) -> Iterator[tuple[str, dict]]:
    """POST ``payload`` with ``stream: True`` and yield ``(event_name, json_data)``.

    ``on_open`` runs once the service accepts the request, which is when it
    starts to cost money."""
    import requests  # noqa: PLC0415

    if cancel_event is not None and cancel_event.is_set():
        return

    stream_headers = {**headers, "Accept": "text/event-stream"}
    session = _http_session()
    budget_end = time.monotonic() + max(timeout, 1.0)
    response = None
    last_exc: AiUnavailable | None = None
    for attempt in range(_MAX_HTTP_RETRIES + 1):
        if cancel_event is not None and cancel_event.is_set():
            return
        try:
            response = session.post(
                url,
                json=payload,
                headers=stream_headers,
                timeout=timeout,
                stream=True,
            )
        except requests.exceptions.Timeout as exc:
            last_exc = AiUnavailable(
                "AI service timed out.", retryable=True, allow_fallback=False
            )
            delay = _retry_delay(attempt, None, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        return
                else:
                    time.sleep(delay)
                continue
            raise last_exc from exc
        except requests.exceptions.RequestException as exc:
            last_exc = AiUnavailable(
                "AI service request failed.", retryable=True, allow_fallback=False
            )
            delay = _retry_delay(attempt, None, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        return
                else:
                    time.sleep(delay)
                continue
            raise last_exc from exc

        if response.status_code in _RETRYABLE_STATUS_CODES:
            status_code = response.status_code
            body_text = ""
            try:
                body_text = response.text
            except Exception:
                body_text = ""
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            response.close()
            response = None
            last_exc = _http_error(
                status_code, body_text, retryable=True, allow_fallback=False
            )
            if last_exc.kind == "quota":
                raise last_exc
            delay = _retry_delay(attempt, retry_after, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        return
                else:
                    time.sleep(delay)
                continue
            raise last_exc
        break

    if response is None:
        raise last_exc or AiUnavailable("AI service request failed.", retryable=True, allow_fallback=False)

    try:
        if on_open is not None and response.status_code < 400:
            on_open()
        if cancel_event is not None and cancel_event.is_set():
            response.close()
            return
        if response.status_code >= 400:
            body_text = ""
            try:
                body_text = response.text
            except Exception:
                body_text = ""
            raise _http_error(
                response.status_code,
                body_text,
                retryable=response.status_code in _RETRYABLE_STATUS_CODES,
                allow_fallback=response.status_code not in (*_RETRYABLE_STATUS_CODES, 401, 403),
            )
        response.encoding = "utf-8"
        event_name = ""
        data_lines: list[str] = []
        for raw_line in response.iter_lines(decode_unicode=False):
            if cancel_event is not None and cancel_event.is_set():
                response.close()
                return
            if raw_line is None:
                continue
            if isinstance(raw_line, (bytes, bytearray)):
                decoded_line = bytes(raw_line).decode("utf-8", errors="replace")
            else:
                decoded_line = repair_utf8_mojibake(str(raw_line))
            line = decoded_line.strip("\r")
            if not line:
                if data_lines:
                    raw_data = "\n".join(data_lines).strip()
                    data_lines = []
                    if raw_data and raw_data != "[DONE]":
                        try:
                            parsed = json.loads(raw_data)
                            if isinstance(parsed, dict):
                                yield (event_name or str(parsed.get("type") or "")), parsed
                        except ValueError:
                            pass
                event_name = ""
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines and not (cancel_event is not None and cancel_event.is_set()):
            raw_data = "\n".join(data_lines).strip()
            if raw_data and raw_data != "[DONE]":
                try:
                    parsed = json.loads(raw_data)
                    if isinstance(parsed, dict):
                        yield (event_name or str(parsed.get("type") or "")), parsed
                except ValueError:
                    pass
    except requests.exceptions.RequestException as exc:
        # It went silent or dropped the connection after it accepted.
        raise AiUnavailable(
            "AI service stopped answering.", retryable=True, allow_fallback=False
        ) from exc
    finally:
        response.close()


def iter_responses_chat_with_tools(
    instructions: str,
    input_items: list[dict],
    tools: list[dict],
    run_tool: Callable[[str, dict], tuple[str, bool]],
    *,
    max_tool_calls: int = 6,
    max_rounds: int = 4,
    max_tokens: int = 1500,
    timeout: float | None = None,
    deadline_seconds: float = 60.0,
    reasoning: bool = True,
    reasoning_effort: str | None = None,
    tool_reasoning_effort: str | None = "low",
    model: str | None = None,
    prompt_cache_key: str | None = None,
    enable_code_interpreter: bool = False,
    cancel_event: threading.Event | None = None,
    store: bool | None = None,
    bypass_cap: bool = False,
    parallel_tools: bool | None = None,
    paid: ChatResult | None = None,
) -> Iterator[tuple[str, object]]:
    """Same-thread streaming generator over OpenAI's Responses API with tools.

    Yields ``("tool_start", {"name": str, "args": dict})``,
    ``("delta", str)`` for each output text chunk, and finally
    ``("result", ChatResult)``. Chains multi-round tool execution via
    ``previous_response_id`` when ``allow_tools`` is True (automatically
    falling back to stateless ``store=False`` chaining if ``store=False`` is
    requested or OpenAI rejects ``previous_response_id`` with HTTP 400).

    Pass ``paid`` to see what was paid for when the stream ends early: its
    token counts are kept up to date even if no ``("result", ...)`` follows.
    """
    from utils import anthropic_text

    result = paid or ChatResult()

    def _iter_claude_stream() -> Iterator[tuple[str, object]]:
        claude_kwargs: dict = {
            "max_tool_calls": max_tool_calls,
            "max_rounds": max_rounds,
            "max_tokens": max_tokens,
            "timeout": timeout,
            "deadline_seconds": deadline_seconds,
            "reasoning": reasoning,
            "cancel_event": cancel_event,
            "bypass_cap": bypass_cap,
        }
        if parallel_tools is not None and _accepts_kwarg(
            anthropic_text.iter_anthropic_chat_with_tools, "parallel_tools"
        ):
            claude_kwargs["parallel_tools"] = parallel_tools
        if _accepts_kwarg(anthropic_text.iter_anthropic_chat_with_tools, "paid"):
            claude_kwargs["paid"] = result
        yield from anthropic_text.iter_anthropic_chat_with_tools(
            instructions,
            input_items,
            tools,
            run_tool,
            **claude_kwargs,
        )

    use_claude_stream = anthropic_text.should_use_anthropic_for_chat() or (
        anthropic_text.anthropic_configured() and not anthropic_text.openai_configured()
    )
    if use_claude_stream:
        claude_emitted = False
        try:
            for kind, value in _iter_claude_stream():
                if kind in ("delta", "tool_start"):
                    claude_emitted = True
                yield (kind, value)
            return
        except AiUnavailable as exc:
            if (
                claude_emitted
                or (cancel_event is not None and cancel_event.is_set())
                or anthropic_text.is_spend_cap_error(exc)
                or not anthropic_text.cross_provider_failover_enabled()
                or not anthropic_text.openai_configured()
            ):
                raise
            _record_provider_failover("anthropic", "openai", "stream_chat")

    headers = _auth_headers(bypass_cap=bypass_cap)
    started = time.monotonic()
    per_request = timeout or DEFAULT_TIMEOUT_SECONDS
    resp_tools = _responses_tools(tools)
    if enable_code_interpreter:
        resp_tools = [
            *resp_tools,
            {"type": "code_interpreter", "container": {"type": "auto"}},
        ]

    stateless_mode = store is False
    stateless_items: list[dict] = list(input_items)

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _stream_round(
        model_name: str,
        round_input: list[dict],
        *,
        previous_response_id: str | None,
        allow_tools: bool,
        is_initial_tool_round: bool,
        use_code_interpreter: bool = enable_code_interpreter,
        allow_cache_retention: bool = True,
        force_store_false: bool = False,
        fallback_input: list[dict] | None = None,
    ) -> Iterator[tuple[str, object]]:
        nonlocal stateless_mode

        if _is_cancelled():
            return
        active_tools = (
            resp_tools
            if use_code_interpreter
            else [t for t in resp_tools if t.get("type") != "code_interpreter"]
        )
        effective_prev_id = None if (stateless_mode or force_store_false) else previous_response_id
        effective_input = (
            list(fallback_input)
            if (effective_prev_id is None and previous_response_id is not None and fallback_input is not None)
            else round_input
        )
        payload: dict = {
            "model": model_name,
            "instructions": instructions,
            "input": effective_input,
            "max_output_tokens": _completion_cap(max_tokens),
            "stream": True,
        }
        if active_tools:
            payload["tools"] = active_tools
            payload["tool_choice"] = "auto" if allow_tools else "none"
            if allow_tools:
                payload["parallel_tool_calls"] = True
            if use_code_interpreter:
                payload["include"] = ["code_interpreter_call.outputs"]
        if effective_prev_id:
            payload["previous_response_id"] = effective_prev_id
        if (
            store is False
            or stateless_mode
            or force_store_false
            or (not allow_tools and effective_prev_id is None)
        ):
            payload["store"] = False
        raw_effort = (
            tool_reasoning_effort
            if (is_initial_tool_round and allow_tools and tool_reasoning_effort)
            else reasoning_effort
        )
        effort = _resolve_model_effort(
            model_name, explicit_effort=raw_effort, small=False
        )
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": effort}
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="resp", system_seed=instructions
            )
            if allow_cache_retention:
                retention = _resolve_prompt_cache_retention(model_name)
                if retention:
                    payload["prompt_cache_retention"] = retention

        completed_resp: dict | None = None
        last_resp: dict | None = None
        opened = refused = False
        streamed_chunks: list[str] = []
        notified_ci = False
        round_t0 = time.perf_counter()

        def _on_open() -> None:
            nonlocal opened
            opened = True

        try:
            sse_kwargs: dict = {"timeout": per_request}
            if cancel_event is not None and _accepts_kwarg(_post_sse_events, "cancel_event"):
                sse_kwargs["cancel_event"] = cancel_event
            if _accepts_kwarg(_post_sse_events, "on_open"):
                sse_kwargs["on_open"] = _on_open
            sse_iter = _post_sse_events(
                OPENAI_RESPONSES_URL, payload, headers, **sse_kwargs
            )
            for event_name, data in sse_iter:
                opened = True
                if isinstance(data.get("response"), dict):
                    last_resp = data["response"]
                if _is_cancelled():
                    return
                ev = event_name or str(data.get("type") or "")
                if ev in (
                    "response.code_interpreter_call.in_progress",
                    "response.code_interpreter_call.interpreting",
                ) and not notified_ci:
                    notified_ci = True
                    yield ("tool_start", {"name": "code_interpreter", "args": {}})
                elif ev == "response.output_text.delta":
                    delta = data.get("delta")
                    if isinstance(delta, str) and delta:
                        streamed_chunks.append(delta)
                        yield ("delta", delta)
                elif ev == "response.completed":
                    resp_obj = data.get("response")
                    if isinstance(resp_obj, dict):
                        completed_resp = resp_obj
                elif ev in ("response.failed", "error"):
                    err = (
                        data.get("error")
                        or (data.get("response") or {}).get("error")
                        or (data if data.get("message") else None)
                    )
                    raise _body_error(err or "stream error")
        except AiUnavailable as exc:
            refused = not streamed_chunks and exc.kind in ("quota", "access", "refused")
            if _is_cancelled():
                return
            exc_msg = str(exc).lower()
            is_400 = getattr(exc, "status_code", None) == 400
            has_feature_retry = use_code_interpreter or (
                allow_cache_retention and "prompt_cache_retention" in payload
            )
            is_zdr_or_prev_err = (
                "previous_response_id" in exc_msg
                or "zero data" in exc_msg
                or "zdr" in exc_msg
                or ("store" in exc_msg and "false" in exc_msg)
                or ("previous" in exc_msg and "not found" in exc_msg)
            )
            # ZDR / stateless fallback: retry statelessly with accumulated input + store=False.
            if (
                not streamed_chunks
                and is_400
                and effective_prev_id is not None
                and fallback_input is not None
                and (is_zdr_or_prev_err or not has_feature_retry)
            ):
                stateless_mode = True
                yield from _stream_round(
                    model_name,
                    list(fallback_input),
                    previous_response_id=None,
                    allow_tools=allow_tools,
                    is_initial_tool_round=is_initial_tool_round,
                    use_code_interpreter=use_code_interpreter,
                    allow_cache_retention=allow_cache_retention,
                    force_store_false=True,
                    fallback_input=None,
                )
                return
            if (
                not streamed_chunks
                and is_400
                and effective_prev_id is None
                and "store" not in payload
                and is_zdr_or_prev_err
            ):
                stateless_mode = True
                yield from _stream_round(
                    model_name,
                    round_input,
                    previous_response_id=None,
                    allow_tools=allow_tools,
                    is_initial_tool_round=is_initial_tool_round,
                    use_code_interpreter=use_code_interpreter,
                    allow_cache_retention=allow_cache_retention,
                    force_store_false=True,
                    fallback_input=None,
                )
                return
            # If the selected model rejects code_interpreter or prompt_cache_retention with 400,
            # cleanly retry once without them on the SAME model so Ask Spark never degrades.
            if not streamed_chunks and is_400 and has_feature_retry:
                yield from _stream_round(
                    model_name,
                    round_input,
                    previous_response_id=effective_prev_id,
                    allow_tools=allow_tools,
                    is_initial_tool_round=is_initial_tool_round,
                    use_code_interpreter=False,
                    allow_cache_retention=False,
                    force_store_false=force_store_false,
                    fallback_input=fallback_input,
                )
                return
            raise
        finally:
            # However the stream ended, count it: OpenAI charges for an answer
            # that was stopped, cut short or dropped too.
            details = _extract_usage_details(last_resp)
            known = completed_resp is not None or details["prompt_tokens"] > 0
            if opened and (known or not refused):
                if not known:
                    # A chained request is charged for the whole conversation.
                    sent = (fallback_input if effective_prev_id else None) or effective_input
                    details = _estimate_usage_details(
                        [instructions, sent, active_tools], "".join(streamed_chunks)
                    )
                result.add_usage(model_name, details)
                _log_usage(
                    "responses_stream",
                    model_name,
                    details,
                    latency_ms=int((time.perf_counter() - round_t0) * 1000),
                )

        if _is_cancelled():
            return
        if completed_resp is None:
            raise AiUnavailable("AI stream ended without a completed response.")

        # Capture any code_interpreter stdout logs so grounding checks can trust Python math.
        ci_calls = 0
        for item in completed_resp.get("output") or []:
            if not isinstance(item, dict) or item.get("type") != "code_interpreter_call":
                continue
            ci_calls += 1
            for out_item in item.get("outputs") or []:
                if isinstance(out_item, dict):
                    log_text = out_item.get("logs") or out_item.get("text")
                    if isinstance(log_text, str) and log_text.strip():
                        result.code_interpreter_outputs.append(log_text.strip()[:4000])
        if ci_calls > 0:
            result.code_interpreter_sessions += ci_calls
            try:
                from utils.ai_telemetry import record_ai_usage

                record_ai_usage(
                    kind="code_interpreter",
                    model=model_name,
                    cost_override_usd=0.03 * ci_calls,
                )
            except Exception:  # noqa: BLE001
                pass

        output_text, fn_calls, _cites = _extract_responses_output(completed_resp)
        if not output_text and streamed_chunks:
            output_text = "".join(streamed_chunks).strip()
        resp_id = str(completed_resp.get("id") or "") or None
        yield ("_round_done", (resp_id, output_text, fn_calls))

    if _is_cancelled():
        result.stopped = "cancelled"
        yield ("result", result)
        return

    candidates = _model_candidates(reasoning=reasoning, model=model)
    model = candidates[0]
    resp_id: str | None = None
    output_text = ""
    fn_calls: list[dict] = []
    for idx, candidate in enumerate(candidates):
        if _is_cancelled():
            result.model = model
            result.stopped = "cancelled"
            yield ("result", result)
            return
        emitted_delta = False
        try:
            model = candidate
            for kind, value in _stream_round(
                model,
                list(input_items),
                previous_response_id=None,
                allow_tools=bool(resp_tools),
                is_initial_tool_round=bool(resp_tools),
            ):
                if kind == "_round_done":
                    resp_id, output_text, fn_calls = value  # type: ignore[misc]
                else:
                    if kind == "delta":
                        emitted_delta = True
                    yield (kind, value)
            if _is_cancelled():
                result.model = model
                result.stopped = "cancelled"
                yield ("result", result)
                return
            break
        except AiUnavailable as exc:
            can_next = (
                not emitted_delta
                and getattr(exc, "allow_fallback", True)
                and idx < len(candidates) - 1
            )
            _record_model_failure(model, can_next=can_next, kind="stream_chat")
            if not can_next:
                if (
                    not use_claude_stream
                    and not emitted_delta
                    and not _is_cancelled()
                    and not anthropic_text.is_spend_cap_error(exc)
                    and anthropic_text.cross_provider_failover_enabled()
                    and anthropic_text.anthropic_configured()
                ):
                    _record_provider_failover("openai", "anthropic", "stream_chat")
                    yield from _iter_claude_stream()
                    return
                raise
    result.model = model

    used = 0
    rounds = 0
    while True:
        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return
        if not fn_calls:
            result.text = output_text.strip()
            yield ("result", result)
            return
        rounds += 1
        capped = False
        tool_outputs: list[dict] = []
        round_fn_items: list[dict] = []
        calls_to_run: list[tuple[str, str, dict]] = []
        capped_call_ids: list[str] = []
        for call in fn_calls:
            if _is_cancelled():
                result.stopped = "cancelled"
                yield ("result", result)
                return
            name = call.get("name") or ""
            call_id = call.get("call_id") or ""
            raw_args = str(call.get("arguments") or "{}")
            round_fn_items.append(
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": raw_args,
                }
            )
            if used >= max_tool_calls:
                capped = True
                capped_call_ids.append(call_id)
                continue
            used += 1
            try:
                args = json.loads(raw_args)
                if not isinstance(args, dict):
                    args = {}
            except ValueError:
                args = {}
            calls_to_run.append((call_id, name, args))

        for _call_id, name, args in calls_to_run:
            if _is_cancelled():
                result.stopped = "cancelled"
                yield ("result", result)
                return
            yield ("tool_start", {"name": name, "args": args})

        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return

        batch_results = _run_tool_batch(
            calls_to_run, run_tool, parallel_tools=parallel_tools
        )

        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return

        for call_id, name, args, output, ok in batch_results:
            result.runs.append(ToolRun(name, args, output, ok))
            tool_outputs.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
            )
        if capped_call_ids:
            limit_msg = json.dumps(
                {
                    "error": "Tool call limit for this question reached. Answer from the results you have."
                }
            )
            for call_id in capped_call_ids:
                tool_outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": limit_msg,
                    }
                )

        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return

        stateless_items.extend(round_fn_items)
        stateless_items.extend(tool_outputs)

        out_of_time = (time.monotonic() - started) >= deadline_seconds
        last_round = capped or used >= max_tool_calls or rounds >= max_rounds or out_of_time
        if last_round:
            result.stopped = "deadline" if out_of_time else "tool_cap"
        next_prev_id = None if stateless_mode else resp_id
        next_input = list(stateless_items) if next_prev_id is None else tool_outputs
        try:
            for kind, value in _stream_round(
                model,
                next_input,
                previous_response_id=next_prev_id,
                allow_tools=not last_round,
                is_initial_tool_round=False,
                fallback_input=list(stateless_items),
            ):
                if kind == "_round_done":
                    resp_id, output_text, fn_calls = value  # type: ignore[misc]
                else:
                    yield (kind, value)
        except AiUnavailable:
            if _is_cancelled():
                result.stopped = "cancelled"
            else:
                _record_model_failure(model, kind="stream_chat")
                result.text = ""
                result.stopped = "error"
            yield ("result", result)
            return
        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return
        if last_round:
            result.text = output_text.strip()
            yield ("result", result)
            return


def stream_responses_chat_with_tools(
    instructions: str,
    input_items: list[dict],
    tools: list[dict],
    run_tool: Callable[[str, dict], tuple[str, bool]],
    *,
    max_tool_calls: int = 6,
    max_rounds: int = 4,
    max_tokens: int = 1500,
    timeout: float | None = None,
    deadline_seconds: float = 60.0,
    reasoning: bool = True,
    reasoning_effort: str | None = None,
    tool_reasoning_effort: str | None = "low",
    model: str | None = None,
    prompt_cache_key: str | None = None,
    on_tool_start: Callable[[str, dict], None] | None = None,
    on_text_delta: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    store: bool | None = None,
    bypass_cap: bool = False,
    parallel_tools: bool | None = None,
) -> ChatResult:
    """Callback convenience wrapper around :func:`iter_responses_chat_with_tools`."""
    final_result = ChatResult()
    for kind, value in iter_responses_chat_with_tools(
        instructions,
        input_items,
        tools,
        run_tool,
        max_tool_calls=max_tool_calls,
        max_rounds=max_rounds,
        max_tokens=max_tokens,
        timeout=timeout,
        deadline_seconds=deadline_seconds,
        reasoning=reasoning,
        reasoning_effort=reasoning_effort,
        tool_reasoning_effort=tool_reasoning_effort,
        model=model,
        prompt_cache_key=prompt_cache_key,
        cancel_event=cancel_event,
        store=store,
        bypass_cap=bypass_cap,
        parallel_tools=parallel_tools,
    ):
        if kind == "tool_start" and on_tool_start is not None and isinstance(value, dict):
            on_tool_start(str(value.get("name") or ""), dict(value.get("args") or {}))
        elif kind == "delta" and on_text_delta is not None and isinstance(value, str):
            on_text_delta(value)
        elif kind == "result" and isinstance(value, ChatResult):
            final_result = value
    return final_result


def _extract_message_text(body: dict) -> str:
    """Pull ``choices[0].message.content`` out of an OpenAI response.

    Raises :class:`AiUnavailable` if the shape isn't what we expect (e.g.
    OpenAI returned an ``error`` object, or an empty completion).
    """
    if not isinstance(body, dict):
        raise AiUnavailable("AI service returned an unexpected response.")

    # OpenAI surfaces problems as a top-level ``error`` object. Lift its
    # message (which is safe — it describes the request, not the key).
    err = body.get("error")
    if err:
        raise _body_error(err)

    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AiUnavailable("AI service returned no completion.")

    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise AiUnavailable("AI service returned an empty completion.")

    return content.strip()


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        secs = float(str(raw).strip())
    except ValueError:
        return None
    if secs <= 0:
        return None
    return min(secs, 10.0)


def _retry_delay(
    attempt: int,
    retry_after: float | None,
    remaining_budget: float | None,
) -> float | None:
    """Compute bounded exponential backoff (with jitter) for retry ``attempt``."""
    base = retry_after if retry_after is not None else (0.4 * (2**attempt) + random.uniform(0.0, 0.25))
    if remaining_budget is not None:
        if remaining_budget <= 0.75:
            return None
        return max(0.05, min(base, remaining_budget - 0.5))
    return base


def _post_json(url: str, payload: dict, headers: dict, *, timeout: float) -> dict:
    """POST ``payload`` as JSON and return the decoded JSON response.

    Uses a shared connection-pooled ``requests.Session`` and retries transient
    429 / 5xx / timeout / connection errors with exponential backoff (respecting
    ``Retry-After`` and the caller's ``timeout`` budget) on the SAME model.
    Falls back to stdlib ``urllib.request`` if ``requests`` isn't importable.
    Any transport / decode error is re-raised as :class:`AiUnavailable` with a
    short reason — the raw exception (which could embed request details) is
    never surfaced.
    """
    try:
        import requests  # noqa: PLC0415 — optional, prefer-if-present
    except ImportError:
        return _post_json_urllib(url, payload, headers, timeout=timeout)

    session = _http_session()
    budget_end = time.monotonic() + max(float(timeout), 1.0)
    last_exc: AiUnavailable | None = None

    for attempt in range(_MAX_HTTP_RETRIES + 1):
        remaining = budget_end - time.monotonic()
        attempt_timeout = max(0.5, min(float(timeout), remaining)) if attempt > 0 else timeout
        try:
            response = session.post(
                url, json=payload, headers=headers, timeout=attempt_timeout
            )
        except requests.exceptions.Timeout as exc:
            last_exc = AiUnavailable(
                "AI service timed out.", retryable=True, allow_fallback=False, timed_out=True
            )
            delay = _retry_delay(attempt, None, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc from exc
        except requests.exceptions.ConnectionError as exc:
            last_exc = AiUnavailable(
                "AI service request failed.", retryable=True, allow_fallback=False
            )
            delay = _retry_delay(attempt, None, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc from exc
        except requests.exceptions.RequestException as exc:
            raise AiUnavailable(
                "AI service request failed.", retryable=True, allow_fallback=False
            ) from exc

        if response.status_code in _RETRYABLE_STATUS_CODES:
            last_exc = _http_error(
                response.status_code, response.text, retryable=True, allow_fallback=False
            )
            if last_exc.kind == "quota":
                raise last_exc  # asking again can't bring credits back
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            delay = _retry_delay(attempt, retry_after, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc

        if response.status_code >= 400:
            raise _http_error(
                response.status_code,
                response.text,
                allow_fallback=response.status_code not in (401, 403),
            )

        try:
            return response.json()
        except ValueError as exc:
            # A web page in place of an answer: the service is not well.
            raise AiUnavailable(
                "AI service returned invalid JSON.", code="server_error"
            ) from exc

    assert last_exc is not None
    raise last_exc


def _post_json_urllib(
    url: str, payload: dict, headers: dict, *, timeout: float
) -> dict:
    """Stdlib fallback for :func:`_post_json` (no ``requests`` available)."""
    import urllib.error
    import urllib.request

    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8")
        except Exception:
            detail = ""
        raise _http_error(
            exc.code, detail, retryable=exc.code in _RETRYABLE_STATUS_CODES
        ) from exc
    except urllib.error.URLError as exc:
        # Covers timeouts (reason is a socket.timeout) and DNS/connection
        # failures. Don't echo the reason verbatim — keep it generic.
        raise AiUnavailable("AI service request failed.", retryable=True) from exc

    try:
        return json.loads(raw)
    except ValueError as exc:
        raise AiUnavailable(
            "AI service returned invalid JSON.", code="server_error"
        ) from exc


def _http_error_reason(status_code: int, raw_body: str) -> str:
    """Build a short, key-safe reason string from an HTTP error response.

    Tries to lift OpenAI's ``error.message`` (which describes the request,
    not the credential) out of the JSON body; falls back to the bare
    status code. Never includes request headers, so the key can't leak.
    """
    message = ""
    try:
        body = json.loads(raw_body) if raw_body else {}
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            message = err.get("message") or ""
        elif isinstance(err, str):
            message = err
    except ValueError:
        message = ""
    if message:
        return f"AI service error (HTTP {status_code}): {message}"
    return f"AI service error (HTTP {status_code})."


def _embedding_model() -> str:
    return (
        getattr(settings, "OPENAI_EMBEDDING_MODEL", "") or ""
    ).strip() or DEFAULT_EMBEDDING_MODEL


def embed_texts(
    texts: list[str],
    *,
    model: str | None = None,
    dimensions: int | None = None,
    timeout: float = 15.0,
    bypass_cap: bool = False,
) -> tuple[list[list[float]], str]:
    """Generate OpenAI semantic embeddings for ``texts`` (``text-embedding-3-small``).

    When ``dimensions`` is provided (e.g. ``512``) on a ``text-embedding-3-*``
    model, requests compact Matryoshka vectors. Keeps ``dimensions=None`` by
    default so existing 1536-dim stored vectors stay compatible.
    """
    cleaned = [" ".join((t or "").split())[:6000] for t in texts]
    if not cleaned:
        return [], (model or _embedding_model())
    headers = _auth_headers(bypass_cap=bypass_cap)
    chosen_model = (model or _embedding_model()).strip() or DEFAULT_EMBEDDING_MODEL
    payload: dict = {
        "model": chosen_model,
        "input": cleaned,
    }
    if dimensions is not None and chosen_model.lower().startswith("text-embedding-3-"):
        payload["dimensions"] = max(64, min(3072, int(dimensions)))
    t0 = time.perf_counter()
    body = _post_json(
        OPENAI_EMBEDDINGS_URL,
        payload,
        headers,
        timeout=timeout,
    )
    _log_usage(
        "embeddings",
        chosen_model,
        _extract_usage_details(body),
        latency_ms=int((time.perf_counter() - t0) * 1000),
    )
    if not isinstance(body, dict):
        raise AiUnavailable("AI embeddings service returned an unexpected response.")
    if body.get("error"):
        err = body["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise AiUnavailable(f"AI embeddings error: {msg or 'unknown error'}")
    rows = body.get("data")
    if not isinstance(rows, list) or len(rows) != len(cleaned):
        raise AiUnavailable("AI embeddings response size mismatch.")
    ordered = sorted(rows, key=lambda r: int(r.get("index", 0)))
    vectors: list[list[float]] = []
    for row in ordered:
        emb = row.get("embedding")
        if not isinstance(emb, list) or not emb:
            raise AiUnavailable("AI embeddings response missing vector.")
        vectors.append([float(v) for v in emb])
    return vectors, str(body.get("model") or chosen_model)


def embed_text(
    text: str,
    *,
    model: str | None = None,
    dimensions: int | None = None,
    timeout: float = 12.0,
    bypass_cap: bool = False,
) -> tuple[list[float] | None, str]:
    """Best-effort single-text embedding; returns ``(None, model)`` on any error."""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return None, (model or _embedding_model())
    try:
        kwargs: dict = {"model": model, "timeout": timeout}
        if dimensions is not None:
            kwargs["dimensions"] = dimensions
        if bypass_cap:
            kwargs["bypass_cap"] = True
        vectors, used_model = embed_texts([cleaned], **kwargs)
        return (vectors[0] if vectors else None), used_model
    except AiUnavailable:
        return None, (model or _embedding_model())


def cosine_similarity(a: list[float] | None, b: list[float] | None) -> float:
    """Cosine similarity in ``[-1.0, 1.0]`` for two equal-length float vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    import math

    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        norm_a += fx * fx
        norm_b += fy * fy
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


# ─── Track E/F Unified Responses, Multi-Vision, PDF, Moderation & Batch APIs ───


def generate_responses_json(
    system: str,
    user: str,
    *,
    schema: dict,
    max_tokens: int = 2000,
    small: bool = False,
    reasoning: bool = False,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    store: bool | None = None,
    bypass_cap: bool = False,
) -> dict | None:
    """Unified ``/v1/responses`` structured JSON helper with ``store=False`` privacy
    default and 24h prompt cache retention."""
    headers = _auth_headers(bypass_cap=bypass_cap)

    def _ask(model_name: str) -> dict:
        effort = _resolve_model_effort(
            model_name, explicit_effort=reasoning_effort, small=small
        )
        payload: dict = {
            "model": model_name,
            "instructions": system,
            "input": user,
            "max_output_tokens": _completion_cap(max_tokens, effort=effort),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "responses_json",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": effort}
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="resp_json",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
            store=store,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL, payload, headers, timeout=timeout
        )
        _log_usage(
            "responses_json",
            model_name,
            _extract_usage_details(body),
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        output_text, _calls, _cites = _extract_responses_output(body)
        if not output_text:
            raise AiUnavailable("AI responses call returned an empty response.")
        parsed = json.loads(output_text)
        if not isinstance(parsed, dict):
            raise ValueError("responses JSON was not an object")
        return parsed

    try:
        return _with_model_fallback(_ask, small=small, reasoning=reasoning)
    except Exception:
        return None


def generate_multi_vision_json(
    system: str,
    user: str,
    *,
    images: Sequence[tuple[bytes, str]],
    schema: dict,
    max_tokens: int = 900,
    small: bool = False,
    detail: str = "low",
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    timeout: float = 35.0,
    max_images: int = 6,
    meta: dict | None = None,
    bypass_cap: bool = False,
) -> dict | None:
    """Analyze multiple images together in ONE OpenAI Responses API call
    (multi-page receipts, holistic recap QA, cross-photo consistency).

    Only the configured model is asked (see :func:`_read_photo`). ``meta``,
    when given, gets ``error_kind`` when the read failed."""
    headers = _auth_headers(bypass_cap=bypass_cap)
    valid_images = [
        _normalize_vision_image(raw, ct)
        for raw, ct in images
        if raw
    ][: max(1, min(8, int(max_images or 6)))]
    if not valid_images:
        return None
    clean_detail = (detail or "low").strip().lower()
    if clean_detail not in _VALID_VISION_DETAILS:
        clean_detail = "low"
    content: list[dict] = [{"type": "input_text", "text": user}]
    for raw, mime in valid_images:
        data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        content.append(
            {
                "type": "input_image",
                "image_url": data_url,
                "detail": clean_detail,
            }
        )
    def _ask(model_name: str) -> dict:
        effort = _resolve_model_effort(
            model_name, explicit_effort=reasoning_effort, small=small
        )
        payload: dict = {
            "model": model_name,
            "instructions": system,
            "input": [{"role": "user", "content": content}],
            "max_output_tokens": _completion_cap(max_tokens, effort=effort),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "multi_vision_json",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": effort}
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="multi_vis",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL, payload, headers, timeout=timeout
        )
        _log_usage(
            "multi_vision",
            model_name,
            _extract_usage_details(body),
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        output_text, _calls, _cites = _extract_responses_output(body)
        if not output_text:
            raise AiUnavailable("AI multi-vision returned an empty response.")
        parsed = json.loads(output_text)
        if not isinstance(parsed, dict):
            raise ValueError("multi-vision JSON was not an object")
        return parsed

    return _read_photo(_ask, small=small, meta=meta, what="multi-photo")


def generate_document_json(
    system: str,
    user: str,
    *,
    file_bytes: bytes,
    filename: str = "document.pdf",
    content_type: str = "application/pdf",
    schema: dict,
    max_tokens: int = 800,
    small: bool = False,
    detail: str = "high",
    reasoning_effort: str | None = "low",
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
    timeout: float = 35.0,
    bypass_cap: bool = False,
) -> dict | None:
    """Analyze either a native PDF (via Responses ``input_file``) or an image
    (via ``input_image``) with strict JSON schema output & ``store=False``."""
    headers = _auth_headers(bypass_cap=bypass_cap)
    if not file_bytes:
        return None
    ct = (content_type or "").split(";")[0].strip().lower()
    is_pdf = ct == "application/pdf" or file_bytes[:5] == b"%PDF-" or (filename or "").lower().endswith(".pdf")
    b64 = base64.b64encode(file_bytes).decode("ascii")
    if is_pdf:
        safe_name = (filename or "document.pdf").strip()[:120] or "document.pdf"
        if not safe_name.lower().endswith(".pdf"):
            safe_name += ".pdf"
        media_block: dict = {
            "type": "input_file",
            "filename": safe_name,
            "file_data": f"data:application/pdf;base64,{b64}",
        }
    else:
        mime = ct if ct.startswith("image/") else "image/jpeg"
        clean_detail = detail if detail in _VALID_VISION_DETAILS else "high"
        media_block = {
            "type": "input_image",
            "image_url": f"data:{mime};base64,{b64}",
            "detail": clean_detail,
        }

    def _ask(model_name: str) -> dict:
        effort = _resolve_model_effort(
            model_name, explicit_effort=reasoning_effort, small=small
        )
        payload: dict = {
            "model": model_name,
            "instructions": system,
            "input": [
                {
                    "role": "user",
                    "content": [
                        media_block,
                        {"type": "input_text", "text": user},
                    ],
                }
            ],
            "max_output_tokens": _completion_cap(max_tokens, effort=effort),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "document_json",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": effort}
        _apply_cache_and_privacy(
            payload,
            model_name=model_name,
            kind="doc_vis",
            system_seed=system,
            prompt_cache_key=prompt_cache_key,
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL, payload, headers, timeout=timeout
        )
        _log_usage(
            "document_vision",
            model_name,
            _extract_usage_details(body),
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        output_text, _calls, _cites = _extract_responses_output(body)
        if not output_text:
            raise AiUnavailable("AI document vision returned an empty response.")
        parsed = json.loads(output_text)
        if not isinstance(parsed, dict):
            raise ValueError("document vision JSON was not an object")
        return parsed

    try:
        return _with_model_fallback(_ask, small=small)
    except Exception:
        return None


def extract_pdf_text_responses(
    pdf_bytes: bytes,
    *,
    filename: str = "document.pdf",
    max_tokens: int = 4000,
    service_tier: str | None = "flex",
    timeout: float = 45.0,
    bypass_cap: bool = False,
) -> str:
    """Extract structured plain text, tables, nutrition panels, and talking points
    from visual/scanned brand PDFs via Responses API ``input_file``."""
    if not pdf_bytes or len(pdf_bytes) > 10 * 1024 * 1024:
        return ""
    if not (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        return ""
    headers = _auth_headers(bypass_cap=bypass_cap)
    safe_name = (filename or "document.pdf").strip()[:120] or "document.pdf"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"
    b64 = base64.b64encode(pdf_bytes).decode("ascii")
    system = (
        "Extract all readable product information from this brand PDF document "
        "into clean, factual plain text. Preserve product names, flavors, nutrition "
        "facts, ingredients, allergens, caffeine/sugar/calorie counts, pricing/MSRP, "
        "talking points, and tables as concise readable lines. Do not invent facts."
    )

    def _ask(model_name: str) -> str:
        payload: dict = {
            "model": model_name,
            "instructions": system,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_file",
                            "filename": safe_name,
                            "file_data": f"data:application/pdf;base64,{b64}",
                        },
                        {
                            "type": "input_text",
                            "text": "Extract the full readable text and tables from this PDF.",
                        },
                    ],
                }
            ],
            "max_output_tokens": _completion_cap(max_tokens),
        }
        if _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": "low"}
        _apply_cache_and_privacy(
            payload, model_name=model_name, kind="pdf_extract", system_seed=system
        )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        t0 = time.perf_counter()
        _LAST_EFFECTIVE_TIER.set(_UNSET)
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL, payload, headers, timeout=timeout
        )
        _log_usage(
            "pdf_extract",
            model_name,
            _extract_usage_details(body),
            service_tier=_effective_service_tier(body, tier),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        text, _calls, _cites = _extract_responses_output(body)
        return text.strip()

    try:
        return _with_model_fallback(_ask, small=True)
    except Exception:
        return ""


def moderate_content(
    *,
    text: str | None = None,
    image_bytes: bytes | None = None,
    content_type: str = "image/jpeg",
    timeout: float = 10.0,
    bypass_cap: bool = False,
) -> dict:
    """Free multimodal safety gate via OpenAI ``omni-moderation-latest``.

    Fail-open: returns ``{"flagged": False, "categories": [], "checked": False}``
    when disabled, unconfigured, or on upstream error so legitimate uploads never fail.
    """
    unscreened = {"flagged": False, "categories": [], "checked": False}
    if not bool(getattr(settings, "OPENAI_MODERATION_ENABLED", True)):
        return unscreened
    if not (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        return unscreened

    inputs: list[dict] = []
    clean_text = (text or "").strip()
    if clean_text:
        inputs.append({"type": "text", "text": clean_text[:4000]})
    if image_bytes:
        mime = content_type if (content_type or "").startswith("image/") else "image/jpeg"
        b64 = base64.b64encode(image_bytes).decode("ascii")
        inputs.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
        )
    if not inputs:
        return unscreened

    try:
        headers = _auth_headers(bypass_cap=bypass_cap)
        t0 = time.perf_counter()
        session = _http_session()
        resp = session.post(
            OPENAI_MODERATIONS_URL,
            json={"model": DEFAULT_MODERATION_MODEL, "input": inputs},
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            return unscreened
        body = resp.json()
        _log_usage(
            "moderation",
            DEFAULT_MODERATION_MODEL,
            {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0},
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list) or not results:
            return unscreened
        first = results[0] if isinstance(results[0], dict) else {}
        flagged = bool(first.get("flagged"))
        cats_obj = first.get("categories") if isinstance(first.get("categories"), dict) else {}
        cats = sorted(str(k) for k, v in cats_obj.items() if v)
        return {"flagged": flagged, "categories": cats, "checked": True}
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("openai moderation skipped", exc_info=True)
        return unscreened


# ─── OpenAI Batch API (/v1/batches) — 50% off overnight bulk backfills ───


def build_batch_jsonl(requests_list: Sequence[dict]) -> bytes:
    """Serialize OpenAI Batch API request envelopes into UTF-8 JSONL bytes.

    Each item should contain ``custom_id``, ``method`` (default ``POST``),
    ``url`` (default ``/v1/chat/completions``), and ``body`` (payload dict).
    """
    lines: list[str] = []
    for idx, item in enumerate(requests_list):
        envelope = {
            "custom_id": str(item.get("custom_id") or f"req-{idx}"),
            "method": str(item.get("method") or "POST"),
            "url": str(item.get("url") or "/v1/chat/completions"),
            "body": dict(item.get("body") or {}),
        }
        lines.append(json.dumps(envelope, separators=(",", ":")))
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def upload_batch_file(
    jsonl_bytes: bytes,
    *,
    filename: str = "spark-batch.jsonl",
    timeout: float = 30.0,
    bypass_cap: bool = False,
) -> str:
    """Upload a JSONL batch file via ``POST /v1/files`` (purpose=``batch``)."""
    headers = _auth_headers(bypass_cap=bypass_cap)
    auth_only = {"Authorization": headers["Authorization"]}
    body = _post_multipart(
        OPENAI_FILES_URL,
        {"purpose": "batch"},
        ("file", filename, jsonl_bytes, "application/jsonl"),
        auth_only,
        timeout=timeout,
    )
    file_id = str(body.get("id") or "").strip() if isinstance(body, dict) else ""
    if not file_id:
        raise AiUnavailable("OpenAI Files API did not return a file id.")
    return file_id


def create_batch(
    input_file_id: str,
    *,
    endpoint: str = "/v1/chat/completions",
    completion_window: str = "24h",
    metadata: dict[str, str] | None = None,
    timeout: float = 20.0,
    bypass_cap: bool = False,
) -> dict:
    """Submit an asynchronous 24h OpenAI Batch job (50% cost reduction)."""
    headers = _auth_headers(bypass_cap=bypass_cap)
    payload: dict = {
        "input_file_id": input_file_id,
        "endpoint": endpoint,
        "completion_window": completion_window,
    }
    if metadata:
        payload["metadata"] = {str(k)[:64]: str(v)[:512] for k, v in list(metadata.items())[:16]}
    return _post_json(OPENAI_BATCHES_URL, payload, headers, timeout=timeout)


def get_batch(batch_id: str, *, timeout: float = 15.0, bypass_cap: bool = False) -> dict:
    """Fetch current OpenAI Batch job status via ``GET /v1/batches/{id}``."""
    headers = _auth_headers(bypass_cap=bypass_cap)
    session = _http_session()
    try:
        resp = session.get(
            f"{OPENAI_BATCHES_URL}/{batch_id}",
            headers=headers,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        raise AiUnavailable("AI batch status request failed.", retryable=True) from exc
    if resp.status_code >= 400:
        raise AiUnavailable(
            _http_error_reason(resp.status_code, resp.text),
            status_code=resp.status_code,
        )
    return resp.json()


def download_file_content(
    file_id: str, *, timeout: float = 30.0, bypass_cap: bool = False
) -> bytes:
    """Download completed batch output JSONL via ``GET /v1/files/{id}/content``."""
    headers = _auth_headers(bypass_cap=bypass_cap)
    session = _http_session()
    try:
        resp = session.get(
            f"{OPENAI_FILES_URL}/{file_id}/content",
            headers={"Authorization": headers["Authorization"]},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        raise AiUnavailable("AI file download failed.", retryable=True) from exc
    if resp.status_code >= 400:
        raise AiUnavailable(
            _http_error_reason(resp.status_code, resp.text),
            status_code=resp.status_code,
        )
    return resp.content


# ─── OpenAI Text-to-Speech (/v1/audio/speech) ───────────────────────────

_ALLOWED_TTS_VOICES = frozenset(
    {"alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse"}
)


def _speech_models() -> list[str]:
    """Open models that return an audio file, in the order to try them.

    Empty from January 6, 2027. OpenAI's named replacement
    (gpt-realtime-2.1-mini) only talks over a live connection, so nothing
    takes over making the file. ``OPENAI_TTS_MODEL`` is the way to name one
    if OpenAI adds it to ``/v1/audio/speech``.
    """
    return _open_models(
        [getattr(settings, "OPENAI_TTS_MODEL", "") or "", DEFAULT_TTS_MODEL, "tts-1"]
    )


def speech_audio_available() -> bool:
    """True while Spark can make a spoken clip, so a page can hide its button."""
    return bool((getattr(settings, "OPENAI_API_KEY", "") or "").strip() and _speech_models())


def generate_speech_audio(
    text: str,
    *,
    voice: str | None = None,
    model: str | None = None,
    instructions: str | None = None,
    response_format: str = "mp3",
    timeout: float = 30.0,
    bypass_cap: bool = False,
) -> bytes:
    """Synthesize spoken MP3 audio via OpenAI ``POST /v1/audio/speech``.

    Raises :class:`AiUnavailable` without a request once no model that makes
    audio files is open (see :func:`_speech_models`)."""
    clean = " ".join((text or "").split())[:4000]
    if not clean:
        raise AiUnavailable("No script text provided for speech synthesis.")
    headers = _auth_headers(bypass_cap=bypass_cap)
    models = _open_models([model, *_speech_models()])
    if not models:
        raise AiUnavailable("Audio briefs are no longer available.", allow_fallback=False)
    chosen_model = models[0]
    raw_voice = (voice or DEFAULT_TTS_VOICE or "coral").strip().lower()
    chosen_voice = raw_voice if raw_voice in _ALLOWED_TTS_VOICES else DEFAULT_TTS_VOICE
    payload: dict = {
        "model": chosen_model,
        "voice": chosen_voice,
        "input": clean,
        "response_format": response_format or "mp3",
    }
    if instructions and chosen_model.startswith("gpt-4o"):
        payload["instructions"] = " ".join(instructions.split())[:500]

    session = _http_session()
    t0 = time.perf_counter()
    try:
        resp = session.post(
            OPENAI_AUDIO_SPEECH_URL,
            headers=headers,
            json=payload,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        raise AiUnavailable("Audio brief generation failed.", retryable=True) from exc
    if resp.status_code >= 400:
        # Retry once on tts-1 if gpt-4o-mini-tts is unavailable on the account
        if "tts-1" in models[1:] and resp.status_code in (400, 404):
            fallback_payload = {
                "model": "tts-1",
                "voice": chosen_voice if chosen_voice in {"alloy", "echo", "fable", "onyx", "nova", "shimmer"} else "nova",
                "input": clean,
                "response_format": response_format or "mp3",
            }
            resp = session.post(
                OPENAI_AUDIO_SPEECH_URL,
                headers=headers,
                json=fallback_payload,
                timeout=timeout,
            )
            chosen_model = "tts-1"
    if resp.status_code >= 400:
        raise _http_error(resp.status_code, resp.text)
    audio_bytes = resp.content or b""
    if not audio_bytes:
        raise AiUnavailable("Speech synthesis returned empty audio.")
    est_tokens = max(1, len(clean) // 4)
    _log_usage(
        "tts",
        chosen_model,
        {
            "prompt_tokens": est_tokens,
            "completion_tokens": est_tokens,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
        },
        latency_ms=int((time.perf_counter() - t0) * 1000),
    )
    return audio_bytes


# ─── OpenAI Realtime WebRTC Client Secrets (/v1/realtime/client_secrets) ─


def create_realtime_client_secret(
    *,
    instructions: str,
    model: str | None = None,
    voice: str | None = None,
    language: str = "en",
    tools: list[dict] | None = None,
    timeout: float = 15.0,
    bypass_cap: bool = False,
) -> dict:
    """Mint a short-lived ephemeral client secret for browser WebRTC Realtime audio.

    Never exposes the server's ``OPENAI_API_KEY`` to the client. ``language``
    is the language the person will speak. A second model writes out what they
    say. When OpenAI refuses the new pair, the older writer and then the older
    live model are tried until they close.
    """
    headers = _auth_headers(bypass_cap=bypass_cap)
    models = _open_models(
        [
            model,
            getattr(settings, "OPENAI_REALTIME_MODEL", "") or "",
            DEFAULT_REALTIME_MODEL,
            _LEGACY_REALTIME_MODEL,
        ]
    )
    raw_voice = (voice or DEFAULT_TTS_VOICE or "coral").strip().lower()
    chosen_voice = raw_voice if raw_voice in _ALLOWED_TTS_VOICES else DEFAULT_TTS_VOICE

    def _mint(model_name: str, writer: str) -> dict:
        transcription: dict = {"model": writer}
        if writer == DEFAULT_TRANSCRIBE_MODEL:
            transcription["languages"] = [language]
        session_cfg: dict = {
            "type": "realtime",
            "model": model_name,
            "instructions": (instructions or "").strip()[:6000],
            "audio": {
                "input": {
                    "transcription": transcription,
                    "turn_detection": {"type": "server_vad", "create_response": True},
                },
                "output": {"voice": chosen_voice},
            },
        }
        if tools:
            session_cfg["tools"] = tools
        return _post_json(
            OPENAI_REALTIME_CLIENT_SECRETS_URL,
            {"session": session_cfg},
            headers,
            timeout=timeout,
        )

    t0 = time.perf_counter()
    writers = _open_models([DEFAULT_TRANSCRIBE_MODEL, "gpt-4o-mini-transcribe"])
    pairs = [(name, writer) for name in models for writer in writers]
    body: dict = {}
    chosen_model = ""
    for idx, (chosen_model, writer) in enumerate(pairs):
        try:
            body = _mint(chosen_model, writer)
            break
        except AiUnavailable as exc:
            turned_down = exc.kind in ("access", "refused") and exc.allow_fallback
            if not turned_down or idx == len(pairs) - 1:
                raise
            logger.warning("live voice refused model=%s writer=%s: %s", chosen_model, writer, exc)
    _log_usage(
        "realtime_token",
        chosen_model,
        {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0},
        latency_ms=int((time.perf_counter() - t0) * 1000),
    )
    secret_val = str(
        body.get("value")
        or (body.get("client_secret") or {}).get("value")
        or ""
    ).strip()
    expires_at = (
        body.get("expires_at")
        or (body.get("client_secret") or {}).get("expires_at")
    )
    if not secret_val:
        raise AiUnavailable("OpenAI Realtime did not return an ephemeral token.")
    return {
        "clientSecret": secret_val,
        "expiresAt": expires_at,
        "model": chosen_model,
        "voice": chosen_voice,
    }
