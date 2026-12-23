"""Optional Anthropic Claude Messages API client for Spark prose, Ask Spark, and failover.

Zero new dependencies: reuses :mod:`utils.ai_text`'s connection-pooled HTTP
session, retry/backoff engine, SSE parser, daily spend circuit breaker, and
rolling telemetry buckets (:mod:`utils.ai_telemetry`).

Design rules:

* **Env-keyed and opt-in.** ``settings.ANTHROPIC_API_KEY`` defaults to ``""``.
  When unset, every routing helper returns ``False`` and Spark behaves 100%
  identically on OpenAI with zero extra overhead or mock changes.
* **OpenAI first.** Once ``ANTHROPIC_API_KEY`` is set in Cloud Run, Claude
  stands by for prose and Ask Spark and answers only when OpenAI can't. That
  holds for the default ``AI_PROSE_PROVIDER`` / ``AI_ASK_SPARK_PROVIDER``
  ``"openai"`` and for ``"auto"``. Only ``"anthropic"`` sends a lane to Claude
  first. Extraction, vision/OCR, embeddings, audio and images stay on OpenAI.
* **Automatic bidirectional failover.** When ``AI_CROSS_PROVIDER_FAILOVER`` is
  enabled (default ``True``) and both keys are configured, an outage, rate
  limit, or model error on either provider fails over transparently to the
  other provider (never bypassing the shared daily spend cap).
* **Never leak credentials.** ``x-api-key`` is assembled strictly inside
  :func:`anthropic_headers` and never logged or surfaced in exceptions.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

from django.conf import settings

logger = logging.getLogger(__name__)

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
DEFAULT_ANTHROPIC_SMALL_MODEL = "claude-haiku-5-5"
_ANTHROPIC_LEGACY_SONNET = "claude-sonnet-4-6"
_ANTHROPIC_LEGACY_HAIKU = "claude-haiku-4-5"
_CACHE_MIN_SYSTEM_CHARS = 800
_CACHE_MIN_USER_CHARS = 1200
_USER_CACHE_SEPARATORS = ("\n\nQuestion:", "\n\nWrite ")
_SYNTHETIC_ANSWER_TOOL = "submit_chat_answer"

_T = TypeVar("_T")


def anthropic_api_key() -> str:
    return (getattr(settings, "ANTHROPIC_API_KEY", "") or "").strip()


def openai_api_key() -> str:
    return (getattr(settings, "OPENAI_API_KEY", "") or "").strip()


def anthropic_configured() -> bool:
    return bool(anthropic_api_key())


def openai_configured() -> bool:
    return bool(openai_api_key())


def anthropic_messages_url() -> str:
    base = (
        getattr(settings, "ANTHROPIC_API_BASE_URL", DEFAULT_ANTHROPIC_BASE_URL)
        or DEFAULT_ANTHROPIC_BASE_URL
    ).strip()
    return f"{base.rstrip('/')}/messages"


def _provider_pref(setting_name: str) -> str:
    raw = str(getattr(settings, setting_name, "openai") or "openai").strip().lower()
    if raw in ("anthropic", "claude"):
        return "anthropic"
    if raw == "auto":
        return "auto"
    return "openai"


def should_use_anthropic_for_prose() -> bool:
    """True when prose helpers should route to Claude first.

    Defaults to OpenAI primary (``AI_PROSE_PROVIDER="openai"``) so GPT-6.3
    Astra / GPT-6.1 Terra stay primary while Claude serves as hot failover.
    ``"auto"`` also means OpenAI first. Only ``AI_PROSE_PROVIDER="anthropic"``
    routes prose to Claude first, whenever ``ANTHROPIC_API_KEY`` is set.
    """
    return anthropic_configured() and _provider_pref("AI_PROSE_PROVIDER") == "anthropic"


def should_use_anthropic_for_chat() -> bool:
    """True when Ask Spark tool-chat helpers should route to Claude first.

    Defaults to OpenAI primary (``AI_ASK_SPARK_PROVIDER="openai"``) so Ask
    Spark runs on GPT-6.3 Astra with automatic Claude failover. ``"auto"``
    also means OpenAI first.
    """
    return anthropic_configured() and _provider_pref("AI_ASK_SPARK_PROVIDER") == "anthropic"


def cross_provider_failover_enabled() -> bool:
    return bool(getattr(settings, "AI_CROSS_PROVIDER_FAILOVER", True))


def is_spend_cap_error(exc: Exception) -> bool:
    return "daily ai spend cap" in str(exc or "").lower()


def anthropic_model_candidates(
    *, small: bool = False, reasoning: bool = False
) -> list[str]:
    """Ordered, deduplicated Anthropic model chain for fallback resolution."""
    primary = (
        getattr(settings, "ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL)
        or DEFAULT_ANTHROPIC_MODEL
    ).strip()
    small_model = (
        getattr(settings, "ANTHROPIC_MODEL_SMALL", DEFAULT_ANTHROPIC_SMALL_MODEL)
        or DEFAULT_ANTHROPIC_SMALL_MODEL
    ).strip()
    fallback = (
        getattr(settings, "ANTHROPIC_FALLBACK_MODEL", DEFAULT_ANTHROPIC_SMALL_MODEL)
        or DEFAULT_ANTHROPIC_SMALL_MODEL
    ).strip()
    if small:
        raw = [small_model, _ANTHROPIC_LEGACY_HAIKU, primary]
    elif reasoning:
        raw = [primary, _ANTHROPIC_LEGACY_SONNET, fallback, _ANTHROPIC_LEGACY_HAIKU]
    else:
        raw = [primary, _ANTHROPIC_LEGACY_SONNET, fallback, _ANTHROPIC_LEGACY_HAIKU]
    seen: set[str] = set()
    out: list[str] = []
    for m in raw:
        clean = (m or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def provider_routing_summary() -> dict[str, Any]:
    """Read-only routing metadata surfaced on Admin AI telemetry endpoints."""
    oai = openai_configured()
    ant = anthropic_configured()
    prose = (
        "anthropic"
        if should_use_anthropic_for_prose()
        else ("openai" if oai else ("anthropic" if ant else "none"))
    )
    ask_spark = (
        "anthropic"
        if should_use_anthropic_for_chat()
        else ("openai" if oai else ("anthropic" if ant else "none"))
    )
    return {
        "openaiConfigured": oai,
        "anthropicConfigured": ant,
        "proseProvider": prose,
        "askSparkProvider": ask_spark,
        "failoverEnabled": cross_provider_failover_enabled(),
        "anthropicModel": (
            getattr(settings, "ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL)
            or DEFAULT_ANTHROPIC_MODEL
        ).strip(),
        "anthropicSmallModel": (
            getattr(settings, "ANTHROPIC_MODEL_SMALL", DEFAULT_ANTHROPIC_SMALL_MODEL)
            or DEFAULT_ANTHROPIC_SMALL_MODEL
        ).strip(),
        "openaiModel": (
            getattr(settings, "OPENAI_MODEL", "gpt-6.1-terra") or "gpt-6.1-terra"
        ).strip(),
        "openaiReasoningModel": (
            getattr(settings, "OPENAI_MODEL_REASONING", "gpt-6.2-sol")
            or "gpt-6.2-sol"
        ).strip(),
    }


def anthropic_headers(*, bypass_cap: bool = False) -> dict[str, str]:
    """Build Anthropic Messages API headers and enforce the shared daily spend cap."""
    from utils import ai_text

    key = anthropic_api_key()
    if not key:
        raise ai_text.AiUnavailable(
            "Anthropic is not configured (set ANTHROPIC_API_KEY).",
            allow_fallback=False,
        )
    if not bypass_cap:
        ai_text._enforce_daily_spend_cap()
    version = (
        getattr(settings, "ANTHROPIC_API_VERSION", DEFAULT_ANTHROPIC_VERSION)
        or DEFAULT_ANTHROPIC_VERSION
    ).strip()
    return {
        "x-api-key": key,
        "anthropic-version": version,
        "Content-Type": "application/json",
    }


def extract_anthropic_usage(body: dict | None) -> dict[str, int]:
    """Normalize Anthropic Messages ``usage`` into :mod:`utils.ai_telemetry` keys."""
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
        }
    base_in = int(usage.get("input_tokens") or 0)
    cache_create = int(usage.get("cache_creation_input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    return {
        "prompt_tokens": base_in + cache_create + cache_read,
        "completion_tokens": out_tok,
        "cached_tokens": cache_read,
        "reasoning_tokens": 0,
    }


def _extract_anthropic_text(body: dict) -> str:
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text")
            if isinstance(txt, str) and txt:
                parts.append(txt)
    return "".join(parts).strip()


def _system_param(system: str, *, allow_cache: bool = True) -> str | list[dict] | None:
    clean = (system or "").strip()
    if not clean:
        return None
    if allow_cache and len(clean) >= _CACHE_MIN_SYSTEM_CHARS:
        return [
            {
                "type": "text",
                "text": clean,
                "cache_control": {"type": "ephemeral"},
            }
        ]
    return clean


def _user_content_blocks(
    user: str, *, default: str = ""
) -> str | list[dict[str, Any]]:
    """Split a large static-facts user prompt into an ephemeral-cached prefix + tail."""
    text = user or default
    if len(text) < _CACHE_MIN_USER_CHARS:
        return text
    split_at = -1
    for sep in _USER_CACHE_SEPARATORS:
        idx = text.rfind(sep)
        if idx > split_at:
            split_at = idx
    if split_at <= 0:
        return text
    prefix = text[:split_at]
    suffix = text[split_at:]
    if not prefix.strip() or not suffix.strip():
        return text
    return [
        {
            "type": "text",
            "text": prefix,
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": suffix},
    ]


def _sanitize_schema_for_anthropic(schema: Any) -> Any:
    """Clean an OpenAI strict JSON schema for Anthropic ``input_schema``."""
    if isinstance(schema, list):
        return [_sanitize_schema_for_anthropic(v) for v in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key == "strict":
            continue
        out[key] = _sanitize_schema_for_anthropic(val)
    return out


def openai_tools_to_anthropic(
    tools: list[dict], *, cache_last: bool = True
) -> list[dict]:
    """Translate OpenAI function tool definitions into Anthropic ``tools``."""
    converted: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            fn = tool["function"]
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            params = _sanitize_schema_for_anthropic(
                fn.get("parameters") or {"type": "object", "properties": {}}
            )
            if not isinstance(params, dict) or params.get("type") != "object":
                params = {"type": "object", "properties": {}}
            item: dict[str, Any] = {
                "name": name,
                "description": str(fn.get("description") or "").strip() or name,
                "input_schema": params,
            }
            converted.append(item)
        elif tool.get("name") and isinstance(tool.get("input_schema"), dict):
            converted.append(dict(tool))
    if cache_last and converted:
        converted[-1] = {**converted[-1], "cache_control": {"type": "ephemeral"}}
    return converted


def _as_blocks(content: Any) -> list[dict]:
    if isinstance(content, list):
        blocks: list[dict] = []
        for item in content:
            if isinstance(item, dict) and item.get("type"):
                blocks.append(item)
            elif isinstance(item, str) and item:
                blocks.append({"type": "text", "text": item})
        return blocks
    if isinstance(content, str) and content:
        return [{"type": "text", "text": content}]
    return []


def _append_merged_message(target: list[dict], role: str, blocks: list[dict]) -> None:
    if not blocks:
        return
    if target and target[-1]["role"] == role:
        prev = _as_blocks(target[-1]["content"])
        target[-1] = {"role": role, "content": [*prev, *blocks]}
    else:
        if len(blocks) == 1 and blocks[0].get("type") == "text":
            target.append({"role": role, "content": blocks[0]["text"]})
        else:
            target.append({"role": role, "content": blocks})


def openai_messages_to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    """Convert OpenAI-style chat messages into ``(system_text, anthropic_messages)``."""
    sys_parts: list[str] = []
    out: list[dict] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        content = msg.get("content")
        if role in ("system", "developer"):
            if isinstance(content, str) and content.strip():
                sys_parts.append(content.strip())
            continue
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip() or "tool_call"
            tool_content = content if isinstance(content, str) else json.dumps(content, default=str)
            _append_merged_message(
                out,
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": tool_content or "{}",
                    }
                ],
            )
            continue
        if role == "assistant":
            blocks = _as_blocks(content)
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_id = str(tc.get("id") or "").strip() or f"toolu_{len(blocks)}"
                tc_name = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                except ValueError:
                    parsed_args = {}
                if tc_name:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc_id,
                            "name": tc_name,
                            "input": parsed_args,
                        }
                    )
            _append_merged_message(out, "assistant", blocks)
            continue
        # Default to user role
        blocks = _as_blocks(content)
        _append_merged_message(out, "user", blocks)

    # Anthropic requires conversations to start with a user turn.
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": "Continue."})
    if not out:
        out.append({"role": "user", "content": "Continue."})
    return "\n\n".join(sys_parts), out


def _strip_cache_control(payload: dict) -> dict:
    cleaned = dict(payload)
    sys_val = cleaned.get("system")
    if isinstance(sys_val, list):
        cleaned["system"] = "\n\n".join(
            str(b.get("text") or "") for b in sys_val if isinstance(b, dict)
        ).strip()
    tools_val = cleaned.get("tools")
    if isinstance(tools_val, list):
        cleaned["tools"] = [
            {k: v for k, v in t.items() if k != "cache_control"}
            if isinstance(t, dict)
            else t
            for t in tools_val
        ]
    msgs_val = cleaned.get("messages")
    if isinstance(msgs_val, list):
        cleaned_msgs = []
        for msg in msgs_val:
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                cleaned_blocks = [
                    {k: v for k, v in b.items() if k != "cache_control"}
                    if isinstance(b, dict)
                    else b
                    for b in msg["content"]
                ]
                cleaned_msgs.append({**msg, "content": cleaned_blocks})
            else:
                cleaned_msgs.append(msg)
        cleaned["messages"] = cleaned_msgs
    return cleaned


def _post_anthropic_json(
    payload: dict,
    headers: dict[str, str],
    *,
    timeout: float,
) -> dict:
    from utils import ai_text

    url = anthropic_messages_url()
    try:
        return ai_text._post_json(url, payload, headers, timeout=timeout)
    except ai_text.AiUnavailable as exc:
        msg = str(exc).lower()
        status = getattr(exc, "status_code", None)
        if status in (400, 422) and "cache_control" in msg:
            logger.info("anthropic cache_control rejected (status=%s); retrying plain", status)
            return ai_text._post_json(
                url, _strip_cache_control(payload), headers, timeout=timeout
            )
        raise


def _with_anthropic_fallback(
    ask: Callable[[str], _T],
    *,
    small: bool = False,
    reasoning: bool = False,
) -> _T:
    from utils import ai_text

    candidates = anthropic_model_candidates(small=small, reasoning=reasoning)
    last_exc: ai_text.AiUnavailable | None = None
    for idx, model_name in enumerate(candidates):
        try:
            return ask(model_name)
        except ai_text.AiUnavailable as exc:
            last_exc = exc
            can_next = getattr(exc, "allow_fallback", True) and idx < len(candidates) - 1
            try:
                from utils.ai_telemetry import record_ai_event

                record_ai_event(
                    kind="anthropic",
                    model=model_name,
                    error=not can_next,
                    fallback=can_next,
                )
            except Exception:  # noqa: BLE001
                pass
            if not can_next:
                raise
    assert last_exc is not None
    raise last_exc


def anthropic_generate_summary(
    system: str,
    user: str,
    *,
    max_tokens: int = 500,
    small: bool = False,
    reasoning: bool = False,
    timeout: float | None = None,
    bypass_cap: bool = False,
) -> str:
    """Generate short or editorial prose via Anthropic Messages API."""
    from utils import ai_text

    headers = anthropic_headers(bypass_cap=bypass_cap)
    req_timeout = timeout or ai_text.DEFAULT_TIMEOUT_SECONDS
    cap = max(256, int(max_tokens))

    def _ask(model_name: str) -> str:
        payload: dict[str, Any] = {
            "model": model_name,
            "max_tokens": cap,
            "messages": [
                {"role": "user", "content": _user_content_blocks(user, default="Summarize.")}
            ],
        }
        sys_block = _system_param(system, allow_cache=True)
        if sys_block is not None:
            payload["system"] = sys_block
        t0 = time.perf_counter()
        body = _post_anthropic_json(payload, headers, timeout=req_timeout)
        ai_text._log_usage(
            "summary",
            model_name,
            extract_anthropic_usage(body),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        text = _extract_anthropic_text(body)
        if not text:
            raise ai_text.AiUnavailable("AI service returned an empty message.")
        return text

    return _with_anthropic_fallback(_ask, small=small, reasoning=reasoning)


def anthropic_generate_json(
    system: str,
    user: str,
    *,
    schema: dict,
    schema_name: str = "structured_json",
    max_tokens: int = 2000,
    small: bool = False,
    reasoning: bool = False,
    timeout: float | None = None,
    bypass_cap: bool = False,
) -> dict:
    """Generate a guaranteed JSON object matching ``schema`` using forced tool use."""
    from utils import ai_text

    headers = anthropic_headers(bypass_cap=bypass_cap)
    req_timeout = timeout or ai_text.DEFAULT_TIMEOUT_SECONDS
    cap = max(512, int(max_tokens))
    clean_name = (
        re.sub(r"[^a-zA-Z0-9_-]", "_", (schema_name or "").strip())[:64]
        or "structured_json"
    )
    clean_schema = _sanitize_schema_for_anthropic(schema)

    def _ask(model_name: str) -> dict:
        payload: dict[str, Any] = {
            "model": model_name,
            "max_tokens": cap,
            "messages": [
                {
                    "role": "user",
                    "content": _user_content_blocks(
                        user, default="Return the JSON object."
                    ),
                }
            ],
            "tools": [
                {
                    "name": clean_name,
                    "description": "Submit the structured JSON response matching the schema.",
                    "input_schema": clean_schema,
                }
            ],
            "tool_choice": {"type": "tool", "name": clean_name},
        }
        sys_block = _system_param(system, allow_cache=True)
        if sys_block is not None:
            payload["system"] = sys_block
        t0 = time.perf_counter()
        body = _post_anthropic_json(payload, headers, timeout=req_timeout)
        ai_text._log_usage(
            "json",
            model_name,
            extract_anthropic_usage(body),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        for block in body.get("content") or []:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and isinstance(block.get("input"), dict)
            ):
                return dict(block["input"])
        # Defensive fallback: parse plain JSON text if model returned text block.
        raw_text = _extract_anthropic_text(body)
        if raw_text:
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
        raise ai_text.AiUnavailable("AI service returned no structured JSON payload.")

    return _with_anthropic_fallback(_ask, small=small, reasoning=reasoning)


def anthropic_generate_structured_answer(
    system: str,
    user: str,
    *,
    max_tokens: int = 8000,
    reasoning: bool = False,
    bypass_cap: bool = False,
) -> tuple[str, dict | None]:
    """Generate ``(answer, optional_chart)`` using Anthropic forced tool output."""
    from utils import ai_text

    parsed = anthropic_generate_json(
        system,
        user,
        schema=ai_text._AI_ANSWER_JSON_SCHEMA,
        schema_name="ai_answer",
        max_tokens=max_tokens,
        reasoning=reasoning,
        bypass_cap=bypass_cap,
    )
    answer = parsed.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise ai_text.AiUnavailable("structured answer missing text")
    chart = parsed.get("chart")
    return answer.strip(), (chart if isinstance(chart, dict) else None)


def _wrap_plain_answer_for_schema(
    text: str, response_schema: dict | None, tool_names: list[str]
) -> str:
    clean = (text or "").strip()
    if not clean or response_schema is None:
        return clean
    try:
        parsed = json.loads(clean)
        if isinstance(parsed, dict):
            return clean
    except ValueError:
        pass
    props = (response_schema.get("properties") or {}) if isinstance(response_schema, dict) else {}
    if "answer" in props:
        wrapped: dict[str, Any] = {"answer": clean}
        if "tools_used" in props:
            wrapped["tools_used"] = list(dict.fromkeys(tool_names))
        return json.dumps(wrapped, ensure_ascii=False)
    return clean


def anthropic_chat_with_tools(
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
    bypass_cap: bool = False,
    parallel_tools: bool | None = None,
) -> Any:
    """Run a multi-round tool-calling conversation via Anthropic Messages API."""
    from utils import ai_text

    headers = anthropic_headers(bypass_cap=bypass_cap)
    result = ai_text.ChatResult()
    started = time.monotonic()
    convo_openai = list(messages)
    result.messages = convo_openai
    per_request = timeout or ai_text.DEFAULT_TIMEOUT_SECONDS
    cap = max(512, int(max_tokens))

    system_text, anthropic_msgs = openai_messages_to_anthropic(messages)
    domain_tools = openai_tools_to_anthropic(tools, cache_last=True)
    answer_tool: dict[str, Any] | None = None
    if response_schema is not None:
        answer_tool = {
            "name": _SYNTHETIC_ANSWER_TOOL,
            "description": (
                "Submit your final grounded answer to the user once you have "
                "all data needed from tools."
            ),
            "input_schema": _sanitize_schema_for_anthropic(response_schema),
        }

    def _send(model: str, *, allow_domain_tools: bool) -> dict:
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": cap,
            "messages": anthropic_msgs,
        }
        sys_block = _system_param(system_text, allow_cache=True)
        if sys_block is not None:
            payload["system"] = sys_block
        if allow_domain_tools and domain_tools:
            if answer_tool is not None:
                payload["tools"] = [*domain_tools, answer_tool]
            else:
                payload["tools"] = domain_tools
            payload["tool_choice"] = {"type": "auto"}
        elif answer_tool is not None:
            payload["tools"] = [answer_tool]
            payload["tool_choice"] = {"type": "tool", "name": _SYNTHETIC_ANSWER_TOOL}
        t0 = time.perf_counter()
        body = _post_anthropic_json(payload, headers, timeout=per_request)
        if not isinstance(body, dict) or not isinstance(body.get("content"), list):
            raise ai_text.AiUnavailable("AI service returned an unexpected response.")
        result.requests += 1
        details = extract_anthropic_usage(body)
        result.prompt_tokens += details["prompt_tokens"]
        result.completion_tokens += details["completion_tokens"]
        result.cached_tokens += details["cached_tokens"]
        result.reasoning_tokens += details["reasoning_tokens"]
        ai_text._log_usage(
            "chat_tools",
            model,
            details,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
        return body

    candidates = anthropic_model_candidates(reasoning=reasoning)
    model = candidates[0]
    body: dict | None = None
    for idx, candidate in enumerate(candidates):
        try:
            model = candidate
            body = _send(model, allow_domain_tools=allow_tools)
            break
        except ai_text.AiUnavailable as exc:
            can_next = getattr(exc, "allow_fallback", True) and idx < len(candidates) - 1
            try:
                from utils.ai_telemetry import record_ai_event

                record_ai_event(
                    kind="anthropic",
                    model=candidate,
                    error=not can_next,
                    fallback=can_next,
                )
            except Exception:  # noqa: BLE001
                pass
            if not can_next:
                raise
    assert body is not None
    result.model = model

    used = 0
    rounds = 0
    while True:
        content_blocks = body.get("content") or []
        tool_uses = [
            b
            for b in content_blocks
            if isinstance(b, dict) and b.get("type") == "tool_use"
        ]
        # Check if Claude submitted its final structured answer directly.
        for tu in tool_uses:
            if tu.get("name") == _SYNTHETIC_ANSWER_TOOL and isinstance(tu.get("input"), dict):
                result.text = json.dumps(tu["input"], ensure_ascii=False)
                return result

        domain_uses = [tu for tu in tool_uses if tu.get("name") != _SYNTHETIC_ANSWER_TOOL]
        if not domain_uses:
            text = _extract_anthropic_text(body)
            result.text = _wrap_plain_answer_for_schema(
                text,
                response_schema,
                [r.name for r in result.runs if r.ok],
            )
            return result

        rounds += 1
        anthropic_msgs.append({"role": "assistant", "content": content_blocks})
        openai_tool_calls = [
            {
                "id": str(tu.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(tu.get("name") or ""),
                    "arguments": json.dumps(tu.get("input") or {}, ensure_ascii=False),
                },
            }
            for tu in domain_uses
        ]
        convo_openai.append(
            {
                "role": "assistant",
                "content": _extract_anthropic_text(body) or None,
                "tool_calls": openai_tool_calls,
            }
        )

        capped = False
        tool_result_blocks: list[dict] = []
        calls_to_run: list[tuple[str, str, dict]] = []
        capped_call_ids: list[str] = []
        for tu in domain_uses:
            name = str(tu.get("name") or "")
            call_id = str(tu.get("id") or "")
            if used >= max_tool_calls:
                capped = True
                capped_call_ids.append(call_id)
                continue
            used += 1
            raw_input = tu.get("input")
            args = dict(raw_input) if isinstance(raw_input, dict) else {}
            calls_to_run.append((call_id, name, args))

        batch_results = ai_text._run_tool_batch(
            calls_to_run, run_tool, parallel_tools=parallel_tools
        )
        for call_id, name, args, output, ok in batch_results:
            result.runs.append(ai_text.ToolRun(name, args, output, ok))
            tool_result_blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": output or "{}",
                }
            )
            convo_openai.append(
                {"role": "tool", "tool_call_id": call_id, "content": output}
            )
        if capped_call_ids:
            limit_msg = json.dumps(
                {
                    "error": "Tool call limit for this question reached. Answer from the results you have."
                }
            )
            for call_id in capped_call_ids:
                tool_result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": limit_msg,
                    }
                )
                convo_openai.append(
                    {"role": "tool", "tool_call_id": call_id, "content": limit_msg}
                )

        anthropic_msgs.append({"role": "user", "content": tool_result_blocks})

        out_of_time = (time.monotonic() - started) >= deadline_seconds
        last_round = capped or used >= max_tool_calls or rounds >= max_rounds or out_of_time
        if last_round:
            result.stopped = "deadline" if out_of_time else "tool_cap"
        try:
            body = _send(model, allow_domain_tools=not last_round)
        except ai_text.AiUnavailable:
            result.text = ""
            result.stopped = "error"
            return result
        if last_round:
            final_blocks = body.get("content") or []
            for block in final_blocks:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("name") == _SYNTHETIC_ANSWER_TOOL
                    and isinstance(block.get("input"), dict)
                ):
                    result.text = json.dumps(block["input"], ensure_ascii=False)
                    return result
            result.text = _wrap_plain_answer_for_schema(
                _extract_anthropic_text(body),
                response_schema,
                [r.name for r in result.runs if r.ok],
            )
            return result


def iter_anthropic_chat_with_tools(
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
    cancel_event: threading.Event | None = None,
    bypass_cap: bool = False,
    parallel_tools: bool | None = None,
    paid: Any = None,
) -> Iterator[tuple[str, object]]:
    """Same-thread SSE streaming generator over Anthropic Messages API with tools.

    Emits the exact same event protocol as
    :func:`utils.ai_text.iter_responses_chat_with_tools`:
    ``("tool_start", {"name": str, "args": dict})``, ``("delta", str)``,
    and finally ``("result", ChatResult)``. ``paid`` works the same way too.
    """
    from utils import ai_text

    headers = anthropic_headers(bypass_cap=bypass_cap)
    result = paid or ai_text.ChatResult()
    started = time.monotonic()
    per_request = timeout or ai_text.DEFAULT_TIMEOUT_SECONDS
    cap = max(512, int(max_tokens))

    extra_sys, anthropic_msgs = openai_messages_to_anthropic(input_items)
    combined_system = "\n\n".join(
        part for part in ((instructions or "").strip(), extra_sys.strip()) if part
    )
    anthropic_tools = openai_tools_to_anthropic(tools, cache_last=True)

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _stream_round(
        model_name: str,
        *,
        allow_tools: bool,
        allow_cache: bool = True,
    ) -> Iterator[tuple[str, object]]:
        if _is_cancelled():
            return
        payload: dict[str, Any] = {
            "model": model_name,
            "max_tokens": cap,
            "messages": anthropic_msgs,
            "stream": True,
        }
        sys_block = _system_param(combined_system, allow_cache=allow_cache)
        if sys_block is not None:
            payload["system"] = sys_block
        if anthropic_tools:
            if allow_tools:
                payload["tools"] = (
                    anthropic_tools
                    if allow_cache
                    else [
                        {k: v for k, v in t.items() if k != "cache_control"}
                        for t in anthropic_tools
                    ]
                )
                payload["tool_choice"] = {"type": "auto"}
            else:
                # Keep tool definitions in context without allowing new tool calls
                payload["tools"] = (
                    anthropic_tools
                    if allow_cache
                    else [
                        {k: v for k, v in t.items() if k != "cache_control"}
                        for t in anthropic_tools
                    ]
                )
                payload["tool_choice"] = {"type": "none"}

        streamed_chunks: list[str] = []
        blocks_by_index: dict[int, dict[str, Any]] = {}
        tool_json_bufs: dict[int, list[str]] = {}
        usage_in = 0
        usage_cache_create = 0
        usage_cache_read = 0
        usage_out = 0
        saw_any_event = finished = opened = refused = False
        round_t0 = time.perf_counter()

        def _on_open() -> None:
            nonlocal opened
            opened = True

        try:
            sse_kwargs: dict[str, Any] = {"timeout": per_request}
            if cancel_event is not None and ai_text._accepts_kwarg(
                ai_text._post_sse_events, "cancel_event"
            ):
                sse_kwargs["cancel_event"] = cancel_event
            if ai_text._accepts_kwarg(ai_text._post_sse_events, "on_open"):
                sse_kwargs["on_open"] = _on_open
            sse_iter = ai_text._post_sse_events(
                anthropic_messages_url(), payload, headers, **sse_kwargs
            )
            for event_name, data in sse_iter:
                if _is_cancelled():
                    return
                saw_any_event = True
                ev = event_name or str(data.get("type") or "")
                if ev == "message_start":
                    msg_obj = data.get("message")
                    if isinstance(msg_obj, dict) and isinstance(msg_obj.get("usage"), dict):
                        u = msg_obj["usage"]
                        usage_in = int(u.get("input_tokens") or 0)
                        usage_cache_create = int(u.get("cache_creation_input_tokens") or 0)
                        usage_cache_read = int(u.get("cache_read_input_tokens") or 0)
                elif ev == "content_block_start":
                    idx = int(data.get("index") or 0)
                    block = data.get("content_block")
                    if isinstance(block, dict):
                        btype = str(block.get("type") or "")
                        if btype == "text":
                            blocks_by_index[idx] = {
                                "type": "text",
                                "text": str(block.get("text") or ""),
                            }
                            if blocks_by_index[idx]["text"]:
                                streamed_chunks.append(blocks_by_index[idx]["text"])
                                yield ("delta", blocks_by_index[idx]["text"])
                        elif btype == "tool_use":
                            blocks_by_index[idx] = {
                                "type": "tool_use",
                                "id": str(block.get("id") or ""),
                                "name": str(block.get("name") or ""),
                                "input": (
                                    dict(block["input"])
                                    if isinstance(block.get("input"), dict)
                                    else {}
                                ),
                            }
                            tool_json_bufs[idx] = []
                elif ev == "content_block_delta":
                    idx = int(data.get("index") or 0)
                    delta = data.get("delta")
                    if not isinstance(delta, dict):
                        continue
                    dtype = str(delta.get("type") or "")
                    if dtype == "text_delta":
                        chunk = delta.get("text")
                        if isinstance(chunk, str) and chunk:
                            streamed_chunks.append(chunk)
                            blk = blocks_by_index.setdefault(
                                idx, {"type": "text", "text": ""}
                            )
                            blk["text"] = str(blk.get("text") or "") + chunk
                            yield ("delta", chunk)
                    elif dtype == "input_json_delta":
                        part = delta.get("partial_json")
                        if isinstance(part, str) and part:
                            tool_json_bufs.setdefault(idx, []).append(part)
                elif ev == "content_block_stop":
                    idx = int(data.get("index") or 0)
                    if idx in tool_json_bufs and idx in blocks_by_index:
                        raw_json = "".join(tool_json_bufs[idx]).strip()
                        if raw_json:
                            try:
                                parsed = json.loads(raw_json)
                                if isinstance(parsed, dict):
                                    blocks_by_index[idx]["input"] = parsed
                            except ValueError:
                                pass
                elif ev == "message_delta":
                    u = data.get("usage")
                    if isinstance(u, dict) and u.get("output_tokens") is not None:
                        usage_out = int(u.get("output_tokens") or 0)
                elif ev == "error":
                    err = data.get("error")
                    msg = (
                        err.get("message")
                        if isinstance(err, dict)
                        else str(err or "stream error")
                    )
                    raise ai_text.AiUnavailable(f"AI service error: {msg}")
            finished = saw_any_event and not _is_cancelled()
        except ai_text.AiUnavailable as exc:
            refused = not streamed_chunks and exc.kind in ("quota", "access", "refused")
            if _is_cancelled():
                return
            status = getattr(exc, "status_code", None)
            if (
                not streamed_chunks
                and allow_cache
                and status in (400, 422)
                and "cache_control" in str(exc).lower()
            ):
                yield from _stream_round(
                    model_name, allow_tools=allow_tools, allow_cache=False
                )
                return
            raise
        finally:
            # Count it however it ended, as the OpenAI stream does. Claude
            # sends what it read at the start and what it wrote at the end.
            if (opened or saw_any_event) and not refused:
                details = {
                    "prompt_tokens": usage_in + usage_cache_create + usage_cache_read,
                    "completion_tokens": usage_out,
                    "cached_tokens": usage_cache_read,
                    "reasoning_tokens": 0,
                }
                if not finished:
                    guess = ai_text._estimate_usage_details(
                        [combined_system, anthropic_msgs, anthropic_tools],
                        "".join(streamed_chunks),
                    )
                    for name in ("prompt_tokens", "completion_tokens"):
                        details[name] = details[name] or guess[name]
                result.add_usage(model_name, details)
                ai_text._log_usage(
                    "anthropic_stream",
                    model_name,
                    details,
                    latency_ms=int((time.perf_counter() - round_t0) * 1000),
                )

        if _is_cancelled():
            return
        if not saw_any_event:
            raise ai_text.AiUnavailable("AI stream ended without any events.")

        ordered_blocks = [blocks_by_index[k] for k in sorted(blocks_by_index)]
        # Finalize any tool JSON buffers not flushed by content_block_stop
        for idx, parts in tool_json_bufs.items():
            if idx in blocks_by_index and parts and not blocks_by_index[idx].get("input"):
                try:
                    parsed = json.loads("".join(parts))
                    if isinstance(parsed, dict):
                        blocks_by_index[idx]["input"] = parsed
                except ValueError:
                    pass

        tool_uses = [
            b for b in ordered_blocks if b.get("type") == "tool_use" and b.get("name")
        ]
        output_text = "".join(streamed_chunks).strip()
        yield ("_round_done", (ordered_blocks, output_text, tool_uses))

    if _is_cancelled():
        result.stopped = "cancelled"
        yield ("result", result)
        return

    candidates = anthropic_model_candidates(reasoning=reasoning)
    model = candidates[0]
    ordered_blocks: list[dict] = []
    output_text = ""
    tool_uses: list[dict] = []
    for idx, candidate in enumerate(candidates):
        if _is_cancelled():
            result.model = model
            result.stopped = "cancelled"
            yield ("result", result)
            return
        emitted_delta = False
        try:
            model = candidate
            for kind, value in _stream_round(model, allow_tools=bool(anthropic_tools)):
                if kind == "_round_done":
                    ordered_blocks, output_text, tool_uses = value  # type: ignore[misc]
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
        except ai_text.AiUnavailable as exc:
            can_next = (
                not emitted_delta
                and getattr(exc, "allow_fallback", True)
                and idx < len(candidates) - 1
            )
            try:
                from utils.ai_telemetry import record_ai_event

                record_ai_event(
                    kind="anthropic",
                    model=candidate,
                    error=not can_next,
                    fallback=can_next,
                )
            except Exception:  # noqa: BLE001
                pass
            if not can_next:
                raise
    result.model = model

    used = 0
    rounds = 0
    while True:
        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return
        if not tool_uses:
            result.text = output_text.strip()
            yield ("result", result)
            return

        rounds += 1
        anthropic_msgs.append({"role": "assistant", "content": ordered_blocks})
        capped = False
        tool_result_blocks: list[dict] = []
        calls_to_run: list[tuple[str, str, dict]] = []
        capped_call_ids: list[str] = []
        for tu in tool_uses:
            if _is_cancelled():
                result.stopped = "cancelled"
                yield ("result", result)
                return
            name = str(tu.get("name") or "")
            call_id = str(tu.get("id") or "")
            if used >= max_tool_calls:
                capped = True
                capped_call_ids.append(call_id)
                continue
            used += 1
            args = dict(tu.get("input")) if isinstance(tu.get("input"), dict) else {}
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

        batch_results = ai_text._run_tool_batch(
            calls_to_run, run_tool, parallel_tools=parallel_tools
        )

        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return

        for call_id, name, args, output, ok in batch_results:
            result.runs.append(ai_text.ToolRun(name, args, output, ok))
            tool_result_blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": output or "{}",
                }
            )
        if capped_call_ids:
            limit_msg = json.dumps(
                {
                    "error": "Tool call limit for this question reached. Answer from the results you have."
                }
            )
            for call_id in capped_call_ids:
                tool_result_blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": limit_msg,
                    }
                )

        if _is_cancelled():
            result.stopped = "cancelled"
            yield ("result", result)
            return

        anthropic_msgs.append({"role": "user", "content": tool_result_blocks})
        out_of_time = (time.monotonic() - started) >= deadline_seconds
        last_round = capped or used >= max_tool_calls or rounds >= max_rounds or out_of_time
        if last_round:
            result.stopped = "deadline" if out_of_time else "tool_cap"
        try:
            for kind, value in _stream_round(model, allow_tools=not last_round):
                if kind == "_round_done":
                    ordered_blocks, output_text, tool_uses = value  # type: ignore[misc]
                else:
                    yield (kind, value)
        except ai_text.AiUnavailable:
            if _is_cancelled():
                result.stopped = "cancelled"
            else:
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
