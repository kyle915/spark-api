"""Brand chat limits, read from django.conf.settings with safe defaults so
the feature works without any new env vars."""

from __future__ import annotations

import os

from django.conf import settings


def _get(name: str, default):
    value = getattr(settings, name, None)
    return default if value in (None, "") else value


def _get_env_fallback(name: str, default):
    value = getattr(settings, name, None)
    if value not in (None, ""):
        return value
    env_val = os.environ.get(name)
    if env_val not in (None, ""):
        return env_val
    return default


def _parse_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def enabled() -> bool:
    """Kill switch (BRAND_CHAT_ENABLED). Off → every question is refused."""
    return bool(_get("BRAND_CHAT_ENABLED", True))


def code_interpreter_enabled() -> bool:
    """Allow Responses API code_interpreter container for Python math/tables."""
    return _parse_bool(_get_env_fallback("BRAND_CHAT_CODE_INTERPRETER_ENABLED", False), False)


def code_interpreter_daily_cap_per_tenant() -> int:
    """Max code_interpreter sessions per tenant per Pacific ops day."""
    raw = _get_env_fallback("BRAND_CHAT_CODE_INTERPRETER_DAILY_CAP", 25)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 25


def repeat_cache_ttl_seconds() -> int:
    """Short TTL (seconds) for $0 repeat-answer caching of deterministic questions."""
    raw = _get_env_fallback("BRAND_CHAT_REPEAT_CACHE_TTL_SECONDS", 180)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 180


def questions_per_hour_per_user() -> int:
    return int(_get("BRAND_CHAT_QUESTIONS_PER_HOUR", 20))


def questions_per_day_per_tenant() -> int:
    return int(_get("BRAND_CHAT_QUESTIONS_PER_DAY_PER_TENANT", 150))


def daily_cost_cap_usd() -> float:
    """Estimated spend across every brand per ops day (Pacific)."""
    return float(_get("BRAND_CHAT_DAILY_COST_CAP_USD", 10.0))


def tenant_daily_cost_cap_usd() -> float:
    """Estimated spend for one brand per ops day (Pacific)."""
    return float(_get("BRAND_CHAT_TENANT_DAILY_COST_CAP_USD", 2.0))


def max_tool_calls() -> int:
    return int(_get("BRAND_CHAT_MAX_TOOL_CALLS", 6))


def max_rounds() -> int:
    return int(_get("BRAND_CHAT_MAX_ROUNDS", 4))


def request_timeout_seconds() -> float:
    return float(_get("BRAND_CHAT_REQUEST_TIMEOUT_SECONDS", 30.0))


def turn_deadline_seconds() -> float:
    return float(_get("BRAND_CHAT_TURN_DEADLINE_SECONDS", 60.0))


def history_turns() -> int:
    """Earlier turns of the same conversation sent with a new question."""
    return int(_get("BRAND_CHAT_HISTORY_TURNS", 6))


def _model_default_prices(model: str = "") -> tuple[float, float, float]:
    """(input, cached_input, output) USD per 1M tokens for known Spark models."""
    m = (model or "").strip().lower()
    if m.startswith("gpt-6.3"):
        return (8.00, 0.40, 40.00)
    if m.startswith("gpt-6.2"):
        return (2.00, 0.10, 10.00)
    if m.startswith("gpt-6.1"):
        return (1.00, 0.05, 5.00)
    if m.startswith("gpt-6-luna"):
        return (0.10, 0.01, 0.50)
    if m.startswith("gpt-5"):
        return (1.25, 0.125, 10.00)
    if m.startswith("claude-sonnet-5"):
        return (2.00, 0.10, 10.00)
    if m.startswith("claude-haiku-5"):
        return (0.10, 0.01, 0.50)
    if m.startswith("claude-sonnet-4"):
        return (3.00, 0.30, 15.00)
    if m.startswith("claude-haiku-4"):
        return (1.00, 0.10, 5.00)
    if m.startswith("gpt-4o-mini"):
        return (0.15, 0.075, 0.60)
    if m.startswith("gpt-4o"):
        return (2.50, 1.25, 10.00)
    return (1.25, 0.125, 10.00)


def input_price_per_million_usd(model: str = "") -> float:
    """Estimate only: env override if set, else model-aware default."""
    override = getattr(settings, "BRAND_CHAT_INPUT_PRICE_PER_M_USD", None)
    if override not in (None, ""):
        return float(override)
    return _model_default_prices(model)[0]


def cached_input_price_per_million_usd(model: str = "") -> float:
    """Discounted prompt-cache input price per 1M tokens."""
    override = getattr(settings, "BRAND_CHAT_CACHED_INPUT_PRICE_PER_M_USD", None)
    if override not in (None, ""):
        return float(override)
    return _model_default_prices(model)[1]


def output_price_per_million_usd(model: str = "") -> float:
    override = getattr(settings, "BRAND_CHAT_OUTPUT_PRICE_PER_M_USD", None)
    if override not in (None, ""):
        return float(override)
    return _model_default_prices(model)[2]
