"""Thin OpenAI Chat Completions client for short generated copy.

A single helper — :func:`generate_summary` — that POSTs a system+user
prompt to the OpenAI Chat Completions REST endpoint and returns the
assistant's text. It is deliberately tiny: no streaming, no SDK.
:func:`chat_with_tools` adds function tools with strict schemas, a cap on
tool calls per turn and a deadline (brand chat, ``brand_chat.service``). The only consumer today is the on-demand campaign-report
executive summary (``recaps.report_types.campaignReportAiSummary``), but
the signature is generic so other "write me a paragraph" features can
reuse it.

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
import hashlib
import json
import logging
import random
import threading
import time
from collections.abc import Iterator, Sequence
from typing import Callable, TypeVar

from django.conf import settings

logger = logging.getLogger(__name__)

OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"

# Generous enough for the model to "think" + return 2–3 short paragraphs,
# tight enough that a hung upstream can't wedge the request loop.
DEFAULT_TIMEOUT_SECONDS = 30.0

# Known-good fallback model: a standard chat model available on essentially
# every account, used when the configured model is unavailable OR doesn't
# support a requested feature (e.g. structured outputs).
_FALLBACK_MODEL = "gpt-4o-mini"

# Transient HTTP errors retried with exponential backoff on the SAME model
# (instead of silently downgrading GPT-6 to gpt-4o-mini on transient blips).
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_HTTP_RETRIES = 2
_VALID_VISION_DETAILS = frozenset({"low", "high", "auto"})

# Thread-safe connection-pooled requests.Session shared across OpenAI calls.
_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None

# Reasoning models (the GPT-5 and GPT-6 families) spend part of
# ``max_completion_tokens`` thinking before they write. A small cap, sized
# for the visible answer alone, can be used up before any text comes back,
# which reads as an empty completion and drops the call to the fallback
# model. The cap is a ceiling, not a spend: short answers still cost what
# they use.
_MIN_COMPLETION_TOKENS = 4000

_T = TypeVar("_T")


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


def _completion_cap(max_tokens: int) -> int:
    """The completion ceiling to send: never below the reasoning floor."""
    return max(int(max_tokens), _MIN_COMPLETION_TOKENS)


def _supports_reasoning_effort(model_name: str) -> bool:
    """True when the target OpenAI model accepts ``reasoning_effort``."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4"))


def _supports_prompt_cache_key(model_name: str) -> bool:
    """True when the target OpenAI model supports ``prompt_cache_key`` routing."""
    m = (model_name or "").strip().lower()
    return m.startswith(("gpt-6", "gpt-5"))


def _supports_service_tier(model_name: str) -> bool:
    """True when the target OpenAI model supports ``service_tier='flex'``."""
    m = (model_name or "").strip().lower()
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


def _log_usage(
    kind: str,
    model_name: str,
    details: dict[str, int],
    *,
    service_tier: str | None = None,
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


class AiUnavailable(Exception):
    """Raised when the AI text service is unconfigured or the call fails.

    Carries a short, user-safe message (no key, no stack trace) suitable
    for surfacing straight to the client as a degradation reason.
    ``allow_fallback=False`` marks transient rate-limit / 5xx / timeout /
    auth errors so :func:`_with_model_fallback` does not silently downgrade
    a configured flagship model to ``gpt-4o-mini``.
    """

    def __init__(
        self,
        message: str = "",
        *,
        retryable: bool = False,
        status_code: int | None = None,
        allow_fallback: bool = True,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.allow_fallback = allow_fallback


def _auth_headers() -> dict:
    """Build the OpenAI request headers, raising if the key is unset.

    Centralises the one place the API key is read so the
    :class:`AiUnavailable` "not configured" guard is identical for every
    caller. The Authorization header is built here and never echoed back.
    """
    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if not api_key:
        raise AiUnavailable(
            "OpenAI is not configured (set OPENAI_API_KEY).",
            allow_fallback=False,
        )
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _configured_model() -> str:
    """The configured chat model, defaulting to the known-good fallback."""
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


def _model_candidates(*, small: bool = False, reasoning: bool = False) -> list[str]:
    """Ordered, deduplicated model chain for fallback resolution."""
    if reasoning:
        raw = [_reasoning_model(), _configured_model(), _FALLBACK_MODEL]
    elif small:
        raw = [_small_model(), _FALLBACK_MODEL]
    else:
        raw = [_configured_model(), _FALLBACK_MODEL]
    seen: set[str] = set()
    out: list[str] = []
    for m in raw:
        clean = (m or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _with_model_fallback(
    ask: Callable[[str], _T],
    *,
    small: bool = False,
    reasoning: bool = False,
) -> _T:
    """Run ``ask(model)`` down the candidate chain until one succeeds.

    Transient HTTP errors (429/5xx/timeouts with ``allow_fallback=False``)
    are retried inside :func:`_post_json` on the SAME model and propagated
    immediately if retries are exhausted — they never silently downgrade a
    configured GPT-6 model to :data:`_FALLBACK_MODEL`. Model-unavailability
    errors (e.g. 404 model_not_found, 400 unsupported feature, empty
    completion) walk the chain cleanly.
    """
    candidates = _model_candidates(small=small, reasoning=reasoning)
    last_exc: AiUnavailable | None = None
    for idx, model_name in enumerate(candidates):
        try:
            return ask(model_name)
        except AiUnavailable as exc:
            last_exc = exc
            if not getattr(exc, "allow_fallback", True) or idx == len(candidates) - 1:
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
    """POST ``payload`` via :func:`_post_json`, transparently retrying once
    without ``service_tier='flex'`` if OpenAI rejects or throttles flex."""
    try:
        return _post_json(url, payload, headers, timeout=timeout)
    except AiUnavailable as exc:
        if payload.get("service_tier") != "flex":
            raise
        msg = str(exc).lower()
        status = getattr(exc, "status_code", None)
        if status in (400, 404, 422, 429, 503) or "service_tier" in msg or "flex" in msg:
            fallback_payload = dict(payload)
            fallback_payload.pop("service_tier", None)
            logger.info(
                "openai flex tier rejected/throttled (status=%s); retrying auto tier",
                status,
            )
            return _post_json(url, fallback_payload, headers, timeout=timeout)
        raise


def _chat_messages(system: str, user: str) -> list[dict]:
    """The standard two-message system+user chat payload."""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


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
) -> str:
    """Generate a short piece of text from a system + user prompt.

    Args:
        system: The system prompt (role/persona + constraints).
        user: The user prompt (the actual content to summarize).
        max_tokens: Cap on the completion length.

    Returns:
        The assistant message text (stripped).

    Raises:
        AiUnavailable: If ``OPENAI_API_KEY`` is unset, or the HTTP call /
            response parsing fails for any reason. The message is always
            safe to show a user — it never contains the API key.
    """
    headers = _auth_headers()
    effective_effort = reasoning_effort or ("low" if small else None)

    def _ask(model_name: str) -> str:
        # Use ``max_completion_tokens`` (not the deprecated ``max_tokens``)
        # and omit ``temperature`` so the SAME call works for both standard
        # chat models (gpt-4o-mini) and the newer GPT-5 / GPT-6 reasoning family,
        # which reject ``max_tokens`` and any non-default temperature.
        payload = {
            "model": model_name,
            "messages": _chat_messages(system, user),
            "max_completion_tokens": _completion_cap(max_tokens),
        }
        if effective_effort and _supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effective_effort
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="sum", system_seed=system
            )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        _log_usage("summary", model_name, _extract_usage_details(body), service_tier=tier)
        return _extract_message_text(body)

    return _with_model_fallback(_ask, small=small, reasoning=reasoning)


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
            ``OPENAI_API_KEY``). Every OTHER failure — an HTTP/model error, a
            model that doesn't support ``json_schema``, or unparseable JSON —
            is swallowed and the call FALLS BACK to plain
            :func:`generate_summary`, returning ``(text, None)``. The text
            answer must always work; the chart is a bonus.
    """
    # Read the key up front so a genuinely-unconfigured service raises
    # AiUnavailable *before* we attempt (and then swallow) the structured
    # call — otherwise the fallback would just re-raise the same error.
    headers = _auth_headers()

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
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="ans", system_seed=system
            )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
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
            service_tier=tier,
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
        # ANY structured-path failure (HTTP/model error incl. a model that
        # rejects json_schema, empty completion, bad/garbled JSON) degrades
        # to the plain text answer. We deliberately catch broadly — the text
        # answer MUST always work. AiUnavailable from the *unconfigured*
        # guard already raised above, before we got here, so it still
        # propagates; only mid-flight failures land in this fallback.
        return (
            generate_summary(
                system,
                user,
                max_tokens=max_tokens,
                reasoning=reasoning,
                service_tier=service_tier,
                prompt_cache_key=prompt_cache_key,
            ),
            None,
        )


def generate_json(
    system: str,
    user: str,
    *,
    schema: dict,
    max_tokens: int = 2000,
    small: bool = False,
    reasoning: bool = False,
    timeout: float | None = None,
    models: Sequence[str] | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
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
            limit must also bound the whole call itself.

    Returns:
        The parsed JSON object (a ``dict``) on success, or **None** on ANY
        mid-flight failure — an HTTP/model error (including a model that
        rejects ``json_schema``), an empty completion, or unparseable / non-
        object JSON. Callers degrade gracefully on ``None``.

    Raises:
        AiUnavailable: ONLY when the service is unconfigured (no
            ``OPENAI_API_KEY``). Every other failure returns ``None`` instead
            of raising, so a caller can fall back to an empty result without a
            try/except around the parse path.
    """
    # Read the key up front so a genuinely-unconfigured service raises
    # AiUnavailable here (the documented "no key" contract) rather than being
    # swallowed into the None return below.
    headers = _auth_headers()
    effective_effort = reasoning_effort or ("low" if small else None)

    def _ask(model_name: str) -> dict:
        payload = {
            "model": model_name,
            "messages": _chat_messages(system, user),
            "max_completion_tokens": _completion_cap(max_tokens),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_json",
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if effective_effort and _supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effective_effort
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="json", system_seed=system
            )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
        _log_usage("json", model_name, _extract_usage_details(body), service_tier=tier)
        content = _extract_message_text(body)
        parsed = json.loads(content)  # JSONDecodeError caught below
        if not isinstance(parsed, dict):
            raise ValueError("structured JSON was not an object")
        return parsed

    try:
        if models is not None:
            candidates: list[str] = []
            seen_models: set[str] = set()
            for m in models:
                clean_m = (m or "").strip()
                if clean_m and clean_m not in seen_models:
                    seen_models.add(clean_m)
                    candidates.append(clean_m)
            for candidate in candidates:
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
    except Exception:
        # ANY mid-flight failure (HTTP/model error incl. a model that rejects
        # json_schema, empty completion, bad/garbled JSON, non-object result)
        # degrades to None. The unconfigured-key guard already raised
        # AiUnavailable above, before we got here, so it still propagates.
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
) -> dict | None:
    """Classify one image with a strict JSON schema.

    Same auth and model-fallback path as :func:`generate_json`. The image is
    sent as a data URL on the user message. Callers must not ask the model
    to identify people — this helper does not add a face feature of its own.
    ``timeout`` is seconds per HTTP attempt (default
    :data:`DEFAULT_TIMEOUT_SECONDS`), for a caller someone is waiting on.
    ``deadline``, when given as a ``time.monotonic()`` timestamp, bounds all
    model attempts combined so fallback retries stop once the budget expires.
    ``detail`` sets OpenAI vision resolution (``"high"``, ``"low"``, or
    ``"auto"``) on the ``image_url`` block.
    ``meta``, when given, is filled with the model that answered and its
    token usage (``model``, ``input_tokens``, ``output_tokens``,
    ``cached_tokens``, ``reasoning_tokens``).

    Raises:
        AiUnavailable: Only when ``OPENAI_API_KEY`` is unset.

    Returns:
        The parsed object, or ``None`` on any mid-flight failure.
    """
    headers = _auth_headers()
    mime = content_type if content_type.startswith("image/") else "image/jpeg"
    data_url = "data:" + mime + ";base64," + base64.b64encode(image_bytes).decode("ascii")
    effective_effort = reasoning_effort or ("low" if small else None)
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
            "max_completion_tokens": _completion_cap(max_tokens),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "vision_json",
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if effective_effort and _supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effective_effort
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="vis", system_seed=system
            )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=attempt_timeout,
        )
        details = _extract_usage_details(body)
        _log_usage("vision", model_name, details, service_tier=tier)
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

    try:
        return _with_model_fallback(_ask, small=small)
    except Exception:
        return None


OPENAI_TRANSCRIPTIONS_URL = "https://api.openai.com/v1/audio/transcriptions"
# Speech-to-text. The configured model first, then the long-standing one.
_TRANSCRIBE_FALLBACK_MODEL = "whisper-1"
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


def _transcribe_model() -> str:
    return (
        getattr(settings, "OPENAI_TRANSCRIBE_MODEL", "") or ""
    ).strip() or _TRANSCRIBE_FALLBACK_MODEL


def transcribe_audio(
    audio: bytes,
    *,
    content_type: str,
    prompt: str = "",
    language: str = "en",
    timeout: float | None = None,
) -> str:
    """Speech to text for one short recording. The audio is sent once and
    not kept: nothing here writes it anywhere.

    ``prompt`` is a short list of words to spell correctly (product names).

    Raises:
        AiUnavailable: When the key is unset, the audio type is not one
            OpenAI reads, the file is empty or too big, or the call fails.
            The message is safe to show.
    """
    headers = _auth_headers()
    headers.pop("Content-Type", None)  # multipart sets its own boundary
    ext = transcription_extension(content_type)
    if ext is None:
        raise AiUnavailable("That recording format can't be read.")
    if not audio or len(audio) > _TRANSCRIBE_MAX_BYTES:
        raise AiUnavailable("That recording is empty or too long.")
    base_type = content_type.split(";", 1)[0].strip().lower()

    def _ask(model_name: str) -> str:
        fields = {"model": model_name, "response_format": "json"}
        if language:
            fields["language"] = language
        if prompt:
            fields["prompt"] = prompt[:800]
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
        return text.strip()

    configured = _transcribe_model()
    try:
        return _ask(configured)
    except AiUnavailable as exc:
        if not getattr(exc, "allow_fallback", True) or configured == _TRANSCRIBE_FALLBACK_MODEL:
            raise
        return _ask(_TRANSCRIBE_FALLBACK_MODEL)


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
            raise AiUnavailable("Speech service request failed.", allow_fallback=False) from exc

        if response.status_code in _RETRYABLE_STATUS_CODES:
            last_exc = AiUnavailable(
                _http_error_reason(response.status_code, response.text),
                retryable=True,
                status_code=response.status_code,
                allow_fallback=False,
            )
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            delay = _retry_delay(attempt, retry_after, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc

        if response.status_code >= 400:
            raise AiUnavailable(
                _http_error_reason(response.status_code, response.text),
                status_code=response.status_code,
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
    service_tier: str | None = None,
    prompt_cache_key: str | None = None,
) -> ChatResult:
    """Run a Chat Completions conversation with function tools.

    The model may call tools for up to ``max_rounds`` rounds and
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

    headers = _auth_headers()
    result = ChatResult()
    started = _time.monotonic()
    convo = list(messages)
    result.messages = convo
    per_request = timeout or DEFAULT_TIMEOUT_SECONDS

    def _payload(model: str, *, allow_tools: bool, is_initial_tool_round: bool) -> dict:
        payload = {
            "model": model,
            "messages": convo,
            "max_completion_tokens": _completion_cap(max_tokens),
            "tools": tools,
            "tool_choice": "auto" if allow_tools else "none",
        }
        if allow_tools:
            payload["parallel_tool_calls"] = True
        if response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "chat_answer", "strict": True, "schema": response_schema},
            }
        effort = (
            tool_reasoning_effort
            if (is_initial_tool_round and allow_tools and tool_reasoning_effort)
            else reasoning_effort
        )
        if effort and _supports_reasoning_effort(model):
            payload["reasoning_effort"] = effort
        if _supports_prompt_cache_key(model):
            sys_seed = str((convo[0].get("content") if convo else "") or "")
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="chat", system_seed=sys_seed
            )
        tier = _resolve_service_tier(service_tier, model)
        if tier:
            payload["service_tier"] = tier
        return payload

    def _send(model: str, *, allow_tools: bool, is_initial_tool_round: bool) -> dict:
        payload = _payload(
            model, allow_tools=allow_tools, is_initial_tool_round=is_initial_tool_round
        )
        body = _post_json_with_tier(
            OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=per_request,
        )
        if not isinstance(body, dict):
            raise AiUnavailable("AI service returned an unexpected response.")
        err = body.get("error")
        if err:
            message = err.get("message") if isinstance(err, dict) else str(err)
            raise AiUnavailable(f"AI service error: {message or 'unknown error'}")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AiUnavailable("AI service returned no completion.")
        result.requests += 1
        details = _extract_usage_details(body)
        result.prompt_tokens += details["prompt_tokens"]
        result.completion_tokens += details["completion_tokens"]
        result.cached_tokens += details["cached_tokens"]
        result.reasoning_tokens += details["reasoning_tokens"]
        _log_usage("chat_tools", model, details, service_tier=payload.get("service_tier"))
        return choices[0].get("message") or {}

    # First request walks the candidate chain (reasoning -> configured -> fallback),
    # stopping immediately if a transient error exhausted retries (allow_fallback=False).
    candidates = _model_candidates(reasoning=reasoning)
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
            if not getattr(exc, "allow_fallback", True) or idx == len(candidates) - 1:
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
        for call in calls:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            call_id = (call or {}).get("id") or ""
            if used >= max_tool_calls:
                capped = True
                convo.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(
                            {"error": "Tool call limit for this question reached. Answer from the results you have."}
                        ),
                    }
                )
                continue
            used += 1
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except ValueError:
                args = {}
            output, ok = run_tool(name, args)
            result.runs.append(ToolRun(name, args, output, ok))
            convo.append({"role": "tool", "tool_call_id": call_id, "content": output})

        out_of_time = (_time.monotonic() - started) >= deadline_seconds
        last_round = capped or used >= max_tool_calls or rounds >= max_rounds or out_of_time
        if last_round:
            result.stopped = "deadline" if out_of_time else "tool_cap"
        try:
            message = _send(model, allow_tools=not last_round, is_initial_tool_round=False)
        except AiUnavailable:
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
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise AiUnavailable(f"AI service error: {message or 'unknown error'}")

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
) -> tuple[dict | None, list[str]]:
    """Run OpenAI Responses API with built-in ``web_search`` + strict JSON
    schema output.

    Returns ``(parsed_dict, citation_urls)`` on success, or ``(None, [])`` on
    any mid-flight failure. Raises :class:`AiUnavailable` ONLY when
    ``OPENAI_API_KEY`` is unset.
    """
    headers = _auth_headers()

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
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="web", system_seed=system
            )
        tier = _resolve_service_tier(service_tier, model_name)
        if tier:
            payload["service_tier"] = tier
        body = _post_json_with_tier(
            OPENAI_RESPONSES_URL,
            payload,
            headers,
            timeout=timeout,
        )
        _log_usage(
            "web_search", model_name, _extract_usage_details(body), service_tier=tier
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


def _post_sse_events(
    url: str,
    payload: dict,
    headers: dict,
    *,
    timeout: float,
) -> Iterator[tuple[str, dict]]:
    """POST ``payload`` with ``stream: True`` and yield ``(event_name, json_data)``."""
    import requests  # noqa: PLC0415

    stream_headers = {**headers, "Accept": "text/event-stream"}
    session = _http_session()
    try:
        response = session.post(
            url,
            json=payload,
            headers=stream_headers,
            timeout=timeout,
            stream=True,
        )
    except requests.exceptions.Timeout as exc:
        raise AiUnavailable(
            "AI service timed out.", retryable=True, allow_fallback=False
        ) from exc
    except requests.exceptions.RequestException as exc:
        raise AiUnavailable(
            "AI service request failed.", retryable=True, allow_fallback=False
        ) from exc

    try:
        if response.status_code >= 400:
            body_text = ""
            try:
                body_text = response.text
            except Exception:
                body_text = ""
            raise AiUnavailable(
                _http_error_reason(response.status_code, body_text),
                retryable=response.status_code in _RETRYABLE_STATUS_CODES,
                status_code=response.status_code,
                allow_fallback=response.status_code not in (*_RETRYABLE_STATUS_CODES, 401, 403),
            )
        event_name = ""
        data_lines: list[str] = []
        for raw_line in response.iter_lines(decode_unicode=True):
            if raw_line is None:
                continue
            line = raw_line.strip("\r")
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
        if data_lines:
            raw_data = "\n".join(data_lines).strip()
            if raw_data and raw_data != "[DONE]":
                try:
                    parsed = json.loads(raw_data)
                    if isinstance(parsed, dict):
                        yield (event_name or str(parsed.get("type") or "")), parsed
                except ValueError:
                    pass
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
    prompt_cache_key: str | None = None,
) -> Iterator[tuple[str, object]]:
    """Same-thread streaming generator over OpenAI's Responses API with tools.

    Yields ``("tool_start", {"name": str, "args": dict})``,
    ``("delta", str)`` for each output text chunk, and finally
    ``("result", ChatResult)``. Chains multi-round tool execution via
    ``previous_response_id`` so reasoning context carries across rounds.
    """
    headers = _auth_headers()
    result = ChatResult()
    started = time.monotonic()
    per_request = timeout or DEFAULT_TIMEOUT_SECONDS
    resp_tools = _responses_tools(tools)

    def _stream_round(
        model_name: str,
        round_input: list[dict],
        *,
        previous_response_id: str | None,
        allow_tools: bool,
        is_initial_tool_round: bool,
    ) -> Iterator[tuple[str, object]]:
        payload: dict = {
            "model": model_name,
            "instructions": instructions,
            "input": round_input,
            "max_output_tokens": _completion_cap(max_tokens),
            "stream": True,
        }
        if resp_tools:
            payload["tools"] = resp_tools
            payload["tool_choice"] = "auto" if allow_tools else "none"
            if allow_tools:
                payload["parallel_tool_calls"] = True
        if previous_response_id:
            payload["previous_response_id"] = previous_response_id
        effort = (
            tool_reasoning_effort
            if (is_initial_tool_round and allow_tools and tool_reasoning_effort)
            else reasoning_effort
        )
        if effort and _supports_reasoning_effort(model_name):
            payload["reasoning"] = {"effort": effort}
        if _supports_prompt_cache_key(model_name):
            payload["prompt_cache_key"] = _resolve_prompt_cache_key(
                prompt_cache_key, kind="resp", system_seed=instructions
            )

        completed_resp: dict | None = None
        streamed_chunks: list[str] = []
        for event_name, data in _post_sse_events(
            OPENAI_RESPONSES_URL, payload, headers, timeout=per_request
        ):
            ev = event_name or str(data.get("type") or "")
            if ev == "response.output_text.delta":
                delta = data.get("delta")
                if isinstance(delta, str) and delta:
                    streamed_chunks.append(delta)
                    yield ("delta", delta)
            elif ev == "response.completed":
                resp_obj = data.get("response")
                if isinstance(resp_obj, dict):
                    completed_resp = resp_obj
            elif ev in ("response.failed", "error"):
                err = data.get("error") or (data.get("response") or {}).get("error")
                msg = err.get("message") if isinstance(err, dict) else str(err or "stream error")
                raise AiUnavailable(f"AI service error: {msg}")

        if completed_resp is None:
            raise AiUnavailable("AI stream ended without a completed response.")

        result.requests += 1
        details = _extract_usage_details(completed_resp)
        result.prompt_tokens += details["prompt_tokens"]
        result.completion_tokens += details["completion_tokens"]
        result.cached_tokens += details["cached_tokens"]
        result.reasoning_tokens += details["reasoning_tokens"]
        _log_usage("responses_stream", model_name, details)
        output_text, fn_calls, _cites = _extract_responses_output(completed_resp)
        if not output_text and streamed_chunks:
            output_text = "".join(streamed_chunks).strip()
        resp_id = str(completed_resp.get("id") or "") or None
        yield ("_round_done", (resp_id, output_text, fn_calls))

    candidates = _model_candidates(reasoning=reasoning)
    model = candidates[0]
    resp_id: str | None = None
    output_text = ""
    fn_calls: list[dict] = []
    for idx, candidate in enumerate(candidates):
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
            break
        except AiUnavailable as exc:
            if (
                emitted_delta
                or not getattr(exc, "allow_fallback", True)
                or idx == len(candidates) - 1
            ):
                raise
    result.model = model

    used = 0
    rounds = 0
    while True:
        if not fn_calls:
            result.text = output_text.strip()
            yield ("result", result)
            return
        rounds += 1
        capped = False
        tool_outputs: list[dict] = []
        for call in fn_calls:
            name = call.get("name") or ""
            call_id = call.get("call_id") or ""
            if used >= max_tool_calls:
                capped = True
                tool_outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps(
                            {
                                "error": "Tool call limit for this question reached. Answer from the results you have."
                            }
                        ),
                    }
                )
                continue
            used += 1
            try:
                args = json.loads(call.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except ValueError:
                args = {}
            yield ("tool_start", {"name": name, "args": args})
            output, ok = run_tool(name, args)
            result.runs.append(ToolRun(name, args, output, ok))
            tool_outputs.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
            )

        out_of_time = (time.monotonic() - started) >= deadline_seconds
        last_round = capped or used >= max_tool_calls or rounds >= max_rounds or out_of_time
        if last_round:
            result.stopped = "deadline" if out_of_time else "tool_cap"
        try:
            for kind, value in _stream_round(
                model,
                tool_outputs,
                previous_response_id=resp_id,
                allow_tools=not last_round,
                is_initial_tool_round=False,
            ):
                if kind == "_round_done":
                    resp_id, output_text, fn_calls = value  # type: ignore[misc]
                else:
                    yield (kind, value)
        except AiUnavailable:
            result.text = ""
            result.stopped = "error"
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
    prompt_cache_key: str | None = None,
    on_tool_start: Callable[[str, dict], None] | None = None,
    on_text_delta: Callable[[str], None] | None = None,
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
        prompt_cache_key=prompt_cache_key,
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
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise AiUnavailable(f"AI service error: {message or 'unknown error'}")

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
                "AI service timed out.", retryable=True, allow_fallback=False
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
                "AI service request failed.", allow_fallback=False
            ) from exc

        if response.status_code in _RETRYABLE_STATUS_CODES:
            last_exc = AiUnavailable(
                _http_error_reason(response.status_code, response.text),
                retryable=True,
                status_code=response.status_code,
                allow_fallback=False,
            )
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            delay = _retry_delay(attempt, retry_after, budget_end - time.monotonic())
            if attempt < _MAX_HTTP_RETRIES and delay is not None:
                time.sleep(delay)
                continue
            raise last_exc

        if response.status_code >= 400:
            raise AiUnavailable(
                _http_error_reason(response.status_code, response.text),
                status_code=response.status_code,
                allow_fallback=response.status_code not in (401, 403),
            )

        try:
            return response.json()
        except ValueError as exc:
            raise AiUnavailable("AI service returned invalid JSON.") from exc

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
        raise AiUnavailable(_http_error_reason(exc.code, detail)) from exc
    except urllib.error.URLError as exc:
        # Covers timeouts (reason is a socket.timeout) and DNS/connection
        # failures. Don't echo the reason verbatim — keep it generic.
        raise AiUnavailable("AI service request failed.") from exc

    try:
        return json.loads(raw)
    except ValueError as exc:
        raise AiUnavailable("AI service returned invalid JSON.") from exc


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
    timeout: float = 15.0,
) -> tuple[list[list[float]], str]:
    """Generate OpenAI semantic embeddings for ``texts`` (``text-embedding-3-small``).

    Returns ``(vectors, model_name)`` in the exact input order. Raises
    :class:`AiUnavailable` when ``OPENAI_API_KEY`` is unset or the request fails.
    """
    cleaned = [" ".join((t or "").split())[:6000] for t in texts]
    if not cleaned:
        return [], (model or _embedding_model())
    headers = _auth_headers()
    chosen_model = (model or _embedding_model()).strip() or DEFAULT_EMBEDDING_MODEL
    payload = {
        "model": chosen_model,
        "input": cleaned,
    }
    body = _post_json(
        OPENAI_EMBEDDINGS_URL,
        payload,
        headers,
        timeout=timeout,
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
    timeout: float = 12.0,
) -> tuple[list[float] | None, str]:
    """Best-effort single-text embedding; returns ``(None, model)`` on any error."""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return None, (model or _embedding_model())
    try:
        vectors, used_model = embed_texts([cleaned], model=model, timeout=timeout)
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
