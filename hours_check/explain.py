"""Optional one-line plain-English reason per flag, written by OpenAI.

The rules decide everything. This only rewords a flag's computed facts into
one sentence for a busy reader, and only when staff ask for it. The model
sees the rule title and its facts (hours, minutes, miles) — never names,
emails, addresses or coordinates. Any failure (no key, timeout, bad reply)
returns None and the page shows the rule's own summary instead.
"""

from __future__ import annotations

import hashlib
import json

from django.core.cache import cache

SYSTEM = (
    "You rewrite one payroll hours-check flag as ONE short plain-English "
    "sentence (max 30 words) for an operations coordinator. Use ONLY the "
    "facts given. Do not add numbers, guesses, accusations or advice. Do not "
    "say the worker did anything wrong; describe what the records show."
)
_BATCH_SYSTEM = (
    "You rewrite each numbered payroll hours-check flag into ONE short plain-English "
    "sentence (max 30 words) for an operations coordinator. Use ONLY the facts given "
    "for that item. Do not add numbers, guesses, accusations, or advice. Do not say "
    "the worker did anything wrong; describe what the records show. Return strict JSON "
    "with one entry per input idx."
)
_BATCH_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["idx", "text"],
                "properties": {
                    "idx": {"type": "integer"},
                    "text": {"type": "string"},
                },
            },
        }
    },
}
_CACHE_SECONDS = 30 * 24 * 3600
MAX_FLAGS = 40


def _prompt(flag) -> str:
    facts = "\n".join(f"- {k}: {v}" for k, v in flag.facts)
    return f"Check: {flag.title}\nFacts:\n{facts}"


def _cache_key(flag) -> str:
    raw = json.dumps([flag.code, flag.facts], sort_keys=True, default=str)
    return "hours_check:reason:" + hashlib.sha256(raw.encode()).hexdigest()[:40]


def _one(flag) -> str | None:
    from utils.ai_text import AiUnavailable, generate_summary

    key = _cache_key(flag)
    hit = cache.get(key)
    if hit:
        return hit
    try:
        text = generate_summary(SYSTEM, _prompt(flag), max_tokens=120, small=True)
    except AiUnavailable:
        return None
    except Exception:  # noqa: BLE001
        return None
    text = " ".join((text or "").split())
    if not text:
        return None
    text = text[:300]
    cache.set(key, text, _CACHE_SECONDS)
    return text


def _batch_explain(flags_with_keys: list[tuple[object, str]]) -> dict[str, str]:
    from utils.ai_text import AiUnavailable, generate_json

    blocks = [
        f"[{idx}]\n{_prompt(flag)}"
        for idx, (flag, _key) in enumerate(flags_with_keys)
    ]
    try:
        parsed = generate_json(
            _BATCH_SYSTEM,
            "\n\n".join(blocks),
            schema=_BATCH_SCHEMA,
            schema_name="hours_check_explanations",
            max_tokens=min(2400, 90 * len(flags_with_keys) + 200),
            small=True,
            service_tier="flex",
            timeout=15.0,
        )
    except AiUnavailable:
        return {}
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for entry in parsed.get("items") or []:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("idx")
        if not isinstance(idx, int) or not (0 <= idx < len(flags_with_keys)):
            continue
        text = " ".join(str(entry.get("text") or "").split())[:300]
        if not text:
            continue
        _flag, key = flags_with_keys[idx]
        out[key] = text
        cache.set(key, text, _CACHE_SECONDS)
    return out


def explain(flags: list) -> dict[int, str]:
    """{id(flag): sentence} for up to MAX_FLAGS flags (highest severity
    first, which is the order callers pass them in)."""
    from django.conf import settings

    if not (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        return {}
    todo = flags[:MAX_FLAGS]
    if not todo:
        return {}
    flag_keys = [(flag, _cache_key(flag)) for flag in todo]
    cached = cache.get_many([key for _, key in flag_keys]) or {}
    out: dict[int, str] = {}
    uncached_by_key: dict[str, list[object]] = {}
    unique_uncached: list[tuple[object, str]] = []
    for flag, key in flag_keys:
        hit = cached.get(key)
        if isinstance(hit, str) and hit:
            out[id(flag)] = hit
            continue
        if key not in uncached_by_key:
            uncached_by_key[key] = []
            unique_uncached.append((flag, key))
        uncached_by_key[key].append(flag)

    if len(unique_uncached) == 1:
        flag, key = unique_uncached[0]
        text = _one(flag)
        if text:
            for dup in uncached_by_key[key]:
                out[id(dup)] = text
    elif len(unique_uncached) > 1:
        batched = _batch_explain(unique_uncached)
        for key, text in batched.items():
            for dup in uncached_by_key.get(key, []):
                out[id(dup)] = text
    return out
