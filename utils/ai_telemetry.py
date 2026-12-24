"""Zero-migration AI spend, cache-hit, latency, and fallback telemetry.

Every caller of :mod:`utils.ai_text` and :mod:`utils.anthropic_text` — not
just Ask Spark — reports calls, tokens, cached-token ratio, estimated USD
spend, flex tier usage, errors and fallbacks onto ``/system-health`` and the
Settings AI card, split by feature, model, provider and brand.

Two copies are kept. The hourly rows in ``abuse_usagebucket`` are the lasting
one. The buckets in Django's cache (`ai:tel:v1:h:<YYYYMMDDHH>`) are lost when
the server restarts, because production has no Redis, and are only used when
the table can't be read.

The same totals drive the daily warning and the daily stop
(:func:`is_daily_spend_cap_exceeded`).

All operations are strictly fail-open: cache and database failures never
interrupt AI calls.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import json
import logging
import sys
import threading
import time
from collections.abc import Iterator
from types import FrameType
from typing import Any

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
# Next to that total, one row per hour, feature, provider, model and brand:
# `__ai1|receipt_reading|openai|gpt-6.1-terra|7`. request_count is calls,
# error_count errors, throttled_count fallbacks and response_bytes micro-USD.
# The other counters are a JSON object in `user_agents`.
_DB_DETAIL_PREFIX = "__ai1|"
_DB_DETAIL_COUNTERS = (
    "paid_calls",
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "reasoning_tokens",
    "flex_calls",
    "flex_fallbacks",
    "latency_ms",
)
# One row per overnight batch: `__ai_batch__|batch_abc`. response_bytes is its
# estimated micro-USD, held until the batch is collected. request_count is then
# 1, so the same batch is never counted twice.
_DB_BATCH_PREFIX = "__ai_batch__|"
# Both rows go in one statement, so an AI call costs one round trip. The total
# always comes first, so two calls saving at once can't deadlock.
_DB_UPSERT_PG_SQL = """
INSERT INTO abuse_usagebucket AS b
    (hour, user_id, tenant_id, is_admin, operation, request_count, error_count,
     throttled_count, paged_count, response_bytes, ips, user_agents)
VALUES {rows}
ON CONFLICT (hour, user_id, operation) DO UPDATE SET
    request_count = b.request_count + EXCLUDED.request_count,
    error_count = b.error_count + EXCLUDED.error_count,
    throttled_count = b.throttled_count + EXCLUDED.throttled_count,
    response_bytes = b.response_bytes + EXCLUDED.response_bytes,
    user_agents = CASE
        WHEN jsonb_typeof(EXCLUDED.user_agents) = 'object'
        THEN jsonb_build_object({counters})
        ELSE b.user_agents
    END
"""
_DB_ROW_PG_SQL = "(%s, %s, %s, TRUE, %s, %s, %s, %s, 0, %s, '[]'::jsonb, %s::jsonb)"
_DB_COUNTERS_PG_SQL = ", ".join(
    f"'{name}', COALESCE((b.user_agents->>'{name}')::bigint, 0)"
    f" + COALESCE((EXCLUDED.user_agents->>'{name}')::bigint, 0)"
    for name in _DB_DETAIL_COUNTERS
)
_DB_DETAIL_READ_PG_SQL = """
SELECT operation, MIN(hour), SUM(request_count), SUM(error_count),
       SUM(throttled_count), SUM(response_bytes), {counters}
FROM abuse_usagebucket
WHERE user_id = %s AND hour >= %s AND hour <= %s AND left(operation, {width}) = %s
GROUP BY operation
""".format(
    width=len(_DB_DETAIL_PREFIX),
    counters=", ".join(
        f"SUM(COALESCE((user_agents->>'{name}')::bigint, 0))"
        for name in _DB_DETAIL_COUNTERS
    ),
)

_CTX_FEATURE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "spark_ai_feature", default=""
)
_CTX_TENANT_ID: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "spark_ai_tenant_id", default=None
)
_CTX_TENANT_NAME: contextvars.ContextVar[str] = contextvars.ContextVar(
    "spark_ai_tenant_name", default=""
)
_CTX_CATCH_UP: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "spark_ai_catch_up", default=False
)
_CTX_FAILURES: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "spark_ai_failures", default=None
)

# USD per 1M tokens: (input, cached_input, output). Read on 2026-12-21 from
# https://developers.openai.com/api/docs/pricing and
# https://platform.claude.com/docs/en/about-claude/pricing. The longest name
# that fits wins. Transcription uses the audio input price.
_MODEL_PRICING_PER_M: dict[str, tuple[float, float, float]] = {
    "gpt-6.3-astra": (8.00, 0.40, 40.00),
    "gpt-6.2-sol": (2.00, 0.10, 10.00),
    "gpt-6.1-terra": (1.00, 0.05, 5.00),
    "gpt-6-luna": (0.10, 0.01, 0.50),
    "gpt-5": (1.25, 0.125, 10.00),
    "gpt-5.6-sol": (5.00, 0.50, 30.00),
    "gpt-5.6-terra": (2.00, 0.20, 12.00),
    "gpt-5.6-luna": (0.20, 0.02, 1.20),
    "gpt-5.5": (5.00, 0.50, 30.00),
    "gpt-5.4": (2.50, 0.25, 15.00),
    "gpt-5.4-mini": (0.75, 0.075, 4.50),
    "gpt-5.4-nano": (0.20, 0.02, 1.25),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4o": (2.50, 1.25, 10.00),
    "text-embedding-3-small": (0.02, 0.02, 0.0),
    "text-embedding-3-large": (0.13, 0.13, 0.0),
    "gpt-4o-transcribe": (6.00, 6.00, 10.00),
    "gpt-4o-mini-transcribe": (3.00, 3.00, 5.00),
    "whisper-1": (2.50, 2.50, 0.0),
    "gpt-4o-mini-tts": (0.60, 0.60, 12.00),
    "gpt-image-2.6-sunburst": (8.00, 2.00, 30.00),
    "gpt-image-2.6-flare": (8.00, 2.00, 30.00),
    "gpt-image-1.5": (5.00, 1.25, 40.00),
    "gpt-image-1": (5.00, 1.25, 40.00),
    "gpt-image-1-mini": (2.00, 0.50, 8.00),
    "claude-opus-5": (5.00, 0.50, 25.00),
    "claude-opus-5-5": (4.00, 0.20, 20.00),
    "claude-opus-5-6": (4.00, 0.20, 20.00),
    "claude-sonnet-5": (2.00, 0.20, 10.00),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
    "claude-sonnet-5-6": (2.00, 0.10, 10.00),
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
    "claude-sonnet-4-6": (3.00, 0.30, 15.00),
    "claude-haiku-4-5": (1.00, 0.10, 5.00),
    "claude-opus-4": (15.00, 1.50, 75.00),
}
_DEFAULT_PRICING = (1.00, 0.10, 4.00)
# OpenAI's fee for each web search, on top of the tokens ($10 per 1,000 calls).
WEB_SEARCH_USD_PER_CALL = 0.01

# The helpers every AI call goes through. They are never the feature itself.
_AI_MODULES = frozenset(
    {
        "utils.ai_telemetry",
        "utils.ai_text",
        "utils.anthropic_text",
        "utils.batch_jobs",
        "utils.gemini_text",
    }
)
# Feature names for modules whose own name doesn't say what they do. Any other
# module gives its last part: recaps.photo_check is "photo_check".
_FEATURE_NAMES = {
    "academy.readiness": "training_drafts",
    "academy.training_views": "voice_practice",
    "ambassadors.checkin_receipt_ocr": "check_in_receipts",
    "ambassadors.product_qa": "product_questions",
    "ambassadors.services": "ambassador_search",
    "brand_chat.help_knowledge": "spark_help",
    "brand_chat.service": "ask_spark",
    "chats.ai_assist": "chat_replies",
    "consumer_mentions.tagging": "shopper_comment_tags",
    "documents.ai_verify": "document_check",
    "events.account_map_intel": "account_map",
    "events.bulk_schedule_prompt": "schedule_builder",
    "events.checkin_views": "check_in_voice",
    "events.recap_store_geocoder": "store_lookup",
    "events.retailer_aliases": "retailer_names",
    "hours_check.explain": "hours_check",
    "photo_library.batch_tag": "photo_tags",
    "photo_library.interpret": "photo_search",
    "photo_library.search": "photo_search",
    "photo_library.tagging": "photo_tags",
    "pilot.finance_explain": "finance_notes",
    "pilot.pos_alias_ai": "sales_product_names",
    "pilot.store_match_why": "store_matching",
    "product_knowledge.documents": "product_documents",
    "product_knowledge.retrieval": "product_questions",
    "receipts.ocr": "receipt_uploads",
    "recaps.ai_report_briefs": "report_briefs",
    "recaps.explain_text": "explanations",
    "recaps.recap_ai": "recap_review_notes",
    "recaps.recap_location": "store_lookup",
    "recaps.receipt_reader": "receipt_reading",
    "recaps.retailer_proposals": "retailer_names",
    "recaps.shelf_check": "shelf_photos",
    "recaps.shelf_coach": "shelf_photo_tips",
    "recaps.store_automap": "store_matching",
    "recaps.tally_reader": "tally_sheets",
    "recaps.tenant_sentiment": "brand_sentiment",
    "recaps.triage_why": "triage_notes",
    "recaps.voice_draft": "voice_recap",
    "recaps.voice_intelligence": "shopper_voice",
    "tenants.insights.service": "brand_insights",
    "utils.ai_telemetry_views": "connection_test",
}
# Background jobs that work through a backlog and can wait. They pause at the
# daily warning, so the features people are using keep working up to the stop.
# Only list code that nobody waits on. A job that shares its code with a
# screen uses ``ai_telemetry_context(catch_up=True)`` instead.
_CATCH_UP_MODULES = frozenset(
    {
        "consumer_mentions.tagging",
        "events.retailer_aliases",
        "photo_library.batch_tag",
        "photo_library.tagging",
        "product_knowledge.documents",
        "recaps.management.commands.prebuild_feedback_themes",
        "recaps.photo_picks",
        "recaps.retailer_proposals",
        "utils.batch_jobs",
    }
)
# Collecting a batch that OpenAI already ran costs nothing more.
_BATCH_COLLECT_CALLS = frozenset({"get_batch", "download_file_content"})


@contextlib.contextmanager
def ai_telemetry_context(
    *,
    feature: str | None = None,
    tenant_id: int | None = None,
    tenant_name: str | None = None,
    catch_up: bool | None = None,
) -> Iterator[None]:
    """Attach feature/tenant attribution to nested :mod:`utils.ai_text` calls.

    ``catch_up=True`` marks a background backlog job, which pauses at the
    daily warning instead of the daily stop. A thread pool doesn't carry this
    over: set it inside the function the pool runs.
    """
    t_feat = _CTX_FEATURE.set(feature) if feature is not None else None
    t_tid = _CTX_TENANT_ID.set(tenant_id) if tenant_id is not None else None
    t_tname = _CTX_TENANT_NAME.set(tenant_name) if tenant_name is not None else None
    t_catch = _CTX_CATCH_UP.set(catch_up) if catch_up is not None else None
    try:
        yield
    finally:
        if t_catch is not None:
            _CTX_CATCH_UP.reset(t_catch)
        if t_feat is not None:
            _CTX_FEATURE.reset(t_feat)
        if t_tid is not None:
            _CTX_TENANT_ID.reset(t_tid)
        if t_tname is not None:
            _CTX_TENANT_NAME.reset(t_tname)


@contextlib.contextmanager
def watch_failures() -> Iterator[list[str]]:
    """Collect why AI calls inside the block failed, oldest first.

    The photo helpers return ``None`` for every failure. This gives a caller
    the reason (``AiUnavailable.kind``), so it can wait out an outage instead
    of treating the photo as unreadable.
    """
    kinds: list[str] = []
    token = _CTX_FAILURES.set(kinds)
    try:
        yield kinds
    finally:
        _CTX_FAILURES.reset(token)


def _module_name(frame: FrameType) -> str:
    return str(frame.f_globals.get("__name__") or "")


def _spark_frames() -> Iterator[FrameType]:
    """Spark's own calling code outside the AI helpers, innermost first."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        module = _module_name(frame)
        package = module.split(".", 1)[0]
        if (
            package
            and package != "__main__"
            and package not in sys.stdlib_module_names
            and module not in _AI_MODULES
            and "site-packages" not in frame.f_code.co_filename
        ):
            yield frame
        frame = frame.f_back


def _named_by_caller() -> bool:
    """True when the code that recorded the call is a feature itself, so the
    ``kind`` it gave is already the feature's name."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None and _module_name(frame) == __name__:
        frame = frame.f_back
    return frame is None or _module_name(frame) not in _AI_MODULES


def _feature_name(kind: str) -> str:
    """The one place a call gets its feature name: the label when there is
    one, else the name the feature recorded, else the calling module."""
    label = _CTX_FEATURE.get()
    if not label and not _named_by_caller():
        frame = next(_spark_frames(), None)
        if frame is not None:
            module = _module_name(frame)
            label = _FEATURE_NAMES.get(module) or module.rsplit(".", 1)[-1]
    clean = (label or kind or "unknown").strip().replace("|", "/")
    return clean[:48] or "unknown"


def _brand_of_call() -> int | None:
    """The brand a call is for: the attached one, else the nearest
    ``tenant_id`` (or tenant, recap or event) the calling code is working on.

    Only looks at values already in memory, so it never runs a query.
    """
    attached = _CTX_TENANT_ID.get()
    if attached is not None:
        return attached
    from django.db.models import Model

    for frame in _spark_frames():
        values = frame.f_locals
        tenant_id = values.get("tenant_id")
        if type(tenant_id) is int and tenant_id > 0:
            return tenant_id
        for name in ("tenant", "recap", "event"):
            row = values.get(name)
            if issubclass(type(row), Model):
                column = "id" if type(row).__name__ == "Tenant" else "tenant_id"
                tenant_id = row.__dict__.get(column)
                if type(tenant_id) is int and tenant_id > 0:
                    return tenant_id
    return None


def _provider_of(model: str) -> str:
    """``openai``, ``anthropic`` or ``google``. A takeover such as
    ``openai->anthropic`` belongs to the one that answered."""
    name = (model or "").strip().lower().rsplit("->", 1)[-1]
    if name.startswith(("claude", "anthropic")):
        return "anthropic"
    return "google" if name.startswith("gemini") else "openai"


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    service_tier: str | None = None,
) -> float:
    m = (model or "").strip().lower()
    known = max((name for name in _MODEL_PRICING_PER_M if m.startswith(name)), key=len, default="")
    in_p, cached_p, out_p = _MODEL_PRICING_PER_M.get(known, _DEFAULT_PRICING)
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


def _maybe_close_worker_db_connections() -> None:
    if connection.vendor == "sqlite" or connection.in_atomic_block:
        return
    try:
        close_old_connections()
    except Exception:  # noqa: BLE001
        pass


def _persist_spend_to_db(
    usd: float,
    *,
    when: dt.datetime | None = None,
    detail: tuple[str, int | None, dict[str, int]] | None = None,
) -> None:
    """Fail-open hourly DB mirror for AI spend in ``abuse_usagebucket``.

    ``detail`` is ``(operation, tenant_id, counters)`` for the row that splits
    the hour by feature, provider, model and brand (Postgres only).
    """
    if (usd <= 0 and detail is None) or not _db_access_available():
        return
    micro_usd = max(1, int(round(float(usd) * 1_000_000))) if usd > 0 else 0
    paid = 1 if micro_usd else 0
    hour = _hour_dt(when)
    try:
        _maybe_close_worker_db_connections()
        from utils.abuse.models import UsageBucket

        ctx_mgr = transaction.atomic() if connection.in_atomic_block else contextlib.nullcontext()
        with ctx_mgr:
            if connection.vendor == "postgresql":
                user_id = _DB_SYNTHETIC_USER_ID
                rows = [_DB_ROW_PG_SQL]
                params: list[Any] = [
                    hour, user_id, None, _DB_SPEND_OPERATION, paid, 0, 0, micro_usd, "[]",
                ]
                if detail is not None:
                    operation, tenant_id, counters = detail
                    rows.append(_DB_ROW_PG_SQL)
                    params += [
                        hour,
                        user_id,
                        tenant_id,
                        operation,
                        counters.get("calls", 0),
                        counters.get("errors", 0),
                        counters.get("fallbacks", 0),
                        micro_usd,
                        json.dumps(
                            {name: counters.get(name, 0) for name in _DB_DETAIL_COUNTERS}
                        ),
                    ]
                with connection.cursor() as cur:
                    cur.execute(
                        _DB_UPSERT_PG_SQL.format(
                            rows=", ".join(rows), counters=_DB_COUNTERS_PG_SQL
                        ),
                        params,
                    )
            elif paid:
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


def _detail_operation(feature: str, model: str, tenant_id: int | None) -> str:
    """The saved row's key. Fits the 120 characters ``operation`` allows."""
    clean_model = (model or "unknown").strip().replace("|", "/")[:40]
    return (
        f"{_DB_DETAIL_PREFIX}{feature}|{_provider_of(model)}|{clean_model}|{tenant_id or 0}"
    )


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


def _forget_daily_state() -> None:
    """Look the daily spend up again before the next AI call."""
    try:
        cache.delete(_daily_state_cache_key(*_daily_limits()))
    except Exception:  # noqa: BLE001
        pass


def hold_batch_cost(batch_id: str, usd: float, *, tenant_id: int | None = None) -> None:
    """Count an overnight batch's estimated cost from the moment it is sent,
    until :func:`settle_batch_cost`."""
    if not batch_id or not _db_access_available():
        return
    from utils.abuse.models import UsageBucket

    try:
        with transaction.atomic():
            UsageBucket.objects.create(
                hour=_hour_dt(),
                user_id=_DB_SYNTHETIC_USER_ID,
                tenant_id=tenant_id,
                is_admin=True,
                operation=f"{_DB_BATCH_PREFIX}{batch_id}"[:120],
                response_bytes=int(round(max(0.0, usd) * 1_000_000)),
            )
    except Exception:  # noqa: BLE001 — the batch is already sent
        logger.exception("could not hold the cost of batch %s", batch_id)
    _forget_daily_state()


def settle_batch_cost(batch_id: str) -> bool:
    """Drop a batch's held estimate so its real cost can be counted. ``True``
    only the first time, so collecting it again counts nothing."""
    if not batch_id or not _db_access_available():
        return True
    from utils.abuse.models import UsageBucket

    operation = f"{_DB_BATCH_PREFIX}{batch_id}"[:120]
    try:
        with transaction.atomic():
            rows = UsageBucket.objects.filter(
                user_id=_DB_SYNTHETIC_USER_ID, operation=operation
            )
            first = bool(rows.filter(request_count=0).update(request_count=1, response_bytes=0))
            if not first and not rows.exists():  # sent before costs were held
                UsageBucket.objects.create(
                    hour=_hour_dt(),
                    user_id=_DB_SYNTHETIC_USER_ID,
                    is_admin=True,
                    operation=operation,
                    request_count=1,
                )
                first = True
    except IntegrityError:
        return False
    except Exception:  # noqa: BLE001 — a database problem must not hide the cost
        logger.exception("could not settle the cost of batch %s", batch_id)
        return True
    _forget_daily_state()
    return first


def _held_batch_usd(*, now: dt.datetime | None = None) -> float:
    """The estimates of batches sent in the last 24 hours and not collected."""
    if not _db_access_available():
        return 0.0
    end_hour = _hour_dt(now)
    try:
        from utils.abuse.models import UsageBucket

        ctx_mgr = transaction.atomic() if connection.in_atomic_block else contextlib.nullcontext()
        with ctx_mgr:
            micro = UsageBucket.objects.filter(
                user_id=_DB_SYNTHETIC_USER_ID,
                operation__startswith=_DB_BATCH_PREFIX,
                hour__gte=end_hour - dt.timedelta(hours=23),
                hour__lte=end_hour,
            ).aggregate(micro=Sum("response_bytes"))["micro"]
        return int(micro or 0) / 1_000_000.0
    except Exception:  # noqa: BLE001 — fail open when DB is unavailable
        logger.debug("ai telemetry held batch read skipped", exc_info=True)
        return 0.0


def passes_daily_stop(usd: float) -> bool:
    """True when spending ``usd`` more would go past the daily stop."""
    _warn_usd, stop_usd = _daily_limits()
    if not stop_usd:
        return False
    snap = get_ai_telemetry_snapshot(hours=24, breakdown=False)
    return float(snap["dailySpendUsd"]) + usd > stop_usd


def read_saved_detail(
    *, hours: int = 24, now: dt.datetime | None = None
) -> list[dict[str, Any]] | None:
    """The saved rows of the last ``hours``, one per feature, provider, model
    and brand. ``None`` when they can't be read."""
    if not _db_access_available() or connection.vendor != "postgresql":
        return None
    end_hour = _hour_dt(now)
    start_hour = end_hour - dt.timedelta(hours=max(1, int(hours)) - 1)
    out: list[dict[str, Any]] = []
    try:
        _maybe_close_worker_db_connections()
        ctx_mgr = transaction.atomic() if connection.in_atomic_block else contextlib.nullcontext()
        with ctx_mgr, connection.cursor() as cur:
            cur.execute(
                _DB_DETAIL_READ_PG_SQL,
                [_DB_SYNTHETIC_USER_ID, start_hour, end_hour, _DB_DETAIL_PREFIX],
            )
            for operation, since, calls, errors, fallbacks, micro, *counters in cur.fetchall():
                _prefix, feature, provider, model, tenant_id = str(operation).split("|")
                out.append(
                    {
                        "feature": feature,
                        "provider": provider,
                        "model": model,
                        "tenant_id": int(tenant_id) or None,
                        "since": since,
                        "calls": int(calls or 0),
                        "errors": int(errors or 0),
                        "fallbacks": int(fallbacks or 0),
                        "spend_usd": int(micro or 0) / 1_000_000.0,
                        **{
                            name: int(value or 0)
                            for name, value in zip(_DB_DETAIL_COUNTERS, counters, strict=True)
                        },
                    }
                )
    except Exception:  # noqa: BLE001 — fail open when DB is unavailable
        logger.debug("ai telemetry DB detail read skipped", exc_info=True)
        return None
    return out


def _hour_key(when: dt.datetime | None = None) -> str:
    now = when or timezone.now()
    utc = now.astimezone(dt.timezone.utc)
    return f"{_CACHE_PREFIX}{utc.strftime('%Y%m%d%H')}"


def _empty_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "paid_calls": 0,
        "errors": 0,
        "fallbacks": 0,
        "takeovers": 0,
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
        "by_provider": {},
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
    """Record one successful AI call in the hourly cache bucket and table."""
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
    model = model or "unknown"
    feature = "unknown"
    tid = tenant_id
    is_flex = (service_tier or "").strip().lower() == "flex"
    try:
        feature = _feature_name(kind)
        tid = tenant_id if tenant_id is not None else _brand_of_call()
        tname = (tenant_name or _CTX_TENANT_NAME.get() or "").strip()
        tenant_key = f"{tid}:{tname}" if tid else (tname or "platform")
        key = _hour_key()
        bucket = cache.get(key)
        if not isinstance(bucket, dict):
            bucket = _empty_bucket()
        bucket["calls"] = int(bucket.get("calls", 0)) + 1
        if usd > 0:
            bucket["paid_calls"] = int(bucket.get("paid_calls", 0)) + 1
        if is_flex:
            bucket["flex_calls"] = int(bucket.get("flex_calls", 0)) + 1
        bucket["input_tokens"] = int(bucket.get("input_tokens", 0)) + int(input_tokens or 0)
        bucket["cached_tokens"] = int(bucket.get("cached_tokens", 0)) + int(cached_tokens or 0)
        bucket["output_tokens"] = int(bucket.get("output_tokens", 0)) + int(output_tokens or 0)
        bucket["reasoning_tokens"] = int(bucket.get("reasoning_tokens", 0)) + int(
            reasoning_tokens or 0
        )
        bucket["spend_usd"] = round(float(bucket.get("spend_usd", 0.0)) + usd, 6)
        bucket["latency_ms"] = int(bucket.get("latency_ms", 0)) + max(0, int(latency_ms or 0))
        for dimension, name in (
            ("by_feature", feature),
            ("by_model", model),
            ("by_provider", _provider_of(model)),
            ("by_tenant", tenant_key),
        ):
            _bump_dim(
                bucket.setdefault(dimension, {}),
                name,
                calls=1,
                input_tokens=int(input_tokens or 0),
                cached_tokens=int(cached_tokens or 0),
                output_tokens=int(output_tokens or 0),
                spend_usd=usd,
            )
        cache.set(key, bucket, timeout=_BUCKET_TTL_SECONDS)
    except Exception:  # noqa: BLE001 — telemetry must never break AI calls
        logger.debug("ai telemetry record skipped", exc_info=True)
    _persist_spend_to_db(
        usd,
        detail=(
            _detail_operation(feature, model, tid),
            tid,
            {
                "calls": 1,
                "paid_calls": 1 if usd > 0 else 0,
                "input_tokens": max(0, int(input_tokens or 0)),
                "cached_tokens": max(0, int(cached_tokens or 0)),
                "output_tokens": max(0, int(output_tokens or 0)),
                "reasoning_tokens": max(0, int(reasoning_tokens or 0)),
                "flex_calls": 1 if is_flex else 0,
                "latency_ms": max(0, int(latency_ms or 0)),
            },
        ),
    )
    _forget_daily_state()
    return usd


def record_ai_event(
    *,
    kind: str = "openai",
    model: str = "",
    error: bool = False,
    fallback: bool = False,
    flex_fallback: bool = False,
) -> None:
    """Record an error, model fallback, or flex-tier fallback event.

    Call it while handling the failure, so the reason can be read from it.
    """
    model = model or "unknown"
    takeover = "->" in model
    reason = str(getattr(sys.exc_info()[1], "kind", "") or "other")
    feature = "unknown"
    tid: int | None = None
    try:
        feature = _feature_name(kind)
        tid = _brand_of_call()
        failures = _CTX_FAILURES.get()
        if failures is not None and (error or fallback):
            failures.append(reason)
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
        if takeover and _provider_of(model) == "anthropic":
            bucket["takeovers"] = int(bucket.get("takeovers", 0)) + 1
        if error or fallback:
            dimensions = [("by_feature", feature)]
            # "openai->anthropic" is a hand-over, not a model.
            if not takeover:
                dimensions += [("by_model", model), ("by_provider", _provider_of(model))]
            for dimension, name in dimensions:
                _bump_dim(
                    bucket.setdefault(dimension, {}),
                    name,
                    errors=1 if error else 0,
                    fallbacks=1 if fallback else 0,
                )
        cache.set(key, bucket, timeout=_BUCKET_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        logger.debug("ai telemetry event skipped", exc_info=True)
    _persist_spend_to_db(
        0.0,
        detail=(
            _detail_operation(feature, model, tid),
            tid,
            {
                "errors": 1 if error else 0,
                "fallbacks": 1 if fallback else 0,
                "flex_fallbacks": 1 if flex_fallback else 0,
            },
        ),
    )
    _alert_on_failure(feature=feature, model=model, reason=reason)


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


def _sorted_rows(dim_map: dict[str, dict[str, Any]], *, limit: int = 40) -> list[dict[str, Any]]:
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


def _saved_totals(*, hours: int, now: dt.datetime) -> dict[str, Any] | None:
    """The saved rows added up in the same shape as a cache bucket."""
    rows = read_saved_detail(hours=hours, now=now)
    if rows is None:
        return None
    total = _empty_bucket()
    total["since"] = min((r["since"] for r in rows), default=None)
    names: dict[int, str] = {}
    tenant_ids = {r["tenant_id"] for r in rows if r["tenant_id"]}
    if tenant_ids:
        try:
            from tenants.models import Tenant

            names = dict(Tenant.objects.filter(id__in=tenant_ids).values_list("id", "name"))
        except Exception:  # noqa: BLE001 — a missing name must not hide the numbers
            logger.debug("ai telemetry brand names skipped", exc_info=True)
    for row in rows:
        takeover = "->" in row["model"]
        for field in ("calls", "errors", "fallbacks", "spend_usd", *_DB_DETAIL_COUNTERS):
            total[field] += row[field]
        if takeover and row["provider"] == "anthropic":
            total["takeovers"] += row["fallbacks"]
        tid = row["tenant_id"]
        brand = f"{tid}:{names.get(tid) or f'Brand {tid}'}" if tid else "platform"
        dimensions = [("by_feature", row["feature"])]
        if not takeover:
            dimensions += [("by_model", row["model"]), ("by_provider", row["provider"])]
        if row["calls"]:
            dimensions.append(("by_tenant", brand))
        for dimension, name in dimensions:
            if not (row["calls"] or row["errors"] or row["fallbacks"]):
                continue
            _bump_dim(
                total[dimension],
                name,
                calls=row["calls"],
                errors=row["errors"],
                fallbacks=row["fallbacks"],
                input_tokens=row["input_tokens"],
                cached_tokens=row["cached_tokens"],
                output_tokens=row["output_tokens"],
                spend_usd=row["spend_usd"],
            )
    return total


def _cached_totals(*, hours: int, now: dt.datetime) -> tuple[dict[str, Any], float]:
    """The cache buckets added up, and their spend in the last 24 hours."""
    keys = [_hour_key(now - dt.timedelta(hours=offset)) for offset in range(hours)]
    raw_map: dict[str, Any] = {}
    try:
        # Chunk cache.get_many so 720-hour (30d) lookups stay nimble on Redis.
        for start_idx in range(0, len(keys), 168):
            chunk = cache.get_many(keys[start_idx : start_idx + 168]) or {}
            raw_map.update(chunk)
    except Exception:  # noqa: BLE001
        raw_map = {}

    total = _empty_bucket()
    total["since"] = None
    rolling_24h_spend = 0.0
    for offset, key in enumerate(keys):
        b = raw_map.get(key)
        if not isinstance(b, dict):
            continue
        for field in (
            "calls",
            "errors",
            "fallbacks",
            "takeovers",
            "flex_calls",
            "flex_fallbacks",
            "input_tokens",
            "cached_tokens",
            "output_tokens",
            "reasoning_tokens",
            "latency_ms",
        ):
            total[field] += int(b.get(field, 0))
        total["paid_calls"] += int(b.get("paid_calls" if "paid_calls" in b else "calls", 0))
        bucket_spend = float(b.get("spend_usd", 0.0))
        total["spend_usd"] = round(total["spend_usd"] + bucket_spend, 6)
        if offset < 24:
            rolling_24h_spend = round(rolling_24h_spend + bucket_spend, 6)
        for dimension in ("by_feature", "by_model", "by_provider", "by_tenant"):
            _merge_dims(total[dimension], b.get(dimension))
    return total, rolling_24h_spend


def get_ai_telemetry_snapshot(*, hours: int = 24, breakdown: bool = True) -> dict[str, Any]:
    """Return aggregated AI telemetry over the last ``hours`` (1..720, default 24h).

    ``breakdown=False`` skips reading the saved detail, for the check that
    runs before every AI call and only needs the spend.

    The split comes from the saved rows, or from the cache when the cache
    knows more (a failed write), never from both. Calls that were counted
    before the split was saved are in ``unrecordedCalls`` and
    ``unrecordedSpendUsd``: nothing else is known about them.
    """
    hours = max(1, min(720, int(hours or 24)))
    now = timezone.now().astimezone(dt.timezone.utc)
    detail, rolling_24h_cache_spend = _cached_totals(hours=hours, now=now)
    cache_spend_usd = float(detail["spend_usd"])
    saved = _saved_totals(hours=hours, now=now) if breakdown else None
    if saved is not None and saved["calls"] >= detail["calls"]:
        detail = saved

    in_tok = detail["input_tokens"]
    detail_calls = detail["calls"]
    db_spend_usd, db_calls = _read_db_spend_usd(hours=hours, now=now)
    unrecorded_calls = max(0, db_calls - detail["paid_calls"])
    cache_hit_rate_pct = round((detail["cached_tokens"] / in_tok) * 100.0, 1) if in_tok > 0 else 0.0
    flex_share_pct = round((detail["flex_calls"] / detail_calls) * 100.0, 1) if detail_calls > 0 else 0.0
    avg_latency_ms = round(detail["latency_ms"] / detail_calls) if detail_calls > 0 else 0
    warn_usd, stop_usd = _daily_limits()
    window_spend = max(cache_spend_usd, db_spend_usd)
    window_spend_usd = round(window_spend, 4)
    unrecorded_spend = window_spend - float(detail["spend_usd"])
    if hours == 24:
        daily_spend_usd = window_spend_usd
    else:
        db_24h_spend, _ = _read_db_spend_usd(hours=24, now=now)
        daily_spend_usd = round(max(rolling_24h_cache_spend, db_24h_spend), 4)
    # Batches that were sent count at once: OpenAI charges for them either way.
    held_usd = round(_held_batch_usd(now=now), 4)
    daily_spend_usd = round(daily_spend_usd + held_usd, 4)

    try:
        from utils.anthropic_text import provider_routing_summary

        providers_meta = provider_routing_summary()
    except Exception:  # noqa: BLE001
        providers_meta = {}

    return {
        "windowHours": hours,
        "calls": detail_calls + unrecorded_calls,
        "errors": detail["errors"],
        "fallbacks": detail["fallbacks"],
        "claudeTakeovers": detail["takeovers"],
        "flexCalls": detail["flex_calls"],
        "flexFallbacks": detail["flex_fallbacks"],
        "flexSharePct": flex_share_pct,
        "inputTokens": in_tok,
        "cachedTokens": detail["cached_tokens"],
        "outputTokens": detail["output_tokens"],
        "reasoningTokens": detail["reasoning_tokens"],
        "cacheHitRatePct": cache_hit_rate_pct,
        "avgLatencyMs": avg_latency_ms,
        "windowSpendUsd": window_spend_usd,
        "dailySpendUsd": daily_spend_usd,
        "heldForBatchesUsd": held_usd,
        "dailyWarnUsd": warn_usd,
        "dailyCapUsd": stop_usd,
        "warnExceeded": 0 < warn_usd <= daily_spend_usd,
        "capExceeded": 0 < stop_usd <= daily_spend_usd,
        "recordedCalls": detail_calls,
        "unrecordedCalls": unrecorded_calls,
        "unrecordedSpendUsd": round(unrecorded_spend, 4) if unrecorded_calls else 0.0,
        "detailSince": detail["since"].isoformat() if detail["since"] else None,
        "promptCacheRetention": str(
            getattr(settings, "OPENAI_PROMPT_CACHE_RETENTION", "24h") or ""
        ),
        "storeDisabled": not bool(getattr(settings, "OPENAI_STORE_DEFAULT", False)),
        "providers": providers_meta,
        "byFeature": _sorted_rows(detail["by_feature"]),
        "byModel": _sorted_rows(detail["by_model"]),
        "byProvider": _sorted_rows(detail["by_provider"]),
        "byTenant": _sorted_rows(detail["by_tenant"]),
    }


# ─── Daily warning and daily stop ───────────────────────────────────


def _daily_limits() -> tuple[float, float]:
    """(warning, stop) in USD for a rolling 24 hours. 0 turns one off."""
    return (
        max(0.0, float(getattr(settings, "OPENAI_DAILY_SPEND_WARN_USD", 0.0) or 0.0)),
        max(0.0, float(getattr(settings, "OPENAI_DAILY_SPEND_CAP_USD", 0.0) or 0.0)),
    )


def _daily_state_cache_key(warn_usd: float, stop_usd: float) -> str:
    return f"spark:ai_daily_state:v1:{warn_usd:.4f}:{stop_usd:.4f}"


def _daily_state() -> str:
    """``ok``, ``warn`` or ``stop`` for the last 24 hours of estimated spend.

    Cached in Django's cache for 20 seconds (invalidated on every
    ``record_ai_usage``) so repeated pre-call checks don't execute 24 bucket
    reads + a Postgres SUM query before every AI HTTP request.
    """
    warn_usd, stop_usd = _daily_limits()
    if not warn_usd and not stop_usd:
        return "ok"
    key = _daily_state_cache_key(warn_usd, stop_usd)
    try:
        cached = cache.get(key)
        if cached in ("ok", "warn", "stop"):
            return cached
    except Exception:  # noqa: BLE001
        pass
    snap = get_ai_telemetry_snapshot(hours=24, breakdown=False)
    # The AI call comes next and can take a minute: don't hold a connection.
    _maybe_close_worker_db_connections()
    state = "stop" if snap["capExceeded"] else "warn" if snap["warnExceeded"] else "ok"
    try:
        cache.set(key, state, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    if state != "ok":
        _alert_on_spend(state, float(snap["dailySpendUsd"]), warn_usd, stop_usd)
    return state


def _is_catch_up_call() -> bool:
    """True when a background backlog job is asking (see ``_CATCH_UP_MODULES``)."""
    catch_up = bool(_CTX_CATCH_UP.get())
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        module = _module_name(frame)
        if module == "utils.ai_text" and frame.f_code.co_name in _BATCH_COLLECT_CALLS:
            return False
        catch_up = catch_up or module in _CATCH_UP_MODULES
        frame = frame.f_back
    return catch_up


def is_daily_spend_cap_exceeded() -> bool:
    """True when this call must wait: the last 24 hours reached
    ``OPENAI_DAILY_SPEND_CAP_USD``, or a background catch-up job is asking and
    they reached ``OPENAI_DAILY_SPEND_WARN_USD``."""
    state = _daily_state()
    return state == "stop" or (state == "warn" and _is_catch_up_call())


# How a photo job says that the AI service, and not its own budget, ended it.
_AI_STOPS = ("ai_unavailable", "unavailable", "model_failing", "failures")


def ai_failed_the_run(stopped: str) -> bool:
    """True when a background run ended early because the AI service did not
    answer. False when a daily limit paused it: that is meant to happen, and
    staff get an email about it."""
    return stopped in _AI_STOPS and _daily_state() == "ok"


# ─── Staff alerts ───────────────────────────────────────────────────

_ALERT_EVERY = dt.timedelta(days=1)
# How often one server process looks again whether an alert is due. The daily
# limit itself is kept in the database, so it holds across servers.
_ALERT_CHECK_SECONDS = 3600.0
_alert_checked_at: dict[str, float] = {}
_FAILURE_WORDS = {
    "quota": "its credits ran out or a billing limit was reached",
    "outage": "it was down, too slow or too busy",
    "access": "it did not accept Spark's key or model",
    "refused": "it refused the request",
}


def _alert_on_spend(state: str, spend_usd: float, warn_usd: float, stop_usd: float) -> None:
    spent = f"Spark's AI features used an estimated ${spend_usd:.2f} in the last 24 hours."
    if state == "stop":
        _alert_staff(
            "AI spending reached the daily stop",
            f"{spent} The daily stop is ${stop_usd:.2f}, so every AI feature is off until the "
            "last 24 hours drop below it. Receipts wait and are read later.",
        )
        return
    stop_note = f" The daily stop is ${stop_usd:.2f}." if stop_usd else ""
    _alert_staff(
        "AI spending reached the daily warning",
        f"{spent} The daily warning is ${warn_usd:.2f}.{stop_note} Background catch-up jobs "
        "(photo tags, photo picks, receipts, shelf photos and comment tags) are paused until "
        "the last 24 hours drop below the warning. Everything else keeps working.",
    )


def _alert_on_failure(*, feature: str, model: str, reason: str) -> None:
    what = feature.replace("_", " ")
    if "->" in model:
        if _provider_of(model) == "anthropic":
            why = _FAILURE_WORDS.get(reason, "it returned an error")
            _alert_staff(
                "Claude is answering in place of OpenAI",
                f"OpenAI could not answer because {why}, so Claude took over. "
                f"The first feature this check saw was {what}.",
            )
        return
    if reason == "quota":
        name = "Claude" if _provider_of(model) == "anthropic" else "OpenAI"
        _alert_staff(
            f"{name} credits have run out",
            f"{name} refused a request because the credits ran out or a billing limit was "
            f"reached. The first feature this check saw was {what}. Add credits in the "
            f"{name} account. Receipts wait and are read later.",
        )
    elif reason == "access":
        name = "Claude" if _provider_of(model) == "anthropic" else "OpenAI"
        _alert_staff(
            f"{name} does not accept Spark's key or model",
            f"{name} turned a request down because Spark's key was rejected, has no access, or "
            f"the model {model} does not exist. The first feature this check saw was {what}. "
            f"Check the key and the model name. Receipts and shelf photos wait and are read later.",
        )


def _alert_staff(signature: str, message: str) -> None:
    """Email staff at most once a day per ``signature``, through the backend
    error alerts. Runs on its own thread so the AI call never waits for it."""
    try:
        if not getattr(settings, "BACKEND_ERROR_ALERTS_ENABLED", False):
            return
        checked = _alert_checked_at.get(signature)
        if checked is not None and time.monotonic() - checked < _ALERT_CHECK_SECONDS:
            return
        _alert_checked_at[signature] = time.monotonic()
        # Not a daemon: a catch-up command that pauses here ends right after,
        # and must not take the email down with it.
        threading.Thread(
            target=_send_staff_alert, args=(signature, message), name="spark-ai-alert"
        ).start()
    except Exception:  # noqa: BLE001 — an alert must never break AI calls
        logger.debug("ai spend alert skipped", exc_info=True)


def _send_staff_alert(signature: str, message: str) -> None:
    try:
        from utils.error_monitor import report_backend_error

        report_backend_error(
            signature=signature,
            message=message,
            location="AI spending",
            notice_every=_ALERT_EVERY,
        )
    finally:
        connection.close()
