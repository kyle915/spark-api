"""GraphQL surface for the Client Campaign Report (clients schema).

Exposes a single tenant-scoped query — ``campaignReport(requestId: ID!)``
— that returns the aggregate report for one :class:`events.models.Request`
plus a signed share token the web client can turn into a public link /
PDF URL.

Tenant scoping copies the receipts posture
(``receipts.queries._require_admin_or_client`` /
``_enforce_client_tenant``): a client-role user is pinned to their own
tenant; admins (spark-admin / staff / superuser / @igniteproductions.co)
pass through to any tenant. Out-of-scope or missing requests resolve to
``null`` rather than an error, matching the other single-record client
resolvers (``request`` / ``client`` / ``event``).

All heavy lifting lives in :mod:`recaps.report_service`; this module is
just the type mapping + the auth/scoping shell, run via ``sync_to_async``
because the aggregation is synchronous Django ORM.
"""

from __future__ import annotations

import inspect
import logging
import math
import re
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, Literal, assert_never
from urllib.parse import quote, urlencode, urlsplit

import strawberry
from asgiref.sync import sync_to_async
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone

from recaps import report_service
from recaps.aggregates import client_open_q
from recaps.ai_report_briefs import ReportAiBrief
from recaps.photo_reuse import photo_reuse_checks
from recaps.recap_quality import recap_quality_flags
from recaps.recap_review_checks import (
    MAX_REVIEW_FLAG_BATCH,
    flagged_review_checks_for_ids,
    recap_review_checks,
)
from recaps.review_triage import (
    LABEL_CLEAN,
    LABEL_NEEDS_EYES,
    recap_review_triage_for_ids,
)
from recaps.triage_why import attach_triage_why
from recaps.report_tokens import make_report_token
from recaps.tenant_ba_leaderboard import tenant_ba_leaderboard
from recaps.scoped_ai import build_event_scope, build_recap_scope
from recaps.tenant_insights import build_insight_buckets_scoped
from recaps.tenant_sentiment import get_or_refresh_tenant_sentiment
from recaps.field_sampling_report import (
    build_field_sampling_report,
    generate_ai_callout_summary,
)
from recaps.tenant_overview import (
    build_tenant_overview,
    tenant_activation_breakdown,
    tenant_conversion_kpis,
    tenant_event_recap_counts,
    tenant_field_cadence,
    tenant_kpi_comparison,
    tenant_kpi_totals,
    tenant_market_performance,
    tenant_metro_breakdown,
    tenant_monthly_trend,
    tenant_program_health,
    tenant_sku_pulse,
    _event_date_expr,
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
    _tenant_kpi_totals_window,
    _year_bounds,
    sales_program_metrics,
    tenant_tracks_dry_demos,
    tenant_trend_program,
    window_to_inclusive_dates,
)
from utils import security_log
from utils.ai_text import (
    AiUnavailable,
    generate_structured_answer,
    generate_summary,
)
from utils.db import fresh_db_connection, run_offthread
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import (
    IsSparkAdminAccess,
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
)

logger = logging.getLogger(__name__)


async def _run_report_offthread(fn):
    """Run report ORM work off Hypercorn's single ``thread_sensitive=True`` thread."""
    if connection.vendor == "sqlite" or connection.in_atomic_block:
        return await sync_to_async(fn, thread_sensitive=True)()
    return await sync_to_async(fresh_db_connection(fn), thread_sensitive=False)()


def _call_with_supported_kwargs(fn, *args, **kwargs):
    """Forward optional scope kwargs (``states``, ``chains``, ``distributor_ids``)
    only when ``fn`` explicitly accepts them (or accepts ``**kwargs``)."""
    if not kwargs:
        return fn(*args)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(*args, **filtered)


def _normalize_scope_filters(
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> tuple[list[str], list[str], list[int], dict]:
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in (distributor_ids or [])})
    scope_kw: dict = {}
    if norm_states:
        scope_kw["states"] = norm_states
    if norm_chains:
        scope_kw["chains"] = norm_chains
    if norm_dist:
        scope_kw["distributor_ids"] = norm_dist
    return norm_states, norm_chains, norm_dist, scope_kw


def _caller_distributor_ids(
    info: strawberry.Info,
    tenant_id: int | None,
    *,
    is_admin: bool | None = None,
) -> list[int] | None:
    """Resolve assigned Distributor PKs for a non-admin caller, else None."""
    if is_admin is True or info is None:
        return None
    req = getattr(info.context, "request", None)
    user = getattr(req, "user", None) if req is not None else None
    if user is None:
        return None
    from events.distributor_scope import user_distributor_ids

    return user_distributor_ids(user, tenant_id, is_admin=is_admin)


def _recaps_open_to(
    user: Any, tenant_id: int, *, is_custom: bool, own_only: bool
) -> QuerySet:
    """The recaps of one brand that a login outside Ignite can open: those
    ``client_open_q`` keeps, a distributor login's own events only. ``own_only`` is
    an ambassador's login, which opens the recaps it filed in any state."""
    from events.distributor_scope import recap_distributor_q, user_distributor_ids
    from recaps.models import CustomRecap, Recap

    rows: QuerySet = (
        CustomRecap.objects.filter(tenant_id=tenant_id)
        if is_custom
        else Recap.objects.filter(event__tenant_id=tenant_id)
    )
    if own_only:
        return rows.filter(ambassador__user_id=user.pk)
    rows = rows.filter(client_open_q())
    distributor_ids = user_distributor_ids(user, tenant_id, is_admin=False)
    return rows.filter(recap_distributor_q(distributor_ids)) if distributor_ids else rows


# System prompt for the executive-summary generator. Pins the persona +
# the hard constraint that the model must only use the numbers we hand it
# (so it can't hallucinate KPIs the campaign didn't hit).
_AI_SUMMARY_SYSTEM_PROMPT = (
    "You are a field-marketing analyst writing a concise, upbeat but "
    "factual executive summary of a sampling campaign for the brand "
    "client. 2-3 short paragraphs. Use only the numbers provided; do not "
    "invent figures."
)

# Cap the number of consumer quotes we feed the model — a representative
# sample, not the whole highlight reel, keeps the prompt small.
_AI_SUMMARY_MAX_QUOTES = 5

# System prompt for the freeform Q&A generator. Pins the model to the
# provided campaign data only (no invented or estimated numbers) and to a
# concise answer, with an explicit escape hatch when the data can't answer
# the question.
_AI_ANSWER_SYSTEM_PROMPT = (
    "You answer questions about a single field-marketing campaign using "
    "ONLY the provided campaign data. Give a complete, well-structured "
    "answer: lead with a direct response, then back it with the specific "
    "numbers, products, and consumer quotes from the data. Use short "
    "paragraphs or bullet points when they aid clarity. Be thorough but do "
    "not pad or repeat. Never invent or estimate numbers that are not "
    "present in the data. If the data does not contain the answer, say "
    "plainly that it cannot be determined from this campaign's data. "
    "Include a `chart` ONLY when the question is naturally answered by a "
    "visualization — a trend over time, a comparison, or a breakdown — and "
    "build it ONLY from numbers that appear in the provided data (never "
    "invented or estimated). Pick `bar` for comparisons/breakdowns and "
    "`line` for trends over time; `labels` are the categories or time "
    "buckets and each series' `data` aligns one-to-one with them. The "
    "`answer` text must stand on its own and still state the numbers even "
    "when a chart is present. In every other case set `chart` to null."
)

# Hard cap on the inbound question length — keeps the prompt bounded and
# blocks a pathologically long question from blowing up the request.
_AI_ANSWER_MAX_QUESTION_CHARS = 1000

# System prompt for the TENANT-WIDE freeform Q&A generator — the
# client-level sibling of ``_AI_ANSWER_SYSTEM_PROMPT``. Pins the model to
# the single client's aggregated program data only (no invented or
# estimated numbers) and to a concise answer, with an explicit escape
# hatch when the data can't answer the question.
_AI_TENANT_ANSWER_SYSTEM_PROMPT = (
    "You answer questions about ONE field-marketing client's program using "
    "ONLY the provided data, which aggregates all of that client's "
    "campaigns, events, and recaps. Give a complete, well-structured "
    "answer: lead with a direct response, then support it with the "
    "specific numbers, trends, products, and consumer quotes from the "
    "data. Use short paragraphs or bullet points when they aid clarity. Be "
    "thorough but do not pad or repeat. Never invent or estimate numbers "
    "that are not present in the data. If the data does not contain the "
    "answer, say plainly that it cannot be determined from this client's "
    "data. Include a `chart` ONLY when the question is naturally answered "
    "by a visualization — a trend over time, a comparison, or a breakdown — "
    "and build it ONLY from numbers that appear in the provided data (never "
    "invented or estimated). Pick `bar` for comparisons/breakdowns and "
    "`line` for trends over time; `labels` are the categories or time "
    "buckets and each series' `data` aligns one-to-one with them. The "
    "`answer` text must stand on its own and still state the numbers even "
    "when a chart is present. In every other case set `chart` to null."
)

# Recap- and event-scoped sibling of the tenant prompt. Same model stack;
# the data block is one record, so the model must not reach for other stores.
_AI_SCOPED_ANSWER_RULES = (
    "Use ONLY the DATA block. Never invent or estimate a number. Never pull "
    "in another store, another recap, or another event. If the question "
    "cannot be answered from this data, say so plainly. Photo lines are "
    "metadata only (filename and category) — you cannot see image pixels. "
    "If asked what looks off in the photos, say you only have metadata and "
    "comment only on what that metadata shows. Do not approve the recap and "
    "do not propose edited metrics. Include a `chart` only from numbers in "
    "the data; otherwise set `chart` to null. The answer text must still "
    "state any numbers it relies on."
)
_AI_RECAP_ANSWER_SYSTEM_PROMPT = (
    "You answer questions about ONE filed recap. " + _AI_SCOPED_ANSWER_RULES
)
_AI_EVENT_ANSWER_SYSTEM_PROMPT = (
    "You answer questions about ONE event and the recaps filed on it. "
    + _AI_SCOPED_ANSWER_RULES
)


def _answer_system_prompt(kind: Literal["tenant", "recap", "event"]) -> str:
    if kind == "tenant":
        return _AI_TENANT_ANSWER_SYSTEM_PROMPT
    if kind == "recap":
        return _AI_RECAP_ANSWER_SYSTEM_PROMPT
    if kind == "event":
        return _AI_EVENT_ANSWER_SYSTEM_PROMPT
    assert_never(kind)


@strawberry.type
class CampaignReportKpis:
    events: int
    recaps: int
    consumers_reached: int
    samples_distributed: int
    products_sold: int
    cans_sold: int
    packs_sold: int
    total_engagements: int
    first_time_consumers: int
    brand_aware_consumers: int
    willing_to_purchase: int


@strawberry.type
class CampaignReportPhoto:
    url: str
    caption: str | None = None


@strawberry.type
class CampaignReportEventRow:
    id: strawberry.ID
    name: str | None
    date: str | None
    location_name: str | None
    city: str | None
    state: str | None
    coordinates: str | None
    recap_count: int


@strawberry.type
class CampaignReportBa:
    name: str
    is_external: bool
    event_count: int


@strawberry.type
class CampaignReportQuote:
    text: str
    source: str | None = None


@strawberry.type
class CampaignReportRebates:
    submitted: int
    validated: int
    paid: int
    rebate_paid: float
    rebate_committed: float
    receipt_purchase_total: float
    redemption_rate_pct: float | None = None


@strawberry.type
class CampaignReport:
    request_id: strawberry.ID
    brand_name: str
    title: str
    date_range: str | None
    generated_at: str
    share_token: str
    kpis: CampaignReportKpis
    events: list[CampaignReportEventRow]
    photos: list[CampaignReportPhoto]
    ambassadors: list[CampaignReportBa]
    highlights: list[CampaignReportQuote]
    rebates: CampaignReportRebates | None = None


@strawberry.type
class CampaignReportAiSummary:
    """Result of the on-demand AI executive summary.

    ``ok`` is the only field a caller must branch on: when ``true``,
    ``summary`` holds the generated copy and ``reason`` is null; when
    ``false`` (request out of scope, AI unconfigured, or the upstream
    call failed), ``summary`` is ``""`` and ``reason`` carries a short,
    human-readable explanation. The resolver never raises — degradation
    is always a value, never a GraphQL error.
    """

    ok: bool
    summary: str
    reason: str | None = None


@strawberry.type
class AiChartSeries:
    """One named data series within an :class:`AiChart`.

    ``data`` aligns positionally with the parent chart's ``labels`` (one
    value per label). The model builds these ONLY from numbers present in
    the provided data.
    """

    label: str
    data: list[float]


@strawberry.type
class AiChart:
    """An optional, AI-chosen visualization accompanying an answer.

    Returned alongside the text answer ONLY when a question is naturally
    answered by a chart (a trend, comparison, or breakdown); otherwise the
    answer's ``chart`` field is null. ``type`` is ``"bar"`` or ``"line"``;
    ``labels`` are the shared x-axis categories/buckets and each entry of
    ``series`` carries one line/bar's values. The frontend renders this in
    a separate task — the text ``answer`` always stands on its own.
    """

    type: str
    title: str | None
    labels: list[str]
    series: list[AiChartSeries]


# Chart shapes the frontend can render. Anything else from the model is
# treated as "no chart" rather than surfaced raw.
_AI_CHART_TYPES = frozenset({"bar", "line"})


def _build_ai_chart(chart: dict | None) -> AiChart | None:
    """Coerce a model-supplied chart dict into an :class:`AiChart`, or None.

    Defensive on purpose: the chart is a bonus on top of the text answer, so
    a missing, wrong-typed, or malformed chart NEVER raises — it just yields
    ``None`` (the answer is returned regardless). A chart is only built when
    every piece is well-formed: a known ``type``, string ``labels``, and at
    least one series whose ``data`` are all numbers. ``title`` is optional.
    """
    if not isinstance(chart, dict):
        return None

    chart_type = chart.get("type")
    if chart_type not in _AI_CHART_TYPES:
        return None

    raw_labels = chart.get("labels")
    if not isinstance(raw_labels, list) or not all(
        isinstance(label, str) for label in raw_labels
    ):
        return None
    labels = list(raw_labels)

    raw_series = chart.get("series")
    if not isinstance(raw_series, list) or not raw_series:
        return None

    series: list[AiChartSeries] = []
    for item in raw_series:
        if not isinstance(item, dict):
            return None
        series_label = item.get("label")
        raw_data = item.get("data")
        if not isinstance(series_label, str):
            return None
        if not isinstance(raw_data, list) or not all(
            # bool is an int subclass; exclude it so True/False can't pose as
            # a data point. Numbers are normalised to float for the schema.
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in raw_data
        ):
            return None
        series.append(
            AiChartSeries(label=series_label, data=[float(v) for v in raw_data])
        )

    raw_title = chart.get("title")
    title = raw_title if isinstance(raw_title, str) else None

    return AiChart(type=chart_type, title=title, labels=labels, series=series)


@strawberry.type
class CampaignReportAiAnswer:
    """Result of an on-demand freeform Q&A over one campaign's report.

    Mirrors :class:`CampaignReportAiSummary`: ``ok`` is the only field a
    caller must branch on. When ``true``, ``answer`` holds the generated
    response and ``reason`` is null; when ``false`` (no question, request
    out of scope, AI unconfigured, or the upstream call failed),
    ``answer`` is ``""`` and ``reason`` carries a short, human-readable
    explanation. The resolver never raises — degradation is always a
    value, never a GraphQL error.

    ``chart`` is an OPTIONAL visualization the model chose to include when
    the question is naturally answered by one; it is null whenever no chart
    is warranted (or ``ok`` is false). A present-but-garbled chart from the
    model also yields null — the text ``answer`` is never affected.
    """

    ok: bool
    answer: str
    reason: str | None = None
    chart: AiChart | None = None


@strawberry.type
class TenantAiSource:
    """One grounded internal Spark link backing a :class:`TenantAiAnswer`."""

    tool: str
    label: str
    link: str


@strawberry.type
class TenantAiAnswer:
    """Result of an on-demand freeform Q&A over ONE client's whole dataset.

    The client-level sibling of :class:`CampaignReportAiAnswer`: instead of
    one campaign, the answer draws on the tenant's aggregated activity
    (every campaign, event, and recap). ``ok`` is the only field a caller
    must branch on. When ``true``, ``answer`` holds the generated response
    and ``reason`` is null; when ``false`` (no question, tenant out of
    scope / not found, AI unconfigured, or the upstream call failed),
    ``answer`` is ``""`` and ``reason`` carries a short, human-readable
    explanation. The resolver never raises — degradation is always a
    value, never a GraphQL error.

    ``chart`` is an OPTIONAL visualization the model chose to include when
    the question is naturally answered by one; it is null whenever no chart
    is warranted (or ``ok`` is false). A present-but-garbled chart from the
    model also yields null — the text ``answer`` is never affected.

    ``sources`` carries grounded internal Spark navigation links for the
    active scope (recap, event, or tenant overview) so Ask Spark can render
    clickable source chips and 1-click follow-up actions.
    """

    ok: bool
    answer: str
    reason: str | None = None
    chart: AiChart | None = None
    sources: list[TenantAiSource] = strawberry.field(default_factory=list)


_TENANT_AI_SAFE_STORE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TENANT_AI_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
_TENANT_AI_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?!\w)"
)
_TENANT_AI_BA_PLACEHOLDER_RE = re.compile(
    r"\bthe\s+brand\s+ambassador\b", re.IGNORECASE
)
_TENANT_AI_BA_LABEL_RE = re.compile(
    r"\b(?:ba|brand\s+ambassador|ambassador)\s*[:=-]\s*[^,|()]+",
    re.IGNORECASE,
)


def _is_safe_internal_spark_link(link: str) -> bool:
    """Only allow relative internal Spark paths (never external, protocol-relative, or traversal)."""
    clean = (link or "").strip()
    if not clean or any(ch in clean for ch in ("\r", "\n", "\x00")):
        return False
    if not clean.startswith("/") or clean.startswith("//") or clean.startswith("/\\"):
        return False
    parsed = urlsplit(clean)
    if parsed.scheme or parsed.netloc:
        return False
    if ".." in parsed.path.split("/"):
        return False
    return True


def _safe_uuid_token(raw: Any) -> str | None:
    """Extract a canonical UUID string from a raw UUID or Relay global ID, else None."""
    from recaps.scoped_ai import _split_id

    text = str(raw or "").strip()
    if not text:
        return None
    _type_name, token = _split_id(text)
    if not token:
        return None
    try:
        return str(uuid.UUID(token))
    except (ValueError, AttributeError, TypeError):
        return None


def _safe_store_key_token(raw: Any) -> str | None:
    """Validate a store key path segment (alphanumeric, hyphen, underscore only)."""
    text = str(raw or "").strip()
    if not text or not _TENANT_AI_SAFE_STORE_KEY_RE.fullmatch(text):
        return None
    return text


def _scrub_tenant_ai_source_text(
    raw: Any,
    *,
    ba_names: list[str],
    client_safe: bool,
) -> str:
    """Clean a source label / venue query string and scrub BA PII when ``client_safe``."""
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    text = _TENANT_AI_EMAIL_RE.sub("", text)
    text = _TENANT_AI_PHONE_RE.sub("", text)
    if client_safe:
        text = _TENANT_AI_BA_LABEL_RE.sub("", text)
        for name in sorted({n.strip() for n in ba_names if n and n.strip()}, key=len, reverse=True):
            parts = name.split()
            if len(parts) >= 2:
                pattern = r"(?<!\w)" + r"\s+".join(map(re.escape, parts)) + r"(?!\w)"
                text = re.sub(pattern, "", text, flags=re.IGNORECASE)
            elif len(name) >= 3:
                # Single-word BA handle: scrub when exact match or parenthesized/prefixed.
                if text.casefold() == name.casefold():
                    text = ""
                else:
                    text = re.sub(
                        r"\(\s*" + re.escape(name) + r"\s*\)",
                        "",
                        text,
                        flags=re.IGNORECASE,
                    )
                    text = re.sub(
                        r"(?:[-|·:]|\bw\/|\bwith)\s*" + re.escape(name) + r"(?!\w)",
                        "",
                        text,
                        flags=re.IGNORECASE,
                    )
        text = _TENANT_AI_BA_PLACEHOLDER_RE.sub("", text)

    # Remove empty parens/brackets and stray separators left after scrubbing.
    text = re.sub(r"\(\s*[,;:\-|·/]*\s*\)", "", text)
    text = re.sub(r"\[\s*[,;:\-|·/]*\s*\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(?:\s*(?:[-|·:,/]|\bw/|\bwith))+\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^(?:[-|·:,/]\s*)+", "", text)
    text = " ".join(text.split())
    if len(text) > 90:
        text = text[:89].rstrip() + "…"
    return text


def _parse_scope_block_metadata(block: Any) -> dict[str, Any]:
    """Extract header metadata and optional attributes from a ScopeBlock, dict, or string."""
    meta: dict[str, Any] = {
        "scope_header": "",
        "recap_name": "",
        "store_name": "",
        "venue": "",
        "event_name": "",
        "uuid": None,
        "recap_uuid": None,
        "event_uuid": None,
        "is_custom": None,
        "recap_kind": None,
        "store_key": None,
        "ba_names": [],
    }
    if block is None:
        return meta

    def _get(key: str) -> Any:
        if isinstance(block, dict):
            return block.get(key)
        return getattr(block, key, None)

    text = block if isinstance(block, str) else (_get("text") or "")
    for field in (
        "uuid",
        "recap_uuid",
        "event_uuid",
        "is_custom",
        "recap_kind",
        "store_key",
    ):
        val = _get(field)
        if val is not None:
            meta[field] = val

    for field in ("recap_name", "store_name", "venue", "event_name"):
        val = _get(field)
        if isinstance(val, str) and val.strip():
            meta[field] = val.strip()

    raw_ba = _get("ba_names")
    if isinstance(raw_ba, (list, tuple, set)):
        meta["ba_names"].extend(str(n).strip() for n in raw_ba if str(n or "").strip())

    if isinstance(text, str) and text:
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            prefix, value = line.split(":", 1)
            key = prefix.strip().upper()
            val = value.strip()
            if not val:
                continue
            if key == "SCOPE" and not meta["scope_header"]:
                meta["scope_header"] = val
            elif key == "RECAP" and not meta["recap_name"]:
                meta["recap_name"] = val
            elif key == "STORE" and not meta["store_name"]:
                meta["store_name"] = val
            elif key == "VENUE" and not meta["venue"]:
                meta["venue"] = val
            elif key == "EVENT" and not meta["event_name"]:
                meta["event_name"] = val
            elif key == "BA":
                meta["ba_names"].append(val)

    return meta


def _build_tenant_ai_sources(
    scope_kind: Literal["tenant", "recap", "event"],
    block: Any,
    recap_token: str = "",
    event_token: str = "",
    *,
    client_safe: bool = True,
    record_uuid: str | None = None,
    is_custom: bool | None = None,
    store_key: str | None = None,
    store_name: str | None = None,
    ba_names: list[str] | None = None,
) -> list[TenantAiSource]:
    """Build grounded, URL-safe internal Spark source links for a ``tenantAiAnswer`` response."""
    from recaps.scoped_ai import _split_id

    raw_sources: list[TenantAiSource] = []

    if scope_kind == "tenant":
        raw_sources.extend(
            [
                TenantAiSource(
                    tool="tenant_performance",
                    label="Program performance",
                    link="/client-dashboard#performance",
                ),
                TenantAiSource(
                    tool="tenant_recommended_actions",
                    label="Recommended actions",
                    link="/client-dashboard#recommended-actions",
                ),
            ]
        )
    else:
        meta = _parse_scope_block_metadata(block)
        all_ba_names = list(meta["ba_names"])
        if ba_names:
            all_ba_names.extend(str(n).strip() for n in ba_names if str(n or "").strip())

        resolved_store_key = _safe_store_key_token(store_key or meta["store_key"])

        if scope_kind == "recap":
            recap_uuid = (
                _safe_uuid_token(record_uuid)
                or _safe_uuid_token(meta["recap_uuid"])
                or _safe_uuid_token(meta["uuid"])
                or _safe_uuid_token(recap_token)
            )
            if is_custom is not None:
                custom_flag = bool(is_custom)
            elif meta["is_custom"] is not None:
                custom_flag = bool(meta["is_custom"])
            elif meta["recap_kind"]:
                custom_flag = str(meta["recap_kind"]).strip().lower() == "custom"
            elif "(custom)" in meta["scope_header"].lower():
                custom_flag = True
            elif "(legacy)" in meta["scope_header"].lower():
                custom_flag = False
            else:
                type_name, _tok = _split_id(recap_token)
                custom_flag = type_name in {"CustomRecap", "customrecap"}

            if recap_uuid:
                recap_label = (
                    _scrub_tenant_ai_source_text(
                        meta["recap_name"],
                        ba_names=all_ba_names,
                        client_safe=client_safe,
                    )
                    or "Filed recap"
                )
                recap_link = (
                    f"/recap/view-custom/{quote(recap_uuid, safe='')}"
                    if custom_flag
                    else f"/recap/view/{quote(recap_uuid, safe='')}"
                )
                raw_sources.append(
                    TenantAiSource(
                        tool="recap_scope",
                        label=recap_label,
                        link=recap_link,
                    )
                )

            resolved_store = _scrub_tenant_ai_source_text(
                store_name or meta["store_name"] or meta["venue"],
                ba_names=all_ba_names,
                client_safe=client_safe,
            )
            if resolved_store_key:
                raw_sources.append(
                    TenantAiSource(
                        tool="store_profile",
                        label=resolved_store or "Store profile",
                        link=f"/store/{quote(resolved_store_key, safe='')}",
                    )
                )
            elif resolved_store:
                raw_sources.append(
                    TenantAiSource(
                        tool="account_map",
                        label=resolved_store,
                        link=f"/account-map?{urlencode({'q': resolved_store})}",
                    )
                )

            if resolved_store:
                raw_sources.append(
                    TenantAiSource(
                        tool="repeat_wave",
                        label="Schedule repeat wave",
                        link=f"/requests/create?{urlencode({'venue': resolved_store})}",
                    )
                )

        elif scope_kind == "event":
            event_uuid = (
                _safe_uuid_token(record_uuid)
                or _safe_uuid_token(meta["event_uuid"])
                or _safe_uuid_token(meta["uuid"])
                or _safe_uuid_token(event_token)
            )
            if event_uuid:
                event_label = (
                    _scrub_tenant_ai_source_text(
                        meta["event_name"],
                        ba_names=all_ba_names,
                        client_safe=client_safe,
                    )
                    or "Event details"
                )
                raw_sources.append(
                    TenantAiSource(
                        tool="event_scope",
                        label=event_label,
                        link=f"/event/view/{quote(event_uuid, safe='')}",
                    )
                )

            resolved_venue = _scrub_tenant_ai_source_text(
                store_name
                or meta["store_name"]
                or meta["venue"]
                or meta["event_name"],
                ba_names=all_ba_names,
                client_safe=client_safe,
            )
            if resolved_store_key:
                raw_sources.append(
                    TenantAiSource(
                        tool="store_profile",
                        label=resolved_venue or "Store profile",
                        link=f"/store/{quote(resolved_store_key, safe='')}",
                    )
                )
            elif resolved_venue:
                raw_sources.append(
                    TenantAiSource(
                        tool="account_map",
                        label=resolved_venue,
                        link=f"/account-map?{urlencode({'q': resolved_venue})}",
                    )
                )

            if resolved_venue:
                raw_sources.append(
                    TenantAiSource(
                        tool="repeat_wave",
                        label="Schedule repeat wave",
                        link=f"/requests/create?{urlencode({'venue': resolved_venue})}",
                    )
                )

    deduped: list[TenantAiSource] = []
    seen_links: set[str] = set()
    for src in raw_sources:
        if not src.label or not _is_safe_internal_spark_link(src.link):
            continue
        if src.link in seen_links:
            continue
        seen_links.add(src.link)
        deduped.append(src)
    return deduped


def _resolve_recap_source_meta(
    tenant_id: int, raw_id: str, *, client_safe: bool
) -> dict[str, Any]:
    """Best-effort DB metadata lookup for recap-scoped AI source links."""
    try:
        from recaps.models import CustomRecap
        from recaps.scoped_ai import _ba_names, _load_recap, _store_name
        from recaps.store_places import tenant_places

        recap = _load_recap(tenant_id, raw_id, client_safe=client_safe)
        if recap is None:
            return {}
        event_id = getattr(recap, "event_id", None)
        skey: str | None = None
        if event_id:
            try:
                skey = tenant_places(tenant_id).for_event_ids([event_id]).get(event_id)
            except Exception:  # noqa: BLE001
                skey = None
        ba_names = (
            _ba_names([recap], getattr(recap, "event", None)) if client_safe else []
        )
        return {
            "record_uuid": str(recap.uuid) if getattr(recap, "uuid", None) else None,
            "is_custom": isinstance(recap, CustomRecap),
            "store_key": skey,
            "store_name": _store_name(recap) or None,
            "ba_names": ba_names,
        }
    except Exception:  # noqa: BLE001
        return {}


def _resolve_event_source_meta(
    tenant_id: int, raw_id: str, *, client_safe: bool
) -> dict[str, Any]:
    """Best-effort DB metadata lookup for event-scoped AI source links."""
    try:
        from recaps.models import CustomRecap, Recap
        from recaps.scoped_ai import _ba_names, _load_event
        from recaps.store_places import tenant_places

        event = _load_event(tenant_id, raw_id, client_safe=client_safe)
        if event is None:
            return {}
        skey: str | None = None
        try:
            skey = tenant_places(tenant_id).for_event_ids([event.id]).get(event.id)
        except Exception:  # noqa: BLE001
            skey = None

        req = getattr(event, "request", None)
        venue = (
            getattr(getattr(event, "retailer", None), "name", None)
            or getattr(getattr(req, "retailer", None), "name", None)
            or getattr(req, "retailer_name", None)
            or None
        )
        ba_names: list[str] = []
        if client_safe:
            everyone = list(
                Recap.objects.filter(event_id=event.id).select_related(
                    "ambassador__user"
                )
            ) + list(
                CustomRecap.objects.filter(event_id=event.id).select_related(
                    "ambassador__user"
                )
            )
            ba_names = _ba_names(everyone, event)

        return {
            "record_uuid": str(event.uuid) if getattr(event, "uuid", None) else None,
            "store_key": skey,
            "store_name": str(venue).strip() if venue else None,
            "ba_names": ba_names,
        }
    except Exception:  # noqa: BLE001
        return {}


@strawberry.type
class TenantProgramMetrics:
    """Retail-sales program metrics on the Conversion tile's recap set.

    Set only for tenants on the ``sales`` trend series (Torch). Every field
    comes from :func:`recaps.tenant_overview.sales_program_metrics`, so
    Program KPIs, Insights cards and Period comparison reconcile with
    Conversion and the Monthly trend for the same dates.
    """

    recaps: int
    demos: int
    consumers_sampled: int
    units_sold: int
    cans_sold: int
    packs_sold: int
    conversion_pct: float | None
    dry_demos: int
    # Sum of People engaged on counted dry recaps. Not consumers sampled.
    dry_people_engaged: int
    unpaired_dry_demos: int
    first_time_consumers: int
    # Consumers sampled on recaps that asked first-time — Trial quality's base.
    first_time_base: int
    brand_aware_consumers: int
    willing_to_purchase: int


def _program_metrics_from_dict(data: dict | None) -> TenantProgramMetrics | None:
    if not data:
        return None
    return TenantProgramMetrics(**data)


@strawberry.type
class TenantKpiMonth:
    """One calendar month of a tenant's activity for the dashboard trend.

    The structured, chart-friendly companion to a single point on the
    ``tenantKpis.monthlyTrend`` line. ``month`` is ``"YYYY-MM"``; the three
    metrics are database aggregates over that month across both recap
    shapes (see :func:`recaps.tenant_overview.tenant_monthly_trend`).
    """

    month: str
    recaps: int
    engagements: int
    samples: int
    consumers_sampled: int
    units_sold: int


@strawberry.type
class TenantKpiTrendSeries:
    """One bar series on the Monthly trend chart.

    ``key`` names the :class:`TenantKpiMonth` field to plot (camelCase, as
    the client reads it); ``label`` is the legend / axis text.
    """

    key: str
    label: str


_TREND_SERIES = {
    "activity": (
        [
            TenantKpiTrendSeries(key="engagements", label="Engagements"),
            TenantKpiTrendSeries(key="samples", label="Samples"),
        ],
        None,
    ),
    "sales": (
        [
            TenantKpiTrendSeries(key="consumersSampled", label="Consumers sampled"),
            TenantKpiTrendSeries(key="unitsSold", label="Units sold"),
        ],
        "Same basis as Conversion: approved Retail / On-Premise recaps with a "
        "sampled base. Units sold = single cans + packs (1 each).",
    ),
}

_SALES_DRY_DEMO_NOTE = (
    "Dry demos use people engaged as the conversion base. "
    "Product retail uses consumers sampled."
)


def _trend_series_for(program: str | None):
    return _TREND_SERIES.get(program or "activity", _TREND_SERIES["activity"])


@strawberry.type
class TenantKpis:
    """Structured per-tenant KPI roll-up — the visual companion to
    :class:`TenantAiAnswer` (which answers the same tenant's data as text).

    ``events`` / ``recaps`` are headline counts; the nine summable KPIs
    mirror the per-campaign :class:`CampaignReportKpis` field-for-field but
    aggregated across the WHOLE tenant (every campaign, event, and recap,
    both legacy and custom shapes). ``monthly_trend`` is the last twelve
    calendar months of activity, oldest → newest, for the dashboard/pop-up
    line chart. All numbers come from the same
    :func:`recaps.tenant_overview.tenant_kpi_totals` source of truth the
    text overview uses, so the chart and the prose can never disagree.
    """

    events: int
    recaps: int
    consumers_reached: int
    samples_distributed: int
    products_sold: int
    cans_sold: int
    packs_sold: int
    total_engagements: int
    first_time_consumers: int
    brand_aware_consumers: int
    willing_to_purchase: int
    monthly_trend: list[TenantKpiMonth]
    trend_series: list[TenantKpiTrendSeries]
    trend_note: str | None
    program: TenantProgramMetrics | None = None


@strawberry.type
class TenantKpiExplanationField:
    """One form field feeding a KPI tile.

    ``how`` is ``"confirmed"`` (Ignite confirmed what this field counts),
    ``"wording"`` (picked up from the field's wording) or ``"standard"`` (a
    built-in number on every recap). ``value`` is null for a sales program,
    whose tile counts a subset of recaps.
    """

    label: str
    how: str
    value: int | None


@strawberry.type
class TenantKpiExplanationSource:
    """One recap form's share of a KPI tile. ``template_id`` is null for
    recaps filed on the standard (non-custom) form."""

    template_id: strawberry.ID | None
    template_uuid: str | None
    template_name: str
    recaps: int
    value: int | None
    fields: list[TenantKpiExplanationField]


@strawberry.type
class TenantKpiExcludedBucket:
    """Recaps a tile leaves out, and what they would add (null when the sum
    would not be what the tile adds — sales programs count a subset)."""

    key: str
    label: str
    recaps: int
    would_add: int | None


@strawberry.type
class TenantKpiTemplateRef:
    template_id: strawberry.ID
    template_uuid: str | None
    template_name: str


@strawberry.type
class TenantKpiExplanation:
    """Why one Program KPI tile shows its number (:mod:`recaps.kpi_explain`).

    ``total`` is computed by the tile's own aggregation, so it always equals
    the tile. ``recaps_without_value`` counts approved recaps in the window
    that had no answer for this number. ``can_fix_mapping`` is true for
    Ignite staff only.
    """

    metric: str
    label: str
    total: int
    program: bool
    summary: str
    recaps_counted: int
    recaps_in_scope: int
    recaps_without_value: int
    sources: list[TenantKpiExplanationSource]
    excluded: list[TenantKpiExcludedBucket]
    not_tracked: bool
    not_tracked_templates: list[TenantKpiTemplateRef]
    note: str | None
    can_fix_mapping: bool


@strawberry.type
class TenantKpiPending:
    metric: str
    recaps: int
    would_add: int | None


@strawberry.type
class TenantKpiStatus:
    """What the KPI tiles show beside their numbers. Loaded after the tiles,
    never as part of ``tenantKpis``."""

    untracked_metrics: list[str]
    pending: list[TenantKpiPending]


def _explanation_type(data: dict, can_fix: bool) -> TenantKpiExplanation:
    return TenantKpiExplanation(
        metric=data["metric"],
        label=data["label"],
        total=int(data["total"]),
        program=bool(data["program"]),
        summary=data["summary"],
        recaps_counted=int(data["recaps_counted"]),
        recaps_in_scope=int(data["recaps_in_scope"]),
        recaps_without_value=int(data["recaps_without_value"]),
        sources=[
            TenantKpiExplanationSource(
                template_id=(
                    strawberry.ID(str(src["template_id"]))
                    if src["template_id"] is not None
                    else None
                ),
                template_uuid=src.get("template_uuid"),
                template_name=src["template_name"],
                recaps=int(src["recaps"]),
                value=src["value"],
                fields=[
                    TenantKpiExplanationField(
                        label=f["label"], how=f["how"], value=f["value"]
                    )
                    for f in src["fields"]
                ],
            )
            for src in data["sources"]
        ],
        excluded=[
            TenantKpiExcludedBucket(
                key=b["key"],
                label=b["label"],
                recaps=int(b["recaps"]),
                would_add=b["would_add"],
            )
            for b in data["excluded"]
        ],
        not_tracked=bool(data["not_tracked"]),
        not_tracked_templates=[
            TenantKpiTemplateRef(
                template_id=strawberry.ID(str(t["template_id"])),
                template_uuid=t.get("template_uuid"),
                template_name=t["template_name"],
            )
            for t in data["not_tracked_templates"]
        ],
        note=data["note"],
        can_fix_mapping=can_fix,
    )


def _zeroed_tenant_kpis() -> TenantKpis:
    """An all-zero :class:`TenantKpis` with an empty trend.

    The degradation value the ``tenantKpis`` resolver returns when the
    tenant is missing or out of scope — the resolver NEVER raises, matching
    the rest of the report surface.
    """
    return TenantKpis(
        events=0,
        recaps=0,
        consumers_reached=0,
        samples_distributed=0,
        products_sold=0,
        cans_sold=0,
        packs_sold=0,
        total_engagements=0,
        first_time_consumers=0,
        brand_aware_consumers=0,
        willing_to_purchase=0,
        monthly_trend=[],
        trend_series=list(_TREND_SERIES["activity"][0]),
        trend_note=None,
    )


@strawberry.type
class TenantActivationBucket:
    """One Insights activation-type bucket (Retail / On-premise / Events / Other)."""

    key: str
    label: str
    count: int


@strawberry.type
class TenantActivationTypeCount:
    """Raw per-RequestType count that rolls into the Insights buckets."""

    request_type_id: str | None
    name: str
    count: int


@strawberry.type
class TenantActivationBreakdown:
    """Server-side activation-type roll-up for the Insights card.

    ``buckets`` is the fixed Retail / On-premise / Events / Other set (always
    present, zero when empty). ``by_type`` is the underlying RequestType
    GROUP BY for debugging / future drill-down. ``start_date`` / ``end_date``
    echo the inclusive window the resolver applied (null = open side).
    """

    buckets: list[TenantActivationBucket]
    by_type: list[TenantActivationTypeCount]
    start_date: str | None = None
    end_date: str | None = None


def _empty_activation_breakdown(
    start_date: str | None = None, end_date: str | None = None
) -> TenantActivationBreakdown:
    """Zeroed activation breakdown used when tenant is out of scope."""
    return TenantActivationBreakdown(
        buckets=[
            TenantActivationBucket(key="retail", label="Retail samplings", count=0),
            TenantActivationBucket(key="onprem", label="On-premise", count=0),
            TenantActivationBucket(key="event", label="Events", count=0),
            TenantActivationBucket(key="other", label="Other", count=0),
        ],
        by_type=[],
        start_date=start_date,
        end_date=end_date,
    )


def _build_activation_breakdown(
    tenant_id: int,
    start: date | None,
    end: date | None,
    distributor_ids: list[int] | None = None,
) -> TenantActivationBreakdown:
    """Map :func:`tenant_activation_breakdown` dicts onto GraphQL types."""
    from recaps.report_cache import cached_tenant_report

    def _compute() -> TenantActivationBreakdown:
        data = tenant_activation_breakdown(
            tenant_id, start=start, end=end, distributor_ids=distributor_ids
        )
        return TenantActivationBreakdown(
            buckets=[
                TenantActivationBucket(
                    key=b["key"], label=b["label"], count=int(b["count"])
                )
                for b in data["buckets"]
            ],
            by_type=[
                TenantActivationTypeCount(
                    request_type_id=row.get("request_type_id"),
                    name=row["name"],
                    count=int(row["count"]),
                )
                for row in data["by_type"]
            ],
            start_date=start.isoformat() if start else None,
            end_date=end.isoformat() if end else None,
        )

    return cached_tenant_report(
        "tenantActivationBreakdown",
        int(tenant_id),
        {
            "s": start.isoformat() if start else None,
            "e": end.isoformat() if end else None,
            "distributors": distributor_ids or [],
        },
        _compute,
        deepcopy_result=False,
        domain="core_recaps",
    )




@strawberry.type
class TenantProgramHealth:
    """Scheduled → filed → approved funnel for Insights program-health.

    ``scheduled`` / ``filed`` / ``approved`` / ``missing`` are request counts
    in the inclusive date window. Filed excludes empty clock-out shells
    (see :mod:`recaps.filed`). ``start_date`` / ``end_date`` echo the window.

    Client Today uses the thinner :class:`ClientTodayCompletion` rollup
    (``scheduled`` / ``filed`` only, fixed 90d→today) so the bento never
    approximates fill rate from a capped request list.
    """

    scheduled: int
    filed: int
    approved: int
    missing: int
    start_date: str | None = None
    end_date: str | None = None


# Client Today "Recap completion" tile — past N calendar days through today.
# Matches the window the bento used when it tallied ClientWeekAheadQuery rows.
CLIENT_TODAY_COMPLETION_LOOKBACK_DAYS = 90


@strawberry.type
class ClientTodayCompletion:
    """Honest Client Today recap-completion scalars (no row-cap approximation).

    ``scheduled`` = confirmed/completed Requests with ``date`` in the
    inclusive lookback→today window. ``filed`` = those with at least one
    *filed* recap (legacy or custom; empty clock-out shells do not count —
    same definition as :class:`TenantProgramHealth` / :mod:`recaps.filed`).
    """

    scheduled: int
    filed: int
    start_date: str
    end_date: str
    lookback_days: int = CLIENT_TODAY_COMPLETION_LOOKBACK_DAYS


def _empty_program_health(
    start_date: str | None = None, end_date: str | None = None
) -> TenantProgramHealth:
    return TenantProgramHealth(
        scheduled=0,
        filed=0,
        approved=0,
        missing=0,
        start_date=start_date,
        end_date=end_date,
    )


def _build_program_health(
    tenant_id: int,
    start: date | None,
    end: date | None,
    distributor_ids: list[int] | None = None,
) -> TenantProgramHealth:
    from recaps.report_cache import cached_tenant_report

    def _compute() -> TenantProgramHealth:
        data = tenant_program_health(
            tenant_id, start=start, end=end, distributor_ids=distributor_ids
        )
        return TenantProgramHealth(
            scheduled=int(data["scheduled"]),
            filed=int(data["filed"]),
            approved=int(data["approved"]),
            missing=int(data["missing"]),
            start_date=data.get("start_date"),
            end_date=data.get("end_date"),
        )

    return cached_tenant_report(
        "tenantProgramHealth",
        int(tenant_id),
        {
            "s": start.isoformat() if start else None,
            "e": end.isoformat() if end else None,
            "distributors": distributor_ids or [],
        },
        _compute,
        deepcopy_result=False,
        domain="core_recaps",
    )


@strawberry.type
class ConversionWeek:
    """One Monday-to-Sunday week of a conversion window. ``pct`` is null when
    nothing was sold or nothing was counted that week, never 0%."""

    week_start: str
    sold: int
    base: int
    recaps: int
    events: int
    pct: float | None


@strawberry.type
class ConversionMonth:
    """One calendar month of a conversion window, by event date. Counted from
    the recaps, not from the weeks: a week can cross two months."""

    month_start: str
    sold: int
    base: int
    recaps: int
    events: int
    pct: float | None


@strawberry.type
class TenantConversionKpis:
    """Retail + On-Premise conversion for Insights (sold ÷ sampled).

    Numerator is products purchased / cans+packs sold. Product retail's
    denominator is samples given or consumers sampled (never people
    engaged, and never raw engagements when a sampled count exists). A
    dry demo's denominator is people engaged only. Event / Seeding /
    unclassified activations are excluded. ``pct`` is null when either
    side is zero — never invent a rate. ``previous_*`` is the window
    before ``start_date``/``end_date`` (``period_change.previous_window``). ``engagements``
    is the blended CONV denominator kept under that GraphQL name.
    """

    sold: int
    engagements: int
    pct: float | None
    previous_sold: int
    previous_engagements: int
    previous_pct: float | None
    current_label: str | None = None
    previous_label: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    # Dry-demo share of the current window (already inside sold /
    # engagements): purchases, people-engaged base, recap count, and dry
    # demos with no people engaged that couldn't be paired (kept out).
    dry_sold: int = 0
    dry_engagements: int = 0
    dry_recaps: int = 0
    unpaired_dry_recaps: int = 0
    # Recaps behind each window's rate; ``sparse_note`` is set (and the
    # change chip hidden) when either side is under SPARSE_BASE_MIN_RECAPS.
    recaps: int = 0
    previous_recaps: int = 0
    sparse_note: str | None = None
    # Distinct events behind those recaps, and each window by event week: the
    # weeks add up to sold / engagements / recaps / events exactly.
    events: int = 0
    previous_events: int = 0
    by_week: list[ConversionWeek] = strawberry.field(default_factory=list)
    previous_by_week: list[ConversionWeek] = strawberry.field(default_factory=list)
    by_month: list[ConversionMonth] = strawberry.field(default_factory=list)
    previous_by_month: list[ConversionMonth] = strawberry.field(default_factory=list)


@strawberry.type
class TenantFieldCadence:
    """This-week field pulse: scheduled next 7d vs approved recaps last 7d."""

    scheduled_next_7: int
    approved_recaps_last_7: int
    schedule_start: str
    schedule_end: str
    approved_start: str
    approved_end: str


def _empty_conversion_kpis(
    start_date: str | None = None, end_date: str | None = None
) -> TenantConversionKpis:
    return TenantConversionKpis(
        sold=0,
        engagements=0,
        pct=None,
        previous_sold=0,
        previous_engagements=0,
        previous_pct=None,
        current_label=None,
        previous_label=None,
        start_date=start_date,
        end_date=end_date,
    )


def _build_conversion_kpis(
    tenant_id: int,
    start: date,
    end: date,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    channel: str | None = None,
) -> TenantConversionKpis:
    dist_kw = {"distributor_ids": distributor_ids} if distributor_ids else {}
    ch_kw = {"channel": channel} if channel else {}
    data = tenant_conversion_kpis(
        tenant_id, start=start, end=end, states=states, chains=chains, **dist_kw, **ch_kw
    )
    return TenantConversionKpis(
        sold=int(data["sold"]),
        engagements=int(data["engagements"]),
        pct=data.get("pct"),
        previous_sold=int(data["previous_sold"]),
        previous_engagements=int(data["previous_engagements"]),
        previous_pct=data.get("previous_pct"),
        current_label=data.get("current_label"),
        previous_label=data.get("previous_label"),
        start_date=data.get("start_date"),
        end_date=data.get("end_date"),
        dry_sold=int(data.get("dry_sold") or 0),
        dry_engagements=int(data.get("dry_engagements") or 0),
        dry_recaps=int(data.get("dry_recaps") or 0),
        unpaired_dry_recaps=len(data.get("unpaired_dry_recap_ids") or []),
        recaps=int(data.get("recaps") or 0),
        previous_recaps=int(data.get("previous_recaps") or 0),
        sparse_note=data.get("sparse_note"),
        events=int(data.get("events") or 0),
        previous_events=int(data.get("previous_events") or 0),
        by_week=[ConversionWeek(**w) for w in data.get("by_week") or []],
        previous_by_week=[ConversionWeek(**w) for w in data.get("previous_by_week") or []],
        by_month=[ConversionMonth(**m) for m in data.get("by_month") or []],
        previous_by_month=[ConversionMonth(**m) for m in data.get("previous_by_month") or []],
    )


@strawberry.type
class TenantSkuPulseItem:
    """One catalog SKU's samples handed out within :class:`TenantSkuPulse`."""

    product: str
    samples: int


@strawberry.type
class TenantSkuPulse:
    """Top catalog SKUs by samples handed out (approved recaps only).

    ``mode`` is ``\"quantity\"`` when structured sample rows exist, else
    ``\"none\"``. Never invents per-SKU purchased — pair with
    :class:`TenantConversionKpis`.sold for the Retail+On-Prem aggregate.
    """

    mode: str
    items: list[TenantSkuPulseItem]
    total_samples: int
    start_date: str | None = None
    end_date: str | None = None


def _empty_sku_pulse(
    start_date: str | None = None, end_date: str | None = None
) -> TenantSkuPulse:
    return TenantSkuPulse(
        mode="none",
        items=[],
        total_samples=0,
        start_date=start_date,
        end_date=end_date,
    )


def _build_sku_pulse(
    tenant_id: int,
    start: date,
    end: date,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantSkuPulse:
    dist_kw = {"distributor_ids": distributor_ids} if distributor_ids else {}
    data = tenant_sku_pulse(
        tenant_id, start=start, end=end, states=states, chains=chains, **dist_kw
    )
    return TenantSkuPulse(
        mode=str(data.get("mode") or "none"),
        items=[
            TenantSkuPulseItem(
                product=str(row["product"]),
                samples=int(row["samples"]),
            )
            for row in (data.get("items") or [])
        ],
        total_samples=int(data.get("total_samples") or 0),
        start_date=data.get("start_date"),
        end_date=data.get("end_date"),
    )


def _empty_field_cadence() -> TenantFieldCadence:
    today = timezone.localdate()
    return TenantFieldCadence(
        scheduled_next_7=0,
        approved_recaps_last_7=0,
        schedule_start=today.isoformat(),
        schedule_end=(today + timedelta(days=6)).isoformat(),
        approved_start=(today - timedelta(days=6)).isoformat(),
        approved_end=today.isoformat(),
    )


def _build_field_cadence(
    tenant_id: int,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantFieldCadence:
    _ns, _nc, _nd, scope_kw = _normalize_scope_filters(states, chains, distributor_ids)
    data = _call_with_supported_kwargs(tenant_field_cadence, tenant_id, **scope_kw)
    return TenantFieldCadence(
        scheduled_next_7=int(data["scheduled_next_7"]),
        approved_recaps_last_7=int(data["approved_recaps_last_7"]),
        schedule_start=data["schedule_start"],
        schedule_end=data["schedule_end"],
        approved_start=data["approved_start"],
        approved_end=data["approved_end"],
    )


def _empty_client_today_completion(
    start: date, end: date, lookback_days: int
) -> ClientTodayCompletion:
    return ClientTodayCompletion(
        scheduled=0,
        filed=0,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        lookback_days=lookback_days,
    )


def _build_client_today_completion(
    tenant_id: int,
    *,
    lookback_days: int = CLIENT_TODAY_COMPLETION_LOOKBACK_DAYS,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> ClientTodayCompletion:
    """Server rollup for Client Today completion % (uncapped request counts)."""
    end = timezone.localdate()
    start = end - timedelta(days=max(0, int(lookback_days)))
    _ns, _nc, _nd, scope_kw = _normalize_scope_filters(states, chains, distributor_ids)
    data = _call_with_supported_kwargs(
        tenant_program_health, tenant_id, start=start, end=end, **scope_kw
    )
    return ClientTodayCompletion(
        scheduled=int(data["scheduled"]),
        filed=int(data["filed"]),
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        lookback_days=int(lookback_days),
    )


def _build_tenant_kpis(
    tenant_id: int,
    year: int | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantKpis:
    """Assemble the structured :class:`TenantKpis` for one tenant.

    Synchronous Django ORM (the resolver wraps it in ``run_offthread``).
    Pulls the headline counts, the nine summable KPIs, and the monthly
    trend from the shared helpers in :mod:`recaps.tenant_overview` so the
    figures match the plaintext overview exactly.

    ``year=None`` rolls up the tenant's WHOLE history (all-time totals +
    the trailing-twelve-month trend). ``year=Y`` restricts every figure to
    calendar year ``Y`` (and the trend to that year's months), passed
    straight through to the three shared helpers.
    """
    from recaps.report_cache import cached_tenant_report

    norm_states, norm_chains, norm_dist, scope_kw = _normalize_scope_filters(
        states, chains, distributor_ids
    )

    def _compute() -> TenantKpis:
        window = None if year is None else _year_bounds(year)
        if norm_states or norm_chains:
            event_count, recap_count = _tenant_event_recap_counts_window(
                tenant_id, window, **scope_kw
            )
            totals = _tenant_kpi_totals_window(tenant_id, window, **scope_kw)
        else:
            event_count, recap_count = _call_with_supported_kwargs(
                tenant_event_recap_counts, tenant_id, year, **scope_kw
            )
            totals = _call_with_supported_kwargs(
                tenant_kpi_totals, tenant_id, year, **scope_kw
            )
        from tenants.models import Tenant

        program = tenant_trend_program(tenant_id)
        sales = program == Tenant.TREND_SERIES_SALES
        series, note = _trend_series_for(program)
        trend = _call_with_supported_kwargs(
            tenant_monthly_trend, tenant_id, year, sales=sales, **scope_kw
        )
        metrics = None
        if sales:
            if tenant_tracks_dry_demos(tenant_id):
                note = f"{note} {_SALES_DRY_DEMO_NOTE}"
            metrics = _call_with_supported_kwargs(
                sales_program_metrics,
                tenant_id,
                *window_to_inclusive_dates(window),
                **scope_kw,
            )
        return TenantKpis(
            events=event_count,
            recaps=recap_count,
            consumers_reached=totals.consumers_reached,
            samples_distributed=totals.samples_distributed,
            products_sold=totals.products_sold,
            cans_sold=totals.cans_sold,
            packs_sold=totals.packs_sold,
            total_engagements=totals.total_engagements,
            first_time_consumers=totals.first_time_consumers,
            brand_aware_consumers=totals.brand_aware_consumers,
            willing_to_purchase=totals.willing_to_purchase,
            monthly_trend=[
                TenantKpiMonth(
                    month=m.month,
                    recaps=m.recaps,
                    engagements=m.engagements,
                    samples=m.samples,
                    consumers_sampled=m.consumers_sampled,
                    units_sold=m.units_sold,
                )
                for m in trend
            ],
            trend_series=list(series),
            trend_note=note,
            program=_program_metrics_from_dict(metrics),
        )

    cache_params: dict = {"year": year}
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist
    return cached_tenant_report(
        "tenantKpis",
        int(tenant_id),
        cache_params,
        _compute,
        deepcopy_result=False,
        domain="core_recaps",
    )


@strawberry.type
class TenantKpiTotals:
    """A lean, period-scopable KPI roll-up for ONE tenant over ONE window.

    The building block of :class:`TenantKpiComparison`'s two periods. Carries
    the same headline counts + nine summable KPIs as :class:`TenantKpis` but
    WITHOUT the monthly trend (a comparison shows two discrete periods, not a
    series). The figures come from the same
    :func:`recaps.tenant_overview` source of truth the year-scoped
    ``tenantKpis`` uses, so a period here reconciles with that roll-up over a
    matching span. The frontend computes the % deltas between the two periods.
    """

    events: int
    recaps: int
    consumers_reached: int
    samples_distributed: int
    products_sold: int
    cans_sold: int
    packs_sold: int
    total_engagements: int
    first_time_consumers: int
    brand_aware_consumers: int
    willing_to_purchase: int
    program: TenantProgramMetrics | None = None


@strawberry.type
class TenantKpiComparison:
    """"This period vs last" — two COMPLETE periods of a tenant's KPIs.

    The backend answer to month-over-month (and quarter-/year-over-) deltas
    that the year-only ``tenantKpis`` can't express alone: it returns BOTH
    the most recent COMPLETE period of the requested granularity and the
    complete period immediately before it, each a full
    :class:`TenantKpiTotals`, leaving the % deltas to the frontend.

    ``period`` echoes the requested granularity (``"month"`` / ``"quarter"``
    / ``"year"``). ``current_label`` / ``previous_label`` are human labels
    ("May 2026" vs "Apr 2026"; "Q2 2026" vs "Q1 2026"; "2025" vs "2024").

    COMPLETE periods only: ``current`` is the most recent period that has
    fully ELAPSED — never the in-progress month/quarter/year, which would
    manufacture a false drop — and ``previous`` is the complete period before
    it (see :func:`recaps.tenant_overview.tenant_kpi_comparison`).

    Asked with ``start_date`` and ``end_date``, ``current`` is exactly those
    dates, ``previous`` the window before them and ``period`` ``"dates"``.
    """

    period: str
    current_label: str
    previous_label: str
    current: TenantKpiTotals
    previous: TenantKpiTotals
    sparse_note: str | None = None
    # The current dates by calendar month; empty for a ``period`` read.
    months: list[TenantKpiMonth] = strawberry.field(default_factory=list)


def _kpi_totals_from_dict(data: dict) -> TenantKpiTotals:
    """Map one period's plain-dict roll-up onto the :class:`TenantKpiTotals` type.

    The dict is what
    :func:`recaps.tenant_overview.tenant_kpi_comparison` puts in each period
    slot (``events`` / ``recaps`` + the nine KPI keys); every value is
    coerced to ``int`` (defaulting to 0) so a missing key can never raise.
    """
    return TenantKpiTotals(
        events=int(data.get("events", 0) or 0),
        recaps=int(data.get("recaps", 0) or 0),
        consumers_reached=int(data.get("consumers_reached", 0) or 0),
        samples_distributed=int(data.get("samples_distributed", 0) or 0),
        products_sold=int(data.get("products_sold", 0) or 0),
        cans_sold=int(data.get("cans_sold", 0) or 0),
        packs_sold=int(data.get("packs_sold", 0) or 0),
        total_engagements=int(data.get("total_engagements", 0) or 0),
        first_time_consumers=int(data.get("first_time_consumers", 0) or 0),
        brand_aware_consumers=int(data.get("brand_aware_consumers", 0) or 0),
        willing_to_purchase=int(data.get("willing_to_purchase", 0) or 0),
        program=_program_metrics_from_dict(data.get("program")),
    )


def _build_tenant_kpi_comparison(
    tenant_id: int,
    period: str,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantKpiComparison:
    """Assemble the :class:`TenantKpiComparison` for one tenant + granularity."""
    from recaps.report_cache import cached_tenant_report

    norm_states, norm_chains, norm_dist, scope_kw = _normalize_scope_filters(
        states, chains, distributor_ids
    )
    cache_params: dict = {"period": period}
    if start is not None and end is not None:
        cache_params = {"start": start.isoformat(), "end": end.isoformat()}
        scope_kw = {**scope_kw, "start": start, "end": end}
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    data = cached_tenant_report(
        "tenant_kpi_comparison",
        tenant_id,
        cache_params,
        lambda: _call_with_supported_kwargs(
            tenant_kpi_comparison, tenant_id, period, **scope_kw
        ),
        domain="core_recaps",
    )
    return TenantKpiComparison(
        period=data["period"],
        current_label=data["current_label"],
        previous_label=data["previous_label"],
        current=_kpi_totals_from_dict(data["current"]),
        previous=_kpi_totals_from_dict(data["previous"]),
        sparse_note=data.get("sparse_note"),
        months=[TenantKpiMonth(**m) for m in data.get("months") or []],
    )


@strawberry.type
class MarketPerformance:
    """One US state's KPI roll-up for the geographic performance heatmap.

    The per-state companion to :class:`TenantKpis`: instead of one
    tenant-wide total, the ``tenantMarketPerformance`` query returns a list
    of these — one per state the tenant has activity in — so the frontend
    can color a US map. ``state`` is the 2-letter code
    (``events.models.State.code``, e.g. ``"CA"``); the counts and the four
    summable KPIs come from the same source of truth as
    :class:`TenantKpis`, aggregated across BOTH recap shapes but GROUPED BY
    the event's state (see
    :func:`recaps.tenant_overview.tenant_market_performance`).
    ``event_count`` is events with an approved recap; a state with only
    booked events is listed with 0.
    """

    state: str
    event_count: int
    recap_count: int
    consumers_reached: int
    samples_distributed: int
    products_sold: int
    total_engagements: int


def _build_market_performance(
    tenant_id: int,
    year: int | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[MarketPerformance]:
    """Map the per-state dicts to :class:`MarketPerformance` GraphQL rows."""
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {
        "year": year,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "states": norm_states,
        "chains": norm_chains,
    }
    if norm_dist:
        cache_params["dist"] = norm_dist
    dist_kw = {"distributor_ids": norm_dist} if norm_dist else {}
    rows = cached_tenant_report(
        # v2: event_count is events with an approved recap, not every event.
        "tenant_market_performance_v2",
        tenant_id,
        cache_params,
        lambda: tenant_market_performance(
            tenant_id,
            year,
            start=start,
            end=end,
            states=norm_states or None,
            chains=norm_chains or None,
            **dist_kw,
        ),
        domain="core_recaps",
    )
    return [
        MarketPerformance(
            state=row["state"],
            event_count=row["event_count"],
            recap_count=row["recap_count"],
            consumers_reached=row["consumers_reached"],
            samples_distributed=row["samples_distributed"],
            products_sold=row["products_sold"],
            total_engagements=row["total_engagements"],
        )
        for row in rows
    ]


@strawberry.type
class MetroWeekCell:
    """One metro market's KPI roll-up for one ISO week, within a
    :class:`MetroWeek` row of a :class:`TenantMetroBreakdown`.
    """

    metro: str
    event_count: int
    recap_count: int
    consumers_reached: int
    samples_distributed: int
    products_sold: int
    total_engagements: int


@strawberry.type
class MetroWeek:
    """One ISO week's per-metro roll-up rows, within a
    :class:`TenantMetroBreakdown`.
    """

    iso_year: int
    iso_week: int
    week_start: str  # ISO date (YYYY-MM-DD) — the Monday of this ISO week.
    cells: list[MetroWeekCell]


@strawberry.type
class TenantMetroBreakdown:
    """Week-by-metro-market KPI breakdown for tenants whose events follow
    the "<Market> — <Corridor> · <date>" naming convention — Feel Free's
    Guerrilla Field Sampling program, which runs identical weekly shifts
    across several metro markets with no structured city/market field to
    group by (see :func:`recaps.tenant_overview.tenant_metro_breakdown`).

    Deliberately distinct from :class:`MarketPerformance` (US state) and
    the dashboard's retailer-keyed ``marketAnalysis`` — "market" already
    means two other things in this schema, so this type/query is named
    "metro" throughout to avoid colliding with either.

    ``metros`` is every distinct metro label found in the requested window,
    sorted; EMPTY when the tenant's events in-window don't follow the
    naming convention — the frontend hides the whole section on an empty
    list, so this doubles as "does this feature apply to this tenant."
    ``weeks`` is sorted oldest-to-newest.
    """

    metros: list[str]
    weeks: list[MetroWeek]


def _build_metro_breakdown(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantMetroBreakdown:
    """Map :func:`tenant_metro_breakdown`'s dict shape to GraphQL rows."""
    from recaps.report_cache import cached_tenant_report

    def _compute() -> TenantMetroBreakdown:
        data = tenant_metro_breakdown(
            tenant_id, start, end, event_type_id, distributor_ids=distributor_ids
        )
        weeks = [
            MetroWeek(
                iso_year=w["iso_year"],
                iso_week=w["iso_week"],
                week_start=w["week_start"].isoformat(),
                cells=[
                    MetroWeekCell(metro=metro, **kpis)
                    for metro, kpis in w["cells"].items()
                ],
            )
            for w in data["weeks"]
        ]
        return TenantMetroBreakdown(metros=data["metros"], weeks=weeks)

    return cached_tenant_report(
        "tenantMetroBreakdown",
        int(tenant_id),
        {
            "s": start.isoformat(),
            "e": end.isoformat(),
            "et": event_type_id,
            "distributors": distributor_ids or [],
        },
        _compute,
        deepcopy_result=False,
        domain="core_recaps",
    )


@strawberry.type
class BaLeaderboardEntry:
    """One Brand Ambassador's performance row in a tenant's leaderboard.

    The per-BA companion to :class:`TenantKpis` (which rolls a tenant's whole
    program into one total): instead of one row per tenant, the
    ``tenantBaLeaderboard`` query returns one of these per BA who worked for
    the tenant, ranked by performance. Every metric is SCOPED TO THIS TENANT
    (a BA's work for other brands is not counted), aggregated by
    :func:`recaps.tenant_ba_leaderboard.tenant_ba_leaderboard`.

    * ``ba_id`` — the :class:`ambassadors.models.Ambassador` pk.
    * ``name`` — "First Last" (else email, else a placeholder).
    * ``shifts_worked`` — tenant roster rows
      (:class:`ambassadors.models.AmbassadorEvent`).
    * ``recaps_filed`` — legacy + custom recaps the BA filed for the tenant.
    * ``avg_rating`` — mean 1-5 gig rating, or ``null`` when the BA is unrated.
    * ``ratings_count`` — number of ratings behind ``avg_rating`` (0 when unrated).
    * ``reliability_pct`` — completed / assigned % (1 dp) across past shifts
      for the tenant, or ``null`` when there are no eligible past assignments
      (see :func:`recaps.tenant_ba_leaderboard._hours_and_reliability`).
    """

    ba_id: strawberry.ID
    name: str
    shifts_worked: int
    recaps_filed: int
    consumers_reached: int
    samples_distributed: int
    avg_rating: float | None
    ratings_count: int
    reliability_pct: float | None = None
    units_sold: int = 0
    conversion_pct: float | None = None
    hours_worked: float = 0.0
    samples_per_hour: float | None = None
    units_per_hour: float | None = None
    conversion_vs_banner_avg_pts: float | None = None


def _build_ba_leaderboard(
    tenant_id: int,
    year: int | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
    mask_email: bool = False,
) -> list[BaLeaderboardEntry]:
    """Map the per-BA leaderboard dicts to :class:`BaLeaderboardEntry` rows."""
    from recaps.report_cache import cached_tenant_report

    norm_states, norm_chains, norm_dist, scope_kw = _normalize_scope_filters(
        states, chains, distributor_ids
    )
    cache_params: dict = {
        "year": year,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "approved": bool(approved_only),
        # "short", not True: rows cached before names were shortened must not
        # be served after the release.
        "mask": "short" if mask_email else False,
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    rows = cached_tenant_report(
        "tenant_ba_leaderboard",
        tenant_id,
        cache_params,
        lambda: tenant_ba_leaderboard(
            tenant_id,
            year,
            start=start,
            end=end,
            approved_only=approved_only,
            mask_email=mask_email,
            **scope_kw,
        ),
        domain="core_recaps",
    )
    return [
        BaLeaderboardEntry(
            ba_id=strawberry.ID(str(row["ba_id"])),
            name=row["name"],
            shifts_worked=row["shifts_worked"],
            recaps_filed=row["recaps_filed"],
            consumers_reached=int(row.get("consumers_reached", 0) or 0),
            samples_distributed=int(row.get("samples_distributed", 0) or 0),
            avg_rating=row["avg_rating"],
            ratings_count=row["ratings_count"],
            reliability_pct=row.get("reliability_pct"),
            units_sold=int(row.get("units_sold", 0) or 0),
            conversion_pct=row.get("conversion_pct"),
            hours_worked=float(row.get("hours_worked", 0.0) or 0.0),
            samples_per_hour=row.get("samples_per_hour"),
            units_per_hour=row.get("units_per_hour"),
            conversion_vs_banner_avg_pts=row.get("conversion_vs_banner_avg_pts"),
        )
        for row in rows
    ]


# The headline KPIs that have a per-client annual target on
# ``tenants.models.TenantGoal``. Each tuple is
# ``(metric_key, human_label, TenantGoal target field, TenantKpiTotals
# current field)``. ``metric_key`` and ``current`` field share the same
# name as the matching ``TenantKpiTotals`` attribute, so the "current"
# actual is read straight off the year-filtered totals — keeping the
# goal items and the ``tenantKpis`` roll-up on the same source of truth.
#
# Only these four headline KPIs are goal-tracked because ``TenantGoal``
# stores exactly these four target columns (and ``setTenantGoals`` writes
# exactly these four). The other headline KPIs in ``tenant_kpi_totals``
# (first_time_consumers, brand_aware_consumers, willing_to_purchase) have
# no target column and so are not part of the pace-to-target view.
_TENANT_GOAL_METRICS: tuple[tuple[str, str, str, str], ...] = (
    (
        "consumers_reached",
        "Consumers reached",
        "target_consumers_reached",
        "consumers_reached",
    ),
    (
        "samples_distributed",
        "Samples distributed",
        "target_samples_distributed",
        "samples_distributed",
    ),
    (
        "products_sold",
        "Products sold",
        "target_products_sold",
        "products_sold",
    ),
    (
        "total_engagements",
        "Total engagements",
        "target_total_engagements",
        "total_engagements",
    ),
)


@strawberry.type
class TenantGoalItem:
    """Pace-to-target for ONE headline KPI in a given year.

    ``metric`` is the machine key (matches the ``TenantKpiTotals`` field);
    ``label`` is the human-readable name for the UI. ``target`` is the
    client's annual goal for this KPI (0 when none is set) and ``current``
    is the live actual for the same year (from
    :func:`recaps.tenant_overview.tenant_kpi_totals`). ``pace_pct`` is
    ``current / target * 100`` rounded to one decimal, or ``0.0`` when no
    target is set (target ``<= 0``) — it is NOT capped at 100, so a beaten
    goal reads above 100%. ``last_7`` is the same actual over the last 7
    calendar days (today included).
    """

    metric: str
    label: str
    target: int
    current: int
    pace_pct: float
    last_7: int = 0
    expected_pace_pct: float = 0.0
    pace_gap_pts: float = 0.0
    pace_status: str = "on_track"
    projected_year_end: int = 0
    projected_hit_date: str | None = None
    remaining_needed: int = 0
    required_monthly_rate: int = 0
    avg_per_demo: float | None = None
    estimated_demos_needed: int | None = None
    scheduled_demos_remaining: int = 0


@strawberry.type
class TenantGoals:
    """A client's pace-to-target across the goal-tracked headline KPIs.

    ``year`` is the calendar year the targets and actuals are scoped to;
    ``items`` holds one :class:`TenantGoalItem` per goal-tracked headline
    KPI (see :data:`_TENANT_GOAL_METRICS`). The resolver NEVER raises — a
    missing/out-of-scope tenant resolves to ``TenantGoals(year, items=[])``,
    matching the rest of the report surface.
    """

    year: int
    items: list[TenantGoalItem]


from recaps.report_math_helpers import (  # noqa: F401
    _GOAL_CANCELLED_STATUS_SLUGS,
    _compute_goal_forecast,
    _pace_pct,
)


def _scheduled_demos_remaining_qs(
    tenant_id: int,
    year: int,
    today: date,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    """Upcoming scheduled/booked non-cancelled ``Event`` queryset through Dec 31."""
    from django.db.models import Q
    from events.models import Event

    if year < today.year:
        return Event.objects.none()
    start_d = today if year == today.year else date(year, 1, 1)
    end_d = date(year, 12, 31)
    start_dt, end_dt = _inclusive_dates_to_window(start_d, end_d)
    qs = (
        Event.objects.filter(
            tenant_id=tenant_id,
            exclude_from_dashboard=False,
        )
        .filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
        .exclude(status__slug__in=_GOAL_CANCELLED_STATUS_SLUGS)
        .exclude(request__status__slug__in=_GOAL_CANCELLED_STATUS_SLUGS)
        .annotate(_eff_dt=_event_date_expr(""))
        .filter(_eff_dt__gte=start_dt, _eff_dt__lt=end_dt)
    )
    if states:
        from utils.graphql.territory import event_states_q

        st_q = event_states_q(states, prefix="")
        if st_q is not None:
            qs = qs.filter(st_q)
    if chains:
        from utils.graphql.territory import event_chains_q

        ch_q = event_chains_q(chains, prefix="")
        if ch_q is not None:
            qs = qs.filter(ch_q)
    if distributor_ids:
        from events.distributor_scope import event_distributor_q

        qs = qs.filter(event_distributor_q(distributor_ids))
    return qs


def _build_tenant_goals(
    tenant_id: int,
    year: int,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    today: date | None = None,
) -> TenantGoals:
    """Assemble :class:`TenantGoals` with annual forecasting, hit-date ETA,
    and required demo run-rate for one tenant + calendar year. The target is the
    whole brand's, so one distributor's totals come without it."""
    from recaps.report_cache import cached_tenant_report
    from tenants.models import TenantGoal

    ref_today = today or timezone.localdate()
    norm_states, norm_chains, norm_dist, scope_kw = _normalize_scope_filters(
        states, chains, distributor_ids
    )

    def _compute() -> TenantGoals:
        goal = (
            None
            if norm_dist
            else TenantGoal.objects.filter(tenant_id=tenant_id, year=year).first()
        )
        year_window = _year_bounds(year)
        if norm_states or norm_chains:
            totals = _tenant_kpi_totals_window(tenant_id, year_window, **scope_kw)
        else:
            totals = _call_with_supported_kwargs(
                tenant_kpi_totals, tenant_id, year=year, **scope_kw
            )
        recent_7 = _tenant_kpi_totals_window(
            tenant_id,
            _inclusive_dates_to_window(ref_today - timedelta(days=6), ref_today),
            **scope_kw,
        )
        if year == ref_today.year:
            trail30_start = max(date(year, 1, 1), ref_today - timedelta(days=29))
            recent_30 = _tenant_kpi_totals_window(
                tenant_id,
                _inclusive_dates_to_window(trail30_start, ref_today),
                **scope_kw,
            )
        else:
            recent_30 = totals

        ev_count, rec_count = _tenant_event_recap_counts_window(
            tenant_id, year_window, **scope_kw
        )
        completed_demos = ev_count or rec_count

        totals_90 = None
        demos_90 = 0
        if completed_demos == 0 and year == ref_today.year:
            w90 = _inclusive_dates_to_window(ref_today - timedelta(days=89), ref_today)
            ev90, rec90 = _tenant_event_recap_counts_window(
                tenant_id, w90, **scope_kw
            )
            demos_90 = ev90 or rec90
            if demos_90 > 0:
                totals_90 = _tenant_kpi_totals_window(tenant_id, w90, **scope_kw)

        scheduled_remaining = _scheduled_demos_remaining_qs(
            tenant_id, year, ref_today, **scope_kw
        ).count()

        items: list[TenantGoalItem] = []
        for metric, label, target_field, current_field in _TENANT_GOAL_METRICS:
            target = int(getattr(goal, target_field, 0) or 0) if goal else 0
            current = int(getattr(totals, current_field, 0) or 0)
            r30 = int(getattr(recent_30, current_field, 0) or 0)
            v90 = (
                int(getattr(totals_90, current_field, 0) or 0)
                if totals_90 is not None
                else 0
            )
            fc = _compute_goal_forecast(
                year=year,
                today=ref_today,
                target=target,
                current=current,
                recent_30=r30,
                completed_demos=completed_demos,
                scheduled_demos_remaining=scheduled_remaining,
                fallback_val_90=v90,
                fallback_demos_90=demos_90,
            )
            items.append(
                TenantGoalItem(
                    metric=metric,
                    label=label,
                    target=target,
                    current=current,
                    pace_pct=fc["pace_pct"],
                    last_7=int(getattr(recent_7, current_field, 0) or 0),
                    expected_pace_pct=fc["expected_pace_pct"],
                    pace_gap_pts=fc["pace_gap_pts"],
                    pace_status=fc["pace_status"],
                    projected_year_end=fc["projected_year_end"],
                    projected_hit_date=fc["projected_hit_date"],
                    remaining_needed=fc["remaining_needed"],
                    required_monthly_rate=fc["required_monthly_rate"],
                    avg_per_demo=fc["avg_per_demo"],
                    estimated_demos_needed=fc["estimated_demos_needed"],
                    scheduled_demos_remaining=fc["scheduled_demos_remaining"],
                )
            )
        return TenantGoals(year=year, items=items)

    cache_params: dict = {"year": year, "today": ref_today.isoformat()}
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist
    return cached_tenant_report(
        "tenant_goals",
        int(tenant_id),
        cache_params,
        _compute,
        deepcopy_result=False,
        domain="core_recaps",
    )


@strawberry.type
class TenantInsightItem:
    """One proactive "what's notable" insight for a client's dashboard.

    ``title`` is a short headline and ``detail`` a single-sentence
    explanation. ``sentiment`` is one of ``"positive"`` / ``"neutral"`` /
    ``"attention"`` (good / neutral / needs-attention), letting the frontend
    pick a badge colour. ``metric`` is an OPTIONAL short headline figure
    (e.g. ``"12,400"`` or ``"▲ 12% vs Apr"``), null when no single figure
    fits.

    ``key`` is the OPTIONAL stable bucket identifier (``"reach"``,
    ``"sampling"``, ``"sales"``, ``"new_audience"``, ``"momentum"``) the
    deterministic builder emits, so the frontend can pin an icon/order to a
    bucket; it is null for any legacy item that predates the fixed buckets.
    """

    title: str
    detail: str
    sentiment: str
    metric: str | None = None
    key: str | None = None


@strawberry.type
class TenantInsights:
    """Deterministic, computed-live proactive insights for ONE client's program.

    Surfaced on the dashboard WITHOUT the user asking: a short, FIXED list of
    headline buckets (consumers sampled, optional samples handed out when
    distinct, sales, new audience, momentum) computed from the same aggregated
    numbers as :class:`TenantKpis` (see
    :func:`recaps.tenant_insights.build_insight_buckets`). No AI call — the
    buckets are templated and reconcile exactly with the live ``tenantKpis``
    charts, so the cards and the charts can never disagree. The same headcount
    is never labeled both "consumers reached" and "samples handed out".

    ``generated_at`` is the ISO-8601 timestamp the buckets were computed (now),
    or null when degraded. ``items`` is the (possibly empty) list of insights.
    The resolver NEVER raises — a missing/out-of-scope tenant or any failure
    resolves to ``TenantInsights(generated_at=None, items=[])``.
    """

    generated_at: str | None
    items: list[TenantInsightItem]
    scope_label: str | None = None


def _empty_tenant_insights() -> TenantInsights:
    """The degradation value: no timestamp, no items, never an error."""
    return TenantInsights(generated_at=None, items=[])


@strawberry.type
class TenantWeeklyNarration:
    """Latest stored weekly narration. Reading this does not call the model."""

    week_start: str
    week_end: str
    body: str
    filed_recaps: int
    generated_at: str


def _build_tenant_insights_type(
    items: list[dict], generated_at, scope_label: str | None = None
) -> TenantInsights:
    """Map the deterministic bucket dicts + timestamp onto the Strawberry type.

    Defensive: each item is only surfaced when it has a string ``title`` and
    ``detail`` (the builder produces clean dicts, but we never trust the shape
    blindly). ``key`` is carried through when present (one of the stable bucket
    identifiers), null otherwise. ``generated_at`` is rendered as ISO-8601, or
    null when absent.
    """
    out: list[TenantInsightItem] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        detail = item.get("detail")
        if not isinstance(title, str) or not isinstance(detail, str):
            continue
        sentiment = item.get("sentiment")
        if not isinstance(sentiment, str):
            sentiment = "neutral"
        metric = item.get("metric")
        if not isinstance(metric, str):
            metric = None
        key = item.get("key")
        if not isinstance(key, str):
            key = None
        out.append(
            TenantInsightItem(
                title=title,
                detail=detail,
                sentiment=sentiment,
                metric=metric,
                key=key,
            )
        )
    return TenantInsights(
        generated_at=generated_at.isoformat() if generated_at else None,
        items=out,
        scope_label=scope_label,
    )


@strawberry.type
class SentimentTheme:
    """One recurring theme in a tenant's consumer feedback.

    ``label`` is a short human-readable theme (e.g. ``"Loved the flavor"``);
    ``tone`` is one of ``"positive"`` / ``"neutral"`` / ``"negative"`` so the
    frontend can colour it.
    """

    label: str
    tone: str


@strawberry.type
class SentimentQuote:
    """One representative consumer quote, selected VERBATIM from real feedback.

    ``text`` is the quote word-for-word as a consumer gave it (the backend
    drops any quote that isn't present in the gathered feedback, so this is
    never fabricated); ``tone`` is one of ``"positive"`` / ``"neutral"`` /
    ``"negative"``.
    """

    text: str
    tone: str


@strawberry.type
class TenantSentiment:
    """"What people are saying" — AI-summarized consumer sentiment for a client.

    A compact read on how CONSUMERS reacted across a tenant's activations,
    distilled by OpenAI from the free-text feedback on the tenant's recaps and
    cached daily (see :func:`recaps.tenant_sentiment.build_tenant_sentiment`).
    The resolver returns ``null`` (not this type) when there isn't enough
    feedback to summarize or the service is unconfigured/failed, so a populated
    ``TenantSentiment`` always reflects real data.

    * ``overallSentiment`` — ``"positive"`` / ``"mixed"`` / ``"negative"``.
    * ``positivePct`` — retired: it was the model's guess. A query that still
      selects it gets no card at all (see the resolver). Counts are on
      ``tenantVoiceIntelligence.commentTone``.
    * ``summary`` — a 1-2 sentence plain-language summary.
    * ``themes`` — up to five recurring themes (label + tone).
    * ``quotes`` — up to three verbatim consumer quotes (text + tone).
    * ``sampleSize`` — how many feedback snippets the summary was built from.
    * ``generatedAt`` — when the cached snapshot was generated (null if absent).
    """

    overall_sentiment: str
    summary: str
    themes: list[SentimentTheme]
    quotes: list[SentimentQuote]
    sample_size: int
    generated_at: datetime | None
    positive_pct: int | None = strawberry.field(
        default=None,
        deprecation_reason="Was an AI guess. Use tenantVoiceIntelligence.commentTone.",
    )


def _build_tenant_sentiment_type(
    payload: dict, sample_size: int, generated_at
) -> TenantSentiment | None:
    """Map a cleaned sentiment payload + metadata onto the Strawberry type.

    Defensive even though :func:`recaps.tenant_sentiment.build_tenant_sentiment`
    already cleans the payload: a non-dict payload, or one whose summary is
    empty once sentences stating a share are dropped, yields ``None`` (so the
    query resolves to null rather than a half-built object). ``themes`` /
    ``quotes`` are filtered to well-formed entries and each tone falls back to
    ``"neutral"``; ``overallSentiment`` falls back to ``"mixed"``.
    """
    from recaps.tenant_sentiment import summary_text

    summary = summary_text(payload)
    if not summary:
        return None

    overall = payload.get("overall_sentiment")
    if not isinstance(overall, str) or overall not in ("positive", "mixed", "negative"):
        overall = "mixed"

    def _tone(value) -> str:
        if isinstance(value, str) and value in ("positive", "neutral", "negative"):
            return value
        return "neutral"

    themes: list[SentimentTheme] = []
    for item in payload.get("themes") or []:
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        themes.append(SentimentTheme(label=label.strip(), tone=_tone(item.get("tone"))))

    quotes: list[SentimentQuote] = []
    for item in payload.get("quotes") or []:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        quotes.append(SentimentQuote(text=text.strip(), tone=_tone(item.get("tone"))))

    return TenantSentiment(
        overall_sentiment=overall,
        summary=summary,
        themes=themes,
        quotes=quotes,
        sample_size=int(sample_size or 0),
        generated_at=generated_at if isinstance(generated_at, datetime) else None,
    )


@strawberry.type
class RecapQualityFlag:
    """One quality problem found on a recap.

    * ``code`` — a stable machine code (e.g. ``"no_photos"``,
      ``"sold_exceeds_sampled"``) the frontend can switch on / localize.
    * ``label`` — a human-readable description safe to show as-is.
    * ``severity`` — ``"high"`` / ``"medium"`` / ``"low"``.
    """

    code: str
    label: str
    severity: str


@strawberry.type
class RecapQualityResult:
    """The quality read for one recap: a 0-100 score plus the flags raised.

    ``score`` is ``100`` minus the summed per-severity penalties (floored at
    ``0``); ``100`` with an empty ``flags`` list means the recap looks clean
    (and is also what the resolver returns on a missing / out-of-scope recap, so
    the frontend never has to special-case an error). Flags are ordered
    worst-severity-first. See :func:`recaps.recap_quality.recap_quality_flags`.
    """

    score: int
    flags: list[RecapQualityFlag]


@strawberry.type
class RecapPhotoReuseMatch:
    """Another recap that stores the same photo hash or file path."""

    recap_id: str
    event_date: str
    file_url: str


@strawberry.type
class RecapPhotoReuseItem:
    """One photo on the recap under review.

    ``status`` is ``clear`` or ``reused``. There is no score. The check does
    not approve or reject the recap.
    """

    file_id: str
    file_url: str
    status: str
    label: str
    matches: list[RecapPhotoReuseMatch]


@strawberry.type
class RecapPhotoReuseResult:
    """Photo reuse checks for one recap. Not a score."""

    items: list[RecapPhotoReuseItem]


def _build_recap_photo_reuse(result: dict) -> RecapPhotoReuseResult:
    items: list[RecapPhotoReuseItem] = []
    for item in (result or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if status not in ("clear", "reused"):
            status = "clear"
        matches: list[RecapPhotoReuseMatch] = []
        for match in item.get("matches") or []:
            if not isinstance(match, dict):
                continue
            matches.append(
                RecapPhotoReuseMatch(
                    recap_id=str(match.get("recapId") or ""),
                    event_date=str(match.get("eventDate") or ""),
                    file_url=str(match.get("fileUrl") or ""),
                )
            )
        items.append(
            RecapPhotoReuseItem(
                file_id=str(item.get("fileId") or ""),
                file_url=str(item.get("fileUrl") or ""),
                status=status,
                label=str(item.get("label") or ""),
                matches=matches,
            )
        )
    return RecapPhotoReuseResult(items=items)


@strawberry.type
class RecapReviewCheck:
    """One plain rule-based review check beside Approve (roadmap #3).

    ``status`` is ``"pass"`` / ``"flag"`` / ``"na"`` (not applicable —
    the UI hides it). Advisory only: no score, never auto-approves.
    """

    code: str
    label: str
    status: str
    detail: str


@strawberry.type
class RecapReviewFlagSummary:
    """Slim flagged-check badge for the Needs-review list.

    Advisory only — never auto-approves. ``na`` / ``pass`` checks are
    omitted; the list only surfaces what ops should glance at.
    """

    code: str
    label: str


@strawberry.type
class RecapReviewFlagsForRecap:
    """One recap's flagged review-check summary in a batched list response."""

    recap_id: strawberry.ID
    flags: list[RecapReviewFlagSummary]


@strawberry.type
class RecapTriageReason:
    """One reason a recap was labeled Needs Eyes (advisory)."""

    code: str
    label: str
    source: str


@strawberry.type
class RecapReviewTriageForRecap:
    """Clean vs Needs Eyes label for one recap in the admin queue.

    Staff only. Never auto-approves. ``label`` is ``clean`` or
    ``needs_eyes``; ``reasons`` lists the signals that tipped Needs Eyes.
    ``why`` is a short sentence for Needs Eyes only (null when Clean). The
    sentence does not change the label. ``merchandising_signals`` lists
    advisory retail merchandising/shelf signals surfaced alongside triage.
    """

    recap_id: strawberry.ID
    label: str
    reasons: list[RecapTriageReason]
    why: str | None
    why_source: str
    merchandising_signals: list[RecapTriageReason] = strawberry.field(
        default_factory=list
    )


def _parse_triage_reasons(items: Any) -> list[RecapTriageReason]:
    out: list[RecapTriageReason] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        code, lab, source = item.get("code"), item.get("label"), item.get("source")
        if (
            isinstance(code, str)
            and code
            and isinstance(lab, str)
            and lab
            and isinstance(source, str)
            and source
        ):
            out.append(RecapTriageReason(code=code, label=lab, source=source))
    return out


def _build_recap_triage(
    result: dict,
) -> tuple[str, list[RecapTriageReason], str | None, str, list[RecapTriageReason]]:
    raw_label = (result or {}).get("label")
    label = (
        LABEL_NEEDS_EYES
        if raw_label == LABEL_NEEDS_EYES
        else LABEL_CLEAN
    )
    reasons = _parse_triage_reasons((result or {}).get("reasons"))
    merchandising_signals = _parse_triage_reasons(
        (result or {}).get("merchandising_signals")
    )
    why = (result or {}).get("why")
    why_source = (result or {}).get("why_source") or ""
    if label != LABEL_NEEDS_EYES or not isinstance(why, str) or not why.strip():
        return label, reasons, None, "", merchandising_signals
    if why_source not in ("rules", "model"):
        why_source = "rules"
    return label, reasons, why.strip(), why_source, merchandising_signals


async def _viewer_is_ignite_staff(info) -> bool:
    """DB-backed Spark admin check for the request user. The JWT user's role
    does not hydrate inside async resolvers, so ``user.role`` is never read
    here; ``resolve_request_user_access`` re-reads it. Any failure is
    "not staff"."""
    from utils.graphql.permissions import (
        _is_admin_access,
        resolve_request_user_access,
    )

    try:
        user = info.context.request.user
        if not user or not user.is_authenticated:
            return False
        return bool(_is_admin_access(*await resolve_request_user_access(user)))
    except Exception:
        return False


def _build_recap_review_checks(result) -> list[RecapReviewCheck]:
    checks: list[RecapReviewCheck] = []
    for item in result or []:
        if not isinstance(item, dict):
            continue
        code, label = item.get("code"), item.get("label")
        if not (isinstance(code, str) and code and isinstance(label, str) and label):
            continue
        status = item.get("status")
        if status not in ("pass", "flag", "na"):
            status = "na"
        detail = item.get("detail")
        checks.append(
            RecapReviewCheck(
                code=code, label=label, status=status,
                detail=detail if isinstance(detail, str) else "",
            )
        )
    return checks


def _build_recap_review_flag_summaries(result) -> list[RecapReviewFlagSummary]:
    flags: list[RecapReviewFlagSummary] = []
    for item in result or []:
        if not isinstance(item, dict):
            continue
        code, label = item.get("code"), item.get("label")
        if isinstance(code, str) and code and isinstance(label, str) and label:
            flags.append(RecapReviewFlagSummary(code=code, label=label))
    return flags


def _build_recap_quality_type(result: dict) -> RecapQualityResult:
    """Map a :func:`recaps.recap_quality.recap_quality_flags` dict onto the type.

    Defensive even though the producer already returns a well-formed dict: a
    non-dict / missing ``score`` falls back to a clean ``100``; only well-formed
    flag dicts (string ``code`` + ``label`` + ``severity``) are kept.
    """
    if not isinstance(result, dict):
        return RecapQualityResult(score=100, flags=[])

    try:
        score = int(result.get("score"))
    except (TypeError, ValueError):
        score = 100
    score = max(0, min(100, score))

    flags: list[RecapQualityFlag] = []
    for item in result.get("flags") or []:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        label = item.get("label")
        severity = item.get("severity")
        if not (isinstance(code, str) and code):
            continue
        if not (isinstance(label, str) and label):
            continue
        if severity not in ("high", "medium", "low"):
            severity = "low"
        flags.append(
            RecapQualityFlag(code=code, label=label, severity=severity)
        )

    return RecapQualityResult(score=score, flags=flags)


def _compose_ai_summary_prompt(data: report_service.CampaignReportData) -> str:
    """Render a compact, plain-text view of the report for the LLM.

    Keeps the prompt small — headline identity, the date range, the KPI
    block, the event count, and up to ``_AI_SUMMARY_MAX_QUOTES`` consumer
    quotes. The system prompt forbids inventing figures, so this is the
    only source of numbers the model gets.
    """
    k = data.kpis
    lines = [
        f"Brand: {data.brand_name or 'N/A'}",
        f"Campaign: {data.title or 'N/A'}",
        f"Date range: {data.date_range or 'N/A'}",
        f"Events: {k.events}",
        "",
        "KPIs:",
        f"- Consumers reached: {k.consumers_reached}",
        f"- Samples distributed: {k.samples_distributed}",
        f"- Products sold: {k.products_sold}",
        f"- Cans sold: {k.cans_sold}",
        f"- Packs sold: {k.packs_sold}",
        f"- Total engagements: {k.total_engagements}",
        f"- First-time consumers: {k.first_time_consumers}",
        f"- Brand-aware consumers: {k.brand_aware_consumers}",
        f"- Willing to purchase: {k.willing_to_purchase}",
    ]

    quotes = [q.text for q in data.highlights if q.text][:_AI_SUMMARY_MAX_QUOTES]
    if quotes:
        lines.append("")
        lines.append("Consumer quotes:")
        lines.extend(f'- "{text}"' for text in quotes)

    return "\n".join(lines)


def _to_graphql(data: report_service.CampaignReportData) -> CampaignReport:
    """Map the framework-free dataclass onto the Strawberry types."""
    return CampaignReport(
        request_id=strawberry.ID(str(data.request_id)),
        brand_name=data.brand_name,
        title=data.title,
        date_range=data.date_range,
        generated_at=data.generated_at,
        share_token=make_report_token(data.request_id),
        kpis=CampaignReportKpis(
            events=data.kpis.events,
            recaps=data.kpis.recaps,
            consumers_reached=data.kpis.consumers_reached,
            samples_distributed=data.kpis.samples_distributed,
            products_sold=data.kpis.products_sold,
            cans_sold=data.kpis.cans_sold,
            packs_sold=data.kpis.packs_sold,
            total_engagements=data.kpis.total_engagements,
            first_time_consumers=data.kpis.first_time_consumers,
            brand_aware_consumers=data.kpis.brand_aware_consumers,
            willing_to_purchase=data.kpis.willing_to_purchase,
        ),
        events=[
            CampaignReportEventRow(
                id=strawberry.ID(row.id),
                name=row.name,
                date=row.date,
                location_name=row.location_name,
                city=row.city,
                state=row.state,
                coordinates=row.coordinates,
                recap_count=row.recap_count,
            )
            for row in data.events
        ],
        photos=[
            CampaignReportPhoto(url=p.url, caption=p.caption)
            for p in data.photos
        ],
        ambassadors=[
            CampaignReportBa(
                name=ba.name,
                is_external=ba.is_external,
                event_count=ba.event_count,
            )
            for ba in data.ambassadors
        ],
        highlights=[
            CampaignReportQuote(text=q.text, source=q.source)
            for q in data.highlights
        ],
        rebates=(
            CampaignReportRebates(
                submitted=data.rebates.submitted,
                validated=data.rebates.validated,
                paid=data.rebates.paid,
                rebate_paid=data.rebates.rebate_paid,
                rebate_committed=data.rebates.rebate_committed,
                receipt_purchase_total=data.rebates.receipt_purchase_total,
                redemption_rate_pct=data.rebates.redemption_rate_pct,
            )
            if data.rebates is not None
            else None
        ),
    )


class _CampaignReportService(SparkGraphQLMixin):
    """Tenant-scoping shell. Same posture as receipts: clients pinned to
    their own tenant, admins pass through."""

    async def resolve_scope_tenant_id(self, info: strawberry.Info) -> int | None:
        """Return the tenant id to scope by, or None for an unrestricted
        admin (sees any tenant's request).

        Only Ignite staff are unrestricted. This used to pin a caller only
        when their role read as "client", so every other signed-in role (an
        ambassador, a pending or invited user, a role that did not load)
        fell through to "no restriction" and could read any brand's campaign
        report and its AI summary. The staff decision is the same DB-backed
        one the rest of the app uses.
        """
        user = await self.get_user(info)
        if await self.is_staff_caller(info):
            return None
        tenant = await self.get_user_tenant(info, user=user)
        return tenant.id

    async def is_staff_caller(self, info: strawberry.Info) -> bool:
        """True for Ignite staff, who may see every recap and ambassador
        names. Everyone else gets the client-safe view of the AI data:
        approved recaps only, no ambassador names."""
        from events.staffing_board import _accessible_tenants

        user = await self.get_user(info)
        is_admin, _allowed = await _accessible_tenants(user)
        return bool(is_admin)

    async def recaps_open_to_caller(
        self, info: strawberry.Info
    ) -> Callable[[bool], QuerySet] | None:
        """None for Ignite staff, who open every recap. For anyone else, a
        function of ``is_custom`` that returns the recaps they can open."""
        tenant_id = await self.resolve_scope_tenant_id(info)
        if tenant_id is None:
            return None
        user = await self.get_user(info)
        own_only = await self.is_ambassador_caller(info)
        return lambda is_custom: _recaps_open_to(
            user, tenant_id, is_custom=is_custom, own_only=own_only
        )

    async def is_ambassador_caller(self, info: strawberry.Info) -> bool:
        """True for an ambassador's login. Many are members of the brands they
        work for, but what is written for the brand is not theirs to read."""
        from tenants.models import Role

        user = await self.get_user(info)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=getattr(info.context, "request", None)
        )
        return role_slug == Role.AMBASSADOR_SLUG and not _is_admin_access(
            role_slug, is_staff, is_super, email
        )

    async def resolve_target_tenant_id(
        self, info: strawberry.Info, requested_tenant_id
    ) -> int | None:
        """Resolve the CONCRETE tenant id to aggregate over, or None.

        Unlike :meth:`resolve_scope_tenant_id` (single-record lookups,
        where None means "no restriction"), the tenant overview needs one
        explicit tenant to roll up. Scoping per the spec:

        * **Client role** — always pinned to their OWN tenant; the
          ``requested_tenant_id`` argument is ignored/overridden so a
          client can never aggregate another brand's data.
        * **Admins** (spark-admin / staff / superuser /
          ``@igniteproductions.co``) — may target ANY tenant via
          ``requested_tenant_id``.

        Returns None when the caller is an admin who passed no usable
        tenant id (the resolver turns that into a degradation reason),
        rather than raising.
        """
        user = await self.get_user(info)
        request = getattr(getattr(info, "context", None), "request", None)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )

        if not _is_admin_access(role_slug, is_staff, is_super, email):
            # Non-admins (clients) only ever read a tenant they are an
            # active member of. A client on several brands (FAMUS Energy +
            # FAMUS Social) gets the brand they asked for when they belong
            # to it; before, the "own tenant" lookup could not choose
            # between two memberships and every KPI query failed with
            # "not a member of this tenant".
            requested = None
            if requested_tenant_id is not None and str(requested_tenant_id).strip():
                try:
                    requested = resolve_id_to_int(str(requested_tenant_id).strip())
                except Exception:
                    requested = None
            if requested is not None:
                try:
                    tenant = await self.get_tenant(user, tenant_id=requested)
                    return tenant.id
                except Exception:
                    logger.debug(
                        "Requested tenant %s unavailable for user=%s; falling back to default tenant",
                        requested,
                        getattr(user, "id", None),
                        exc_info=True,
                    )
            tenant = await self.get_user_tenant(info, user=user)
            return tenant.id

        # Admin: honor the requested tenant id (global id or int).
        if requested_tenant_id is None:
            return None
        raw = str(requested_tenant_id).strip()
        if not raw:
            return None
        try:
            return resolve_id_to_int(raw)
        except Exception:
            return None


@strawberry.type
class SkuTotal:
    """One SKU's total within a :class:`SkuBreakdown` — see that type's
    ``mode`` for whether ``total`` is a real unit count or a session count.
    """

    product: str
    total: int


@strawberry.type
class SkuBreakdown:
    """Per-SKU sample totals for one tenant/window (see
    :func:`recaps.field_sampling_report.sku_breakdown`).

    ``mode`` tells you what ``items[].total`` actually counts:

    * ``"quantity"`` — real summed unit counts (the tenant's template logs
      per-SKU quantities).
    * ``"sessions"`` — a FALLBACK: how many distinct recap sessions
      selected that SKU via a "which products were sampled" choice field
      — NOT a unit count. Shown differently in the UI so it's never
      mistaken for real volume.
    * ``"none"`` — neither mechanism has any data in the window.
    """

    mode: str
    items: list[SkuTotal]


@strawberry.type
class SamplesPerHour:
    """Total samples ÷ total labor hours for one tenant/window (see
    :func:`recaps.field_sampling_report.samples_per_hour`). ``estimated``
    is True when any contributing shift had no real clock-in/out pair and
    fell back to its scheduled duration (mirrors ``events.pnl``'s
    per-event flag).
    """

    samples: int
    hours: float
    per_hour: float | None
    estimated: bool
    # What ``samples`` counted: "units" (the sum of the SKU rows below it),
    # "samples_given" / "consumers" (free-text recap counts, when the window
    # has no per-SKU quantities) or "none".
    basis: str = "none"


@strawberry.type
class LocationVisit:
    """One stop actually run in-window, within
    :class:`FieldSamplingReport.locations_hit`.
    """

    market: str | None
    corridor: str | None
    date: str | None
    address: str | None


@strawberry.type
class UpcomingShift:
    """One scheduled-but-not-yet-run shift, within :class:`UpcomingShifts`."""

    market: str | None
    corridor: str | None
    name: str | None
    start_time: str | None
    address: str | None


@strawberry.type
class UpcomingShifts:
    """The tenant's next 7 days of scheduled shifts (see
    :func:`recaps.field_sampling_report.upcoming_shifts`). ``total`` is the
    real count; ``items`` may be a capped prefix of it.
    """

    total: int
    items: list[UpcomingShift]


@strawberry.type
class FieldCallout:
    """One free-text BA note/feedback snippet, within
    :class:`FieldSamplingReport.callouts` — the deterministic, no-AI
    "things to note" feed (see
    :func:`recaps.field_sampling_report.field_callouts`).
    """

    market: str | None
    corridor: str | None
    date: str | None
    text: str


@strawberry.type
class FieldSamplingReport:
    """Consolidated Field Sampling Report for one tenant/window — samples
    per hour, YTD + selected-window SKU breakdowns, locations hit, the
    next 7 days' upcoming shifts, and the deterministic call-outs feed.
    See :func:`recaps.field_sampling_report.build_field_sampling_report`.

    Built for programs like Feel Free's Guerrilla Field Sampling, which
    run across metro markets with no structured city field to group by —
    same "metro" derivation as :class:`TenantMetroBreakdown`.
    """

    samples_per_hour: SamplesPerHour
    ytd_sku_breakdown: SkuBreakdown
    week_sku_breakdown: SkuBreakdown
    locations_hit: list[LocationVisit]
    upcoming: UpcomingShifts
    callouts: list[FieldCallout]


def _empty_field_sampling_report() -> FieldSamplingReport:
    """The degrade-to shape for a missing/out-of-scope tenant, an
    unparseable date, or any aggregation error — never a GraphQL error.
    """
    return FieldSamplingReport(
        samples_per_hour=SamplesPerHour(
            samples=0, hours=0.0, per_hour=None, estimated=False
        ),
        ytd_sku_breakdown=SkuBreakdown(mode="none", items=[]),
        week_sku_breakdown=SkuBreakdown(mode="none", items=[]),
        locations_hit=[],
        upcoming=UpcomingShifts(total=0, items=[]),
        callouts=[],
    )


def _build_field_sampling_report_type(
    tenant_id: int,
    start: datetime,
    end: datetime,
    event_type_id: int | None = None,
    market: str | None = None,
    *,
    approved_only: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> FieldSamplingReport:
    """Map :func:`recaps.field_sampling_report.build_field_sampling_report`'s
    dict shape to GraphQL rows.
    """
    _ns, _nc, _nd, scope_kw = _normalize_scope_filters(states, chains, distributor_ids)
    if approved_only:
        scope_kw["approved_only"] = True
    data = _call_with_supported_kwargs(
        build_field_sampling_report,
        tenant_id,
        start,
        end,
        event_type_id,
        market,
        **scope_kw,
    )
    return FieldSamplingReport(
        samples_per_hour=SamplesPerHour(**data["samples_per_hour"]),
        ytd_sku_breakdown=SkuBreakdown(
            mode=data["ytd_sku_breakdown"]["mode"],
            items=[SkuTotal(**i) for i in data["ytd_sku_breakdown"]["items"]],
        ),
        week_sku_breakdown=SkuBreakdown(
            mode=data["week_sku_breakdown"]["mode"],
            items=[SkuTotal(**i) for i in data["week_sku_breakdown"]["items"]],
        ),
        locations_hit=[LocationVisit(**loc) for loc in data["locations_hit"]],
        upcoming=UpcomingShifts(
            total=data["upcoming"]["total"],
            items=[UpcomingShift(**item) for item in data["upcoming"]["items"]],
        ),
        callouts=[FieldCallout(**c) for c in data["callouts"]],
    )


def _request_open_to_caller(info: strawberry.Info, request_obj) -> bool:
    """False for a distributor login asking about another distributor's request."""
    distributor_ids = _caller_distributor_ids(info, request_obj.tenant_id)
    return not distributor_ids or request_obj.distributor_id in distributor_ids


@strawberry.type
class CampaignReportQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def campaign_report(
        self,
        info: strawberry.Info,
        request_id: strawberry.ID,
    ) -> CampaignReport | None:
        """Aggregate campaign report for one Request.

        Tenant-scoped: client-role users only see their own tenant's
        requests; admins see any. Returns ``null`` when the request
        doesn't exist or is out of scope.
        """
        identifier = str(request_id).strip()
        if not identifier:
            return None

        service = _CampaignReportService()
        scope_tenant_id = await service.resolve_scope_tenant_id(info)
        generated_at = timezone.now().isoformat()

        def _build():
            request_obj = report_service.get_report_request(
                identifier, tenant_id=scope_tenant_id
            )
            if request_obj is None or not _request_open_to_caller(info, request_obj):
                return None
            # A brand user's report counts approved, unarchived recaps only
            # (the same bar as its share link and PDF). scope_tenant_id is
            # None only for Ignite staff, who still see every recap.
            return report_service.build_campaign_report(
                request_obj,
                generated_at=generated_at,
                approved_only=scope_tenant_id is not None,
            )

        data = await run_offthread(_build)
        if data is None:
            return None
        return _to_graphql(data)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def campaign_report_ai_summary(
        self,
        info: strawberry.Info,
        request_id: strawberry.ID,
    ) -> CampaignReportAiSummary:
        """On-demand AI executive summary for one Request's campaign report.

        Tenant-scoped exactly like :meth:`campaign_report` (uuid or pk,
        clients pinned to their own tenant, admins pass through). Builds
        the aggregate report, composes a prompt, and calls OpenAI.

        Never raises: an out-of-scope/missing request, an unconfigured
        ``OPENAI_API_KEY``, or any upstream failure all resolve to
        ``ok=false`` + ``summary=""`` + a human-readable ``reason``.
        """
        identifier = str(request_id).strip()
        if not identifier:
            return CampaignReportAiSummary(
                ok=False, summary="", reason="A request id is required."
            )

        service = _CampaignReportService()
        scope_tenant_id = await service.resolve_scope_tenant_id(info)
        generated_at = timezone.now().isoformat()

        def _build():
            request_obj = report_service.get_report_request(
                identifier, tenant_id=scope_tenant_id
            )
            if request_obj is None or not _request_open_to_caller(info, request_obj):
                return None
            # A brand user's AI text is written from approved recaps only.
            # scope_tenant_id is None only for Ignite staff.
            return report_service.build_campaign_report(
                request_obj,
                generated_at=generated_at,
                approved_only=scope_tenant_id is not None,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "campaign_report_ai_summary load failed request_id=%s", identifier
            )
            return CampaignReportAiSummary(
                ok=False,
                summary="",
                reason="Could not load the campaign report.",
            )

        if data is None:
            return CampaignReportAiSummary(
                ok=False,
                summary="",
                reason="Report not found or not accessible.",
            )

        user_prompt = _compose_ai_summary_prompt(data)
        try:
            summary = await sync_to_async(generate_summary, thread_sensitive=False)(
                _AI_SUMMARY_SYSTEM_PROMPT,
                user_prompt,
                reasoning=True,
                prompt_cache_key=f"spark:camp_rep:r{identifier}",
            )
        except AiUnavailable as exc:
            return CampaignReportAiSummary(ok=False, summary="", reason=str(exc))
        except Exception:
            # Belt-and-suspenders: generate_summary already funnels every
            # failure through AiUnavailable, but never let an unexpected
            # error escape the resolver.
            logger.exception(
                "campaign_report_ai_summary generate failed request_id=%s", identifier
            )
            return CampaignReportAiSummary(
                ok=False,
                summary="",
                reason="The AI summary could not be generated.",
            )

        return CampaignReportAiSummary(ok=True, summary=summary, reason=None)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def campaign_report_ai_answer(
        self,
        info: strawberry.Info,
        request_id: strawberry.ID,
        question: str,
    ) -> CampaignReportAiAnswer:
        """On-demand freeform Q&A over one Request's campaign report.

        Tenant-scoped exactly like :meth:`campaign_report_ai_summary` (uuid
        or pk, clients pinned to their own tenant, admins pass through).
        Builds the aggregate report, appends the caller's ``question`` to
        the same compact report prompt, and calls OpenAI.

        Never raises: an empty question, an out-of-scope/missing request,
        an unconfigured ``OPENAI_API_KEY``, or any upstream failure all
        resolve to ``ok=false`` + ``answer=""`` + a human-readable
        ``reason``.
        """
        identifier = str(request_id).strip()
        if not identifier:
            return CampaignReportAiAnswer(
                ok=False, answer="", reason="A request id is required."
            )

        question = (question or "").strip()
        if not question:
            return CampaignReportAiAnswer(
                ok=False, answer="", reason="A question is required."
            )
        question = question[:_AI_ANSWER_MAX_QUESTION_CHARS]

        service = _CampaignReportService()
        scope_tenant_id = await service.resolve_scope_tenant_id(info)
        generated_at = timezone.now().isoformat()

        def _build():
            request_obj = report_service.get_report_request(
                identifier, tenant_id=scope_tenant_id
            )
            if request_obj is None or not _request_open_to_caller(info, request_obj):
                return None
            # A brand user's AI text is written from approved recaps only.
            # scope_tenant_id is None only for Ignite staff.
            return report_service.build_campaign_report(
                request_obj,
                generated_at=generated_at,
                approved_only=scope_tenant_id is not None,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "campaign_report_ai_answer load failed request_id=%s", identifier
            )
            return CampaignReportAiAnswer(
                ok=False,
                answer="",
                reason="Could not load the campaign report.",
            )

        if data is None:
            return CampaignReportAiAnswer(
                ok=False,
                answer="",
                reason="Report not found or not accessible.",
            )

        user_prompt = _compose_ai_summary_prompt(data) + "\n\nQuestion: " + question
        try:
            answer, chart = await sync_to_async(
                generate_structured_answer, thread_sensitive=False
            )(
                _AI_ANSWER_SYSTEM_PROMPT,
                user_prompt,
                max_tokens=8000,
                reasoning=True,
                prompt_cache_key=f"spark:camp_rep:r{identifier}",
            )
        except AiUnavailable as exc:
            return CampaignReportAiAnswer(ok=False, answer="", reason=str(exc))
        except Exception:
            # Belt-and-suspenders: generate_structured_answer already funnels
            # every failure through AiUnavailable (or its text fallback), but
            # never let an unexpected error escape the resolver.
            logger.exception(
                "campaign_report_ai_answer generate failed request_id=%s", identifier
            )
            return CampaignReportAiAnswer(
                ok=False,
                answer="",
                reason="The answer could not be generated.",
            )

        # A missing/garbled chart just yields chart=None — the text answer is
        # always returned (see _build_ai_chart).
        return CampaignReportAiAnswer(
            ok=True, answer=answer, reason=None, chart=_build_ai_chart(chart)
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_ai_answer(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        question: str,
        recap_id: strawberry.ID | None = None,
        event_id: strawberry.ID | None = None,
    ) -> TenantAiAnswer:
        """On-demand Q&A. Optional ``recap_id`` / ``event_id`` narrow the data.

        With neither id, this is the tenant-wide overview. With ``recap_id``,
        the model sees only that recap (a passed ``event_id`` is ignored).
        With only ``event_id``, it sees that event and the recaps filed on
        it. The model call still happens only when this resolver runs — the
        client fires it on submit, never on mount.

        Tenant scoping matches the unscoped call: clients are pinned to
        their own tenant; admins may target any tenant. A recap or event
        outside that tenant is not found.
        """
        question = (question or "").strip()
        if not question:
            return TenantAiAnswer(
                ok=False, answer="", reason="A question is required."
            )
        question = question[:_AI_ANSWER_MAX_QUESTION_CHARS]

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return TenantAiAnswer(
                ok=False,
                answer="",
                reason="A valid tenant id is required.",
            )

        recap_token = str(recap_id).strip() if recap_id else ""
        event_token = str(event_id).strip() if event_id else ""

        # Anyone who is not Ignite staff gets the client-safe data: approved
        # recaps only, nothing under a deleted request, no ambassador names.
        client_safe = not await service.is_staff_caller(info)

        def _build():
            distributor_ids = _caller_distributor_ids(info, target_tenant_id)
            if recap_token:
                block = build_recap_scope(
                    target_tenant_id,
                    recap_token,
                    client_safe=client_safe,
                    distributor_ids=distributor_ids,
                )
                if block is None:
                    return "missing-recap", None, []
                meta = _resolve_recap_source_meta(
                    target_tenant_id, recap_token, client_safe=client_safe
                )
                sources = _build_tenant_ai_sources(
                    "recap",
                    block,
                    recap_token,
                    event_token,
                    client_safe=client_safe,
                    **meta,
                )
                return "recap", block, sources
            if event_token:
                block = build_event_scope(
                    target_tenant_id,
                    event_token,
                    client_safe=client_safe,
                    distributor_ids=distributor_ids,
                )
                if block is None:
                    return "missing-event", None, []
                meta = _resolve_event_source_meta(
                    target_tenant_id, event_token, client_safe=client_safe
                )
                sources = _build_tenant_ai_sources(
                    "event",
                    block,
                    recap_token,
                    event_token,
                    client_safe=client_safe,
                    **meta,
                )
                return "event", block, sources
            overview = build_tenant_overview(
                target_tenant_id,
                client_safe=client_safe,
                distributor_ids=distributor_ids,
            )
            sources = _build_tenant_ai_sources(
                "tenant",
                overview,
                recap_token,
                event_token,
                client_safe=client_safe,
            )
            return "tenant", overview, sources

        try:
            kind, payload, sources = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_ai_answer load failed tenant=%s", target_tenant_id
            )
            return TenantAiAnswer(
                ok=False,
                answer="",
                reason="Tenant not found or not accessible.",
            )

        if kind == "missing-recap":
            return TenantAiAnswer(
                ok=False, answer="", reason="Recap not found or not accessible."
            )
        if kind == "missing-event":
            return TenantAiAnswer(
                ok=False, answer="", reason="Event not found or not accessible."
            )
        if kind == "recap" and payload is not None and not payload.has_filed_data:
            return TenantAiAnswer(
                ok=False,
                answer="",
                reason="This recap has no filed data to answer from.",
            )
        if kind == "event" and payload is not None and not payload.has_filed_data:
            return TenantAiAnswer(
                ok=False,
                answer="",
                reason="This event has no filed data to answer from.",
            )

        scope_kind: Literal["tenant", "recap", "event"]
        if kind == "tenant":
            scope_kind = "tenant"
            overview = payload
        elif kind == "recap":
            scope_kind = "recap"
            overview = payload.text
        elif kind == "event":
            scope_kind = "event"
            overview = payload.text
        else:
            return TenantAiAnswer(
                ok=False,
                answer="",
                reason="Tenant not found or not accessible.",
            )

        system = _answer_system_prompt(scope_kind)
        user_prompt = overview + "\n\nQuestion: " + question
        try:
            answer, chart = await sync_to_async(
                generate_structured_answer, thread_sensitive=False
            )(
                system,
                user_prompt,
                max_tokens=8000,
                reasoning=True,
                prompt_cache_key=f"spark:ans:{scope_kind}:t{target_tenant_id}",
            )
        except AiUnavailable as exc:
            return TenantAiAnswer(ok=False, answer="", reason=str(exc))
        except Exception:
            logger.exception(
                "tenant_ai_answer generate failed tenant=%s", target_tenant_id
            )
            return TenantAiAnswer(
                ok=False,
                answer="",
                reason="The answer could not be generated.",
            )

        return TenantAiAnswer(
            ok=True,
            answer=answer,
            reason=None,
            chart=_build_ai_chart(chart),
            sources=sources,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_program_ai_brief(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ReportAiBrief:
        """Grounded executive brief for a brand's reporting window (cached)."""
        from events.distributor_scope import user_distributor_ids
        from recaps.ai_report_briefs import generate_program_executive_brief

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return ReportAiBrief(
                ok=False,
                headline="",
                summary="",
                bullets=[],
                reason="A valid tenant id is required.",
            )

        def _parse_iso(raw: str | None) -> date | None:
            text = (raw or "").strip()
            if not text:
                return None
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None

        s_date = _parse_iso(start_date)
        e_date = _parse_iso(end_date)
        user = info.context.request.user

        def _build() -> ReportAiBrief:
            dids = user_distributor_ids(user, target_tenant_id)
            data = generate_program_executive_brief(
                target_tenant_id,
                s_date,
                e_date,
                states=states,
                chains=chains,
                distributor_ids=dids,
            )
            return ReportAiBrief(
                ok=bool(data.get("ok")),
                headline=str(data.get("headline") or ""),
                summary=str(data.get("summary") or ""),
                bullets=[str(b) for b in (data.get("bullets") or [])],
                generated_at=data.get("generated_at"),
                reason=data.get("reason"),
            )

        try:
            return await run_offthread(_build)
        except Exception:  # noqa: BLE001
            logger.exception(
                "tenant_program_ai_brief failed tenant=%s", target_tenant_id
            )
            return ReportAiBrief(
                ok=False,
                headline="",
                summary="",
                bullets=[],
                reason="The executive readout could not be generated.",
            )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def retailer_pitch_ai_note(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        retailer_banner: str | None = None,
        market: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        deck_type: str = "qbr",
    ) -> ReportAiBrief:
        """Grounded buyer-ready QBR or Post-Wave Follow-Up executive note (cached)."""
        from events.distributor_scope import user_distributor_ids
        from recaps.ai_report_briefs import generate_retailer_pitch_note

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return ReportAiBrief(
                ok=False,
                headline="",
                summary="",
                bullets=[],
                reason="A valid tenant id is required.",
            )

        def _parse_iso(raw: str | None) -> date | None:
            text = (raw or "").strip()
            if not text:
                return None
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None

        s_date = _parse_iso(start_date)
        e_date = _parse_iso(end_date)
        user = info.context.request.user
        is_staff = await service.is_admin_request(info)

        def _build() -> ReportAiBrief:
            dids = user_distributor_ids(user, target_tenant_id)
            data = generate_retailer_pitch_note(
                target_tenant_id,
                retailer_banner=retailer_banner,
                market=market,
                start_date=s_date,
                end_date=e_date,
                deck_type=deck_type,
                distributor_ids=dids,
                every_recap=is_staff,
            )
            return ReportAiBrief(
                ok=bool(data.get("ok")),
                headline=str(data.get("headline") or ""),
                summary=str(data.get("summary") or ""),
                bullets=[str(b) for b in (data.get("bullets") or [])],
                generated_at=data.get("generated_at"),
                reason=data.get("reason"),
            )

        try:
            return await run_offthread(_build)
        except Exception:  # noqa: BLE001
            logger.exception(
                "retailer_pitch_ai_note failed tenant=%s", target_tenant_id
            )
            return ReportAiBrief(
                ok=False,
                headline="",
                summary="",
                bullets=[],
                reason="The retailer pitch note could not be generated.",
            )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_kpi_explanation(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        metric: str,
        year: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantKpiExplanation | None:
        """Why one ``tenantKpis`` tile shows its number. Lazy: the dashboard
        asks only when a tile is opened.

        Same tenant scoping as ``tenantKpis``. ``metric`` is the snake_case
        tile key (``products_sold``, ``consumers_reached``, …). The dates
        (inclusive, instead of ``year``), states and chains are the tile's own.
        Null for an unknown metric, an out-of-scope tenant, a distributor
        login, or any error.
        """
        from recaps import kpi_explain
        from recaps.metric_mapping_schema import _is_staff

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None or metric not in kpi_explain.METRICS:
            return None
        can_fix = await _is_staff(info)

        tenant_pk = target_tenant_id

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=tenant_pk).exists():
                return None
            # For whole-brand logins only.
            if _caller_distributor_ids(info, tenant_pk, is_admin=can_fix):
                return None
            _s, _c, _d, filters = _normalize_scope_filters(states, chains, None)
            return kpi_explain.explain_tenant_kpi(
                tenant_pk,
                metric,
                year,
                start=_iso_date(start_date),
                end=_iso_date(end_date),
                filters=filters,
                include_pending=can_fix,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.warning(
                "tenant_kpi_explanation failed tenant=%s metric=%s",
                target_tenant_id,
                metric,
                exc_info=True,
            )
            return None
        return _explanation_type(data, can_fix) if data else None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_kpi_status(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
    ) -> TenantKpiStatus:
        """Untracked metrics and recaps waiting for approval, per tile.
        ``wouldAdd`` is for Ignite staff and null for everyone else.

        Fetched separately from ``tenantKpis`` so it never slows the tiles.
        Same tenant scoping; never raises (an empty status on any error, and
        for a distributor login).
        """
        from recaps import kpi_explain
        from recaps.metric_mapping_schema import _is_staff

        empty = TenantKpiStatus(untracked_metrics=[], pending=[])
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty
        staff = await _is_staff(info)

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            if _caller_distributor_ids(info, target_tenant_id):
                return None
            return kpi_explain.tenant_kpi_status(
                target_tenant_id, year, include_pending=staff
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.warning(
                "tenant_kpi_status failed tenant=%s", target_tenant_id, exc_info=True
            )
            return empty
        if not data:
            return empty
        return TenantKpiStatus(
            untracked_metrics=list(data["untracked"]),
            pending=[
                TenantKpiPending(
                    metric=p["metric"], recaps=int(p["recaps"]), would_add=p["would_add"]
                )
                for p in data["pending"]
            ],
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_kpis(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantKpis:
        """Structured per-tenant KPI roll-up for dashboard / pop-up charts."""
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return _zeroed_tenant_kpis()

        def _build():
            # Guard the tenant's existence the same way build_tenant_overview
            # does (Tenant.objects.get), so an admin passing an unknown id
            # degrades to zeros instead of returning counts over no rows.
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            scope_kw: dict = {}
            if states:
                scope_kw["states"] = states
            if chains:
                scope_kw["chains"] = chains
            if dids:
                scope_kw["distributor_ids"] = dids
            return _build_tenant_kpis(target_tenant_id, year, **scope_kw)

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_kpis failed tenant=%s year=%s", target_tenant_id, year
            )
            return _zeroed_tenant_kpis()

        if data is None:
            return _zeroed_tenant_kpis()
        return data

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_activation_breakdown(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> TenantActivationBreakdown:
        """Server-side activation-type counts for Insights.

        Replaces the previous client rollup of the first 2000 Requests +
        regex-on-type-name. Aggregates every non-deleted Request for the
        tenant whose status looks confirmed/completed, grouped by
        RequestType, then folded into Retail / On-premise / Events / Other.

        ``start_date`` / ``end_date`` are optional ISO dates (YYYY-MM-DD)
        applied inclusively on ``Request.date``. Omit either side for an
        open bound (all-time when both omitted).

        Tenant scoping matches :meth:`tenant_kpis`. Never raises — missing
        / out-of-scope tenants resolve to a zeroed breakdown.
        """
        empty = _empty_activation_breakdown(start_date, end_date)
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        start_d: date | None = None
        end_d: date | None = None
        try:
            if start_date:
                start_d = datetime.fromisoformat(start_date).date()
            if end_date:
                end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return empty

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            return _build_activation_breakdown(
                target_tenant_id,
                start_d,
                end_d,
                _caller_distributor_ids(info, target_tenant_id),
            )

        try:
            data = await _run_report_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_activation_breakdown failed tenant=%s", target_tenant_id
            )
            return empty

        return data if data is not None else empty


    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_program_health(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> TenantProgramHealth:
        """Scheduled → filed → approved funnel for Insights program-health.

        Counts confirmed/completed Requests in the inclusive ``start_date`` /
        ``end_date`` window. ``filed`` uses the shared filed-content definition
        (empty clock-out shells do not count). ``missing`` = scheduled − filed
        for the /recaps/missing drill.

        Tenant scoping matches :meth:`tenant_kpis`. Never raises — missing /
        out-of-scope tenants resolve to zeros.
        """
        empty = _empty_program_health(start_date, end_date)
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        start_d: date | None = None
        end_d: date | None = None
        try:
            if start_date:
                start_d = datetime.fromisoformat(start_date).date()
            if end_date:
                end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return empty

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            return _build_program_health(
                target_tenant_id,
                start_d,
                end_d,
                _caller_distributor_ids(info, target_tenant_id),
            )

        try:
            data = await _run_report_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_program_health failed tenant=%s", target_tenant_id
            )
            return empty

        return data if data is not None else empty

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_conversion_kpis(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
        states: list[str] | None = None,
        chains: list[str] | None = None,
        channel: str | None = None,
    ) -> TenantConversionKpis:
        """Retail + On-Premise conversion (sold ÷ engagements) for a date window.

        Returns the window and the one before it. Tenant scoping matches
        :meth:`tenant_kpis`. Never raises — degrades to zeros.
        """
        empty = _empty_conversion_kpis(start_date, end_date)
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        try:
            start_d = datetime.fromisoformat(start_date).date()
            end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return empty

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            dist_kw = {"distributor_ids": dids} if dids else {}
            ch_kw = {"channel": channel} if channel else {}
            return _build_conversion_kpis(
                target_tenant_id,
                start_d,
                end_d,
                states=states,
                chains=chains,
                **dist_kw,
                **ch_kw,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_conversion_kpis failed tenant=%s", target_tenant_id
            )
            return empty

        return data if data is not None else empty

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_sku_pulse(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantSkuPulse:
        """Top catalog SKUs by samples handed out for Insights Program pulse.

        Approved recaps only; structured sample quantities only. Tenant
        scoping matches :meth:`tenant_kpis`. Never raises — degrades to
        ``mode=\"none\"``.
        """
        empty = _empty_sku_pulse(start_date, end_date)
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        try:
            start_d = datetime.fromisoformat(start_date).date()
            end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return empty

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            dist_kw = {"distributor_ids": dids} if dids else {}
            return _build_sku_pulse(
                target_tenant_id,
                start_d,
                end_d,
                states=states,
                chains=chains,
                **dist_kw,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception("tenant_sku_pulse failed tenant=%s", target_tenant_id)
            return empty

        return data if data is not None else empty

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_field_cadence(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantFieldCadence:
        """Scheduled next 7 days vs approved recaps last 7 days.

        Tenant scoping matches :meth:`tenant_kpis`. Never raises.
        """
        empty = _empty_field_cadence()
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            return _build_field_cadence(
                target_tenant_id,
                states=states,
                chains=chains,
                distributor_ids=dids,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_field_cadence failed tenant=%s", target_tenant_id
            )
            return empty

        return data if data is not None else empty

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client_today_completion(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        lookback_days: int | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ClientTodayCompletion:
        """Client Today recap-completion scalars (``scheduled`` / ``filed``)."""
        days = (
            CLIENT_TODAY_COMPLETION_LOOKBACK_DAYS
            if lookback_days is None
            else max(0, int(lookback_days))
        )
        end = timezone.localdate()
        start = end - timedelta(days=days)
        empty = _empty_client_today_completion(start, end, days)

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            return _build_client_today_completion(
                target_tenant_id,
                lookback_days=days,
                states=states,
                chains=chains,
                distributor_ids=dids,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "client_today_completion failed tenant=%s", target_tenant_id
            )
            return empty

        return data if data is not None else empty

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_kpi_comparison(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        period: str = "month",
        states: list[str] | None = None,
        chains: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> TenantKpiComparison | None:
        """"This period vs last" KPI deltas for one tenant — both periods.
        ``start_date`` / ``end_date`` (both, inclusive) replace ``period``."""
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            return _build_tenant_kpi_comparison(
                target_tenant_id,
                period,
                start=start_d,
                end=end_d,
                states=states,
                chains=chains,
                distributor_ids=dids,
            )

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_kpi_comparison failed tenant=%s period=%s",
                target_tenant_id,
                period,
            )
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_market_performance(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> list[MarketPerformance]:
        """Per-US-state KPI roll-up for the geographic performance heatmap.

        Returns one :class:`MarketPerformance` per state the tenant has
        activity in (rows whose event has no US state are omitted), so the
        frontend can color a map. The counts and four summable KPIs come from
        the same :func:`recaps.tenant_overview` aggregation the
        :meth:`tenant_kpis` roll-up uses, grouped by the event's state.

        The optional ``year`` scopes every figure to one calendar year,
        identical to :meth:`tenant_kpis`:

        * **Omitted / null** — ALL-TIME across the tenant's whole history.
        * **A year ``Y``** — only recaps/events whose ``created_at`` falls in
          calendar year ``Y``.

        Tenant scoping is identical to :meth:`tenant_kpis`
        (:meth:`_CampaignReportService.resolve_target_tenant_id`):
        client-role users may ONLY read their own tenant — the ``tenant_id``
        argument is overridden to their own; admins (spark-admin / staff /
        superuser / ``@igniteproductions.co``) may target any tenant.

        Never raises: a missing or out-of-scope tenant, or any aggregation
        error, resolves to an empty list rather than a GraphQL error.
        """
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return []

        start_d: date | None = None
        end_d: date | None = None
        try:
            if start_date:
                start_d = datetime.fromisoformat(start_date).date()
            if end_date:
                end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return []

        def _build():
            # Guard the tenant's existence the same way tenant_kpis does, so
            # an admin passing an unknown id degrades to an empty list instead
            # of aggregating over no tenant.
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            dist_kw = {"distributor_ids": dids} if dids else {}
            return _build_market_performance(
                target_tenant_id,
                year,
                start=start_d,
                end=end_d,
                states=states,
                chains=chains,
                **dist_kw,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_market_performance failed tenant=%s", target_tenant_id
            )
            return []

        if data is None:
            return []
        return data

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_metro_breakdown(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
        event_type_id: strawberry.ID | None = None,
    ) -> TenantMetroBreakdown:
        """Week-by-metro-market KPI breakdown for tenants whose events are
        named "<Market> — <Corridor> · <date>" (see
        :func:`recaps.tenant_overview.tenant_metro_breakdown`) — built for
        Feel Free's Guerrilla Field Sampling program, which runs identical
        weekly shifts across several metro markets with no structured
        city/market field to group by.

        ``start_date`` / ``end_date`` are ISO date strings (YYYY-MM-DD);
        the window is INCLUSIVE of both days. ``event_type_id`` optionally
        restricts to one EventType (e.g. Feel Free's "Field Sampling").

        Tenant scoping is identical to :meth:`tenant_kpis`
        (:meth:`_CampaignReportService.resolve_target_tenant_id`).

        Never raises: a missing/out-of-scope tenant, an unparseable date,
        or any aggregation error resolves to an EMPTY breakdown (``metros:
        []``) rather than a GraphQL error — the frontend hides the section
        on an empty ``metros`` list either way.
        """
        empty = TenantMetroBreakdown(metros=[], weeks=[])
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return empty

        try:
            start_d = datetime.fromisoformat(start_date).date()
            end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return empty

        et_id: int | None = None
        if event_type_id is not None:
            raw = str(event_type_id).strip()
            if raw:
                try:
                    et_id = resolve_id_to_int(raw)
                except Exception:
                    et_id = None

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            # Half-open [start, end) window with end_date INCLUSIVE — mirrors
            # tenant_overview._year_bounds' half-open convention, anchored on
            # timezone.now() so both bounds carry the active tzinfo.
            anchor = timezone.now().replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            start_dt = anchor.replace(
                year=start_d.year, month=start_d.month, day=start_d.day
            )
            end_dt = anchor.replace(
                year=end_d.year, month=end_d.month, day=end_d.day
            ) + timedelta(days=1)
            return _build_metro_breakdown(
                target_tenant_id,
                start_dt,
                end_dt,
                et_id,
                _caller_distributor_ids(info, target_tenant_id),
            )

        try:
            data = await _run_report_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_metro_breakdown failed tenant=%s", target_tenant_id
            )
            return empty

        return data if data is not None else empty

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_field_sampling_report(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
        event_type_id: strawberry.ID | None = None,
        market: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> FieldSamplingReport:
        """Consolidated Field Sampling Report: samples/hour, YTD +
        selected-window SKU breakdowns, locations hit, next-7-days
        upcoming shifts, and the deterministic call-outs feed."""
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None or await service.is_ambassador_caller(info):
            return _empty_field_sampling_report()
        is_staff = await service.is_staff_caller(info)

        try:
            start_d = datetime.fromisoformat(start_date).date()
            end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return _empty_field_sampling_report()

        et_id: int | None = None
        if event_type_id is not None:
            raw = str(event_type_id).strip()
            if raw:
                try:
                    et_id = resolve_id_to_int(raw)
                except Exception:
                    et_id = None

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            anchor = timezone.now().replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            start_dt = anchor.replace(
                year=start_d.year, month=start_d.month, day=start_d.day
            )
            end_dt = anchor.replace(
                year=end_d.year, month=end_d.month, day=end_d.day
            ) + timedelta(days=1)
            dids = _caller_distributor_ids(info, target_tenant_id, is_admin=is_staff)
            return _build_field_sampling_report_type(
                target_tenant_id,
                start_dt,
                end_dt,
                et_id,
                market,
                approved_only=not is_staff,
                states=states,
                chains=chains,
                distributor_ids=dids,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_field_sampling_report failed tenant=%s", target_tenant_id
            )
            return _empty_field_sampling_report()

        return data if data is not None else _empty_field_sampling_report()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_ba_leaderboard(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> list[BaLeaderboardEntry]:
        """Per-BA performance leaderboard for ONE tenant."""
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return []
        is_staff = await service.is_staff_caller(info)

        start_d: date | None = None
        end_d: date | None = None
        try:
            if start_date:
                start_d = datetime.fromisoformat(start_date).date()
            if end_date:
                end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return []

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id, is_admin=is_staff)
            return _build_ba_leaderboard(
                target_tenant_id,
                year,
                start=start_d,
                end=end_d,
                states=states,
                chains=chains,
                distributor_ids=dids,
                approved_only=not is_staff,
                mask_email=not is_staff,
            )

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_ba_leaderboard failed tenant=%s", target_tenant_id
            )
            return []

        if data is None:
            return []
        return data

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_goals(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantGoals:
        """Pace-to-target and annual forecasting for one client's headline KPIs."""
        resolved_year = year if year is not None else timezone.now().year

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return TenantGoals(year=resolved_year, items=[])

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            scope_kw: dict = {}
            if states:
                scope_kw["states"] = states
            if chains:
                scope_kw["chains"] = chains
            if dids:
                scope_kw["distributor_ids"] = dids
            return _build_tenant_goals(target_tenant_id, resolved_year, **scope_kw)

        try:
            data = await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_goals failed tenant=%s year=%s",
                target_tenant_id,
                resolved_year,
            )
            return TenantGoals(year=resolved_year, items=[])

        if data is None:
            return TenantGoals(year=resolved_year, items=[])
        return data

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_insights(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantInsights:
        """Proactive "what's notable" insights for a client's dashboard."""
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return _empty_tenant_insights()

        generated_at = timezone.now()

        def _parse(raw: str | None) -> date | None:
            try:
                return date.fromisoformat(raw) if raw else None
            except ValueError:
                return None

        start, end = _parse(start_date), _parse(end_date)

        def _build():
            from recaps.report_cache import cached_tenant_report
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            dids = _caller_distributor_ids(info, target_tenant_id)
            norm_states, norm_chains, norm_dist, scope_kw = _normalize_scope_filters(
                states, chains, dids
            )
            cache_params: dict = {
                "start": start.isoformat() if start else None,
                "end": end.isoformat() if end else None,
            }
            if norm_states:
                cache_params["states"] = norm_states
            if norm_chains:
                cache_params["chains"] = norm_chains
            if norm_dist:
                cache_params["dist"] = norm_dist
            return cached_tenant_report(
                "tenant_insights",
                target_tenant_id,
                cache_params,
                lambda: _call_with_supported_kwargs(
                    build_insight_buckets_scoped,
                    target_tenant_id,
                    start,
                    end,
                    **scope_kw,
                ),
                domain="core_recaps",
            )

        try:
            built = await run_offthread(_build)
        except Exception:
            logger.exception("tenant_insights failed tenant=%s", target_tenant_id)
            return _empty_tenant_insights()

        if built is None:
            return _empty_tenant_insights()

        items, scope_label = built
        return _build_tenant_insights_type(items, generated_at, scope_label)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_weekly_narration(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> TenantWeeklyNarration | None:
        """Latest stored weekly narration, for Ignite staff only. No model
        call. Never emails.

        The paragraph is written for Ignite ops and counts recaps nobody has
        approved yet, so anyone who is not staff gets null. A tenant with no
        stored row returns null.
        """
        service = _CampaignReportService()
        try:
            if not await service.is_staff_caller(info):
                return None
            target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        except Exception:
            return None
        if target_tenant_id is None:
            return None

        def _load():
            from tenants.models import TenantWeeklyNarration as NarrationRow

            return (
                NarrationRow.objects.filter(tenant_id=target_tenant_id)
                .order_by("-week_start")
                .first()
            )

        try:
            row = await run_offthread(_load)
        except Exception:
            logger.exception(
                "tenant_weekly_narration failed tenant=%s", target_tenant_id
            )
            return None
        if row is None:
            return None
        return TenantWeeklyNarration(
            week_start=row.week_start.isoformat(),
            week_end=row.week_end.isoformat(),
            body=row.body,
            filed_recaps=row.filed_recaps,
            generated_at=row.generated_at.isoformat(),
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_sentiment(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
    ) -> TenantSentiment | None:
        """"What people are saying" — AI-summarized consumer sentiment.

        Returns a compact read on how CONSUMERS reacted across the tenant's
        activations (overall sentiment, a one-line summary,
        recurring themes, and a few verbatim quotes), distilled by OpenAI from
        the free-text feedback on the tenant's recaps. Because the read costs an
        AI call it is served from a daily-refreshed cache (see
        :func:`recaps.tenant_sentiment.get_or_refresh_tenant_sentiment`): a
        fresh snapshot is served as-is, otherwise it is regenerated + persisted,
        otherwise the last good snapshot is used.

        The optional ``year`` scopes the summarized feedback to one calendar
        year, identical to :meth:`tenant_kpis`:

        * **Omitted / null** — ALL-TIME across the tenant's whole history.
        * **A year ``Y``** — only feedback whose ``created_at`` falls in
          calendar year ``Y``.

        Tenant scoping is identical to :meth:`tenant_kpis`
        (:meth:`_CampaignReportService.resolve_target_tenant_id`):
        client-role users may ONLY read their own tenant — the ``tenant_id``
        argument is overridden to their own; admins (spark-admin / staff /
        superuser / ``@igniteproductions.co``) may target any tenant.

        Returns ``null`` (not an error) when the query asks for the retired
        ``positivePct`` (a page that prints it would show "% positive" with no
        number), when the tenant is missing/out-of-scope,
        when there is too little feedback to summarize, when the AI service is
        unconfigured/failed, or on any other error — so the frontend can simply
        hide the card. Never raises.
        """
        from recaps.queries import _selection_requests_node_field

        if _selection_requests_node_field(info, "positivePct"):
            return None

        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return None
        is_staff = await service.is_staff_caller(info)

        def _build():
            # Guard the tenant's existence so an admin passing an unknown id
            # degrades to null rather than summarizing over no tenant.
            from recaps.tenant_sentiment import client_sentiment, gather_consumer_feedback
            from tenants.models import Tenant, TenantSentimentSnapshot

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None

            dids = _caller_distributor_ids(info, target_tenant_id)
            if dids:
                payload, generated_at = get_or_refresh_tenant_sentiment(
                    target_tenant_id, year=year, distributor_ids=dids
                )
                payload = client_sentiment(
                    target_tenant_id, payload, generated_at, year
                )
                if payload is None:
                    return None
                sample_size = len(
                    gather_consumer_feedback(
                        target_tenant_id, year=year, distributor_ids=dids
                    )
                )
                return _build_tenant_sentiment_type(
                    payload, sample_size, generated_at
                )

            # Ensure a fresh (or last-good) snapshot exists, then read the
            # persisted row so we carry the authoritative sample_size. The
            # front door never raises and amortises the AI call across the day.
            payload, _generated_at = get_or_refresh_tenant_sentiment(
                target_tenant_id, year=year
            )
            if payload is None:
                return None
            snapshot = (
                TenantSentimentSnapshot.objects.filter(
                    tenant_id=target_tenant_id, year=year
                )
                .order_by("-generated_at")
                .first()
            )
            if snapshot is None:
                return None
            payload = snapshot.payload
            if not is_staff:
                payload = client_sentiment(
                    target_tenant_id, payload, snapshot.generated_at, year
                )
            return _build_tenant_sentiment_type(
                payload, snapshot.sample_size, snapshot.generated_at
            )

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "tenant_sentiment failed tenant=%s year=%s", target_tenant_id, year
            )
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_quality_flags(
        self,
        info: strawberry.Info,
        recap_id: strawberry.ID,
        is_custom: bool = False,
    ) -> RecapQualityResult:
        """Quality-check ONE recap and flag it for review if it looks thin.

        Returns a ``RecapQualityResult`` — a 0-100 ``score`` plus the ``flags``
        raised (missing/low photos, blank feedback, inconsistent or all-zero
        numbers, etc.). Handles BOTH recap shapes: ``isCustom=false`` (the
        default) reads a legacy :class:`recaps.models.Recap`, ``isCustom=true``
        a custom-template :class:`recaps.models.CustomRecap`. The core checks
        are deterministic; when the recap has free-text feedback a small CACHED
        OpenAI pass may add a "thin feedback" flag (see
        :func:`recaps.recap_quality.recap_quality_flags`).

        Answers for a recap the caller can open
        (:meth:`_CampaignReportService.recaps_open_to_caller`): Ignite staff
        any; a brand its own approved recaps, not archived ones; an ambassador
        the recaps they filed.

        Degrades to a clean, neutral ``{score: 100, flags: []}`` (NOT an error)
        when the recap is missing, out-of-scope for the caller, or on any
        failure — so the frontend can render the badge without special-casing.
        Never raises.
        """
        service = _CampaignReportService()
        open_recaps = await service.recaps_open_to_caller(info)

        try:
            rid = resolve_id_to_int(str(recap_id).strip())
        except Exception:
            return RecapQualityResult(score=100, flags=[])

        def _build() -> RecapQualityResult:
            if open_recaps and not open_recaps(is_custom).filter(id=rid).exists():
                return RecapQualityResult(score=100, flags=[])

            result = recap_quality_flags(rid, is_custom=is_custom)
            return _build_recap_quality_type(result)

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "recap_quality_flags failed recap_id=%s is_custom=%s", rid, is_custom
            )
            return RecapQualityResult(score=100, flags=[])

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_photo_reuse(
        self,
        info: strawberry.Info,
        recap_id: strawberry.ID,
        is_custom: bool = False,
    ) -> RecapPhotoReuseResult:
        """Flag photos whose stored hash or path also sits on another recap.

        A check, not a score. Does not call a model. Does not approve, reject,
        or edit the recap. Answers for the same recaps as
        :meth:`recap_quality_flags`, and names a match only on a recap the
        caller can open too. A missing or out-of-scope recap returns an empty
        item list.
        """
        service = _CampaignReportService()
        open_recaps = await service.recaps_open_to_caller(info)

        try:
            rid = resolve_id_to_int(str(recap_id).strip())
        except Exception:
            return RecapPhotoReuseResult(items=[])

        def _build() -> RecapPhotoReuseResult:
            if open_recaps and not open_recaps(is_custom).filter(id=rid).exists():
                return RecapPhotoReuseResult(items=[])
            return _build_recap_photo_reuse(
                photo_reuse_checks(rid, is_custom=is_custom, open_recaps=open_recaps)
            )

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "recap_photo_reuse failed recap_id=%s is_custom=%s", rid, is_custom
            )
            return RecapPhotoReuseResult(items=[])

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_review_checks(
        self,
        info: strawberry.Info,
        recap_id: strawberry.ID,
        is_custom: bool = False,
    ) -> list[RecapReviewCheck]:
        """Plain rule-based review checks beside Approve (roadmap #3).

        Same tenant scoping and never-raise posture as
        :meth:`recap_quality_flags`; out-of-scope / missing recaps return
        the all-``na`` list (which the UI hides) rather than an error.
        Advisory only — no score, no AI, never approves or rejects.
        """
        service = _CampaignReportService()
        open_recaps = await service.recaps_open_to_caller(info)
        staff = await _viewer_is_ignite_staff(info)
        try:
            rid = resolve_id_to_int(str(recap_id).strip())
        except Exception:
            return _build_recap_review_checks(recap_review_checks(0))

        def _build() -> list[RecapReviewCheck]:
            if open_recaps and not open_recaps(is_custom).filter(id=rid).exists():
                return _build_recap_review_checks(recap_review_checks(0))
            return _build_recap_review_checks(
                recap_review_checks(
                    rid, is_custom=is_custom, include_staff_only=staff
                )
            )

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "recap_review_checks failed recap_id=%s is_custom=%s", rid, is_custom
            )
            return _build_recap_review_checks(recap_review_checks(0))

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_review_flags(
        self,
        info: strawberry.Info,
        recap_ids: list[strawberry.ID],
        is_custom: bool = False,
    ) -> list[RecapReviewFlagsForRecap]:
        """Batched flagged review-check summaries for the Needs-review list.

        One GraphQL round-trip for a page of recaps (cap
        :data:`MAX_REVIEW_FLAG_BATCH`). Returns only ``flag`` checks —
        advisory badges so ops can skip opening every row. Never
        auto-approves. Out-of-scope / missing ids return empty ``flags``.
        The BA's submit-time findings (``ba_check_*``) are Ignite staff only.
        """
        service = _CampaignReportService()
        open_recaps = await service.recaps_open_to_caller(info)
        staff = await _viewer_is_ignite_staff(info)

        parsed: list[tuple[str, int]] = []
        for raw in (recap_ids or [])[:MAX_REVIEW_FLAG_BATCH]:
            try:
                rid = resolve_id_to_int(str(raw).strip())
            except Exception:
                continue
            if rid is None:
                continue
            parsed.append((str(raw).strip() or str(rid), int(rid)))

        if not parsed:
            return []

        def _build() -> list[RecapReviewFlagsForRecap]:
            allowed = [rid for _, rid in parsed]
            if open_recaps:
                allowed = list(
                    open_recaps(is_custom)
                    .filter(id__in=allowed)
                    .values_list("id", flat=True)
                )

            by_id = flagged_review_checks_for_ids(
                allowed, is_custom=is_custom, include_staff_only=staff
            )
            bundles: list[RecapReviewFlagsForRecap] = []
            for raw_id, rid in parsed:
                bundles.append(
                    RecapReviewFlagsForRecap(
                        recap_id=strawberry.ID(raw_id),
                        flags=_build_recap_review_flag_summaries(
                            by_id.get(rid, [])
                        ),
                    )
                )
            return bundles

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "recap_review_flags failed is_custom=%s count=%s",
                is_custom,
                len(parsed),
            )
            return [
                RecapReviewFlagsForRecap(
                    recap_id=strawberry.ID(raw_id), flags=[]
                )
                for raw_id, _ in parsed
            ]

    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def recap_review_triage(
        self,
        info: strawberry.Info,
        recap_ids: list[strawberry.ID],
        is_custom: bool = False,
    ) -> list[RecapReviewTriageForRecap]:
        """Batched Clean / Needs Eyes labels for the admin Needs-review list.

        Combines rule review flags, deterministic quality flags, photo
        scores, and shelf readings into one advisory label per recap.
        Ignite staff only (``IsSparkAdminAccess``) — brand clients must
        never see this field. Cap :data:`MAX_REVIEW_FLAG_BATCH`. Never
        auto-approves. Missing / out-of-scope ids return ``clean``.
        """
        service = _CampaignReportService()
        scope_tenant_id = await service.resolve_scope_tenant_id(info)

        parsed: list[tuple[str, int]] = []
        for raw in (recap_ids or [])[:MAX_REVIEW_FLAG_BATCH]:
            try:
                rid = resolve_id_to_int(str(raw).strip())
            except Exception:
                continue
            if rid is None:
                continue
            parsed.append((str(raw).strip() or str(rid), int(rid)))

        if not parsed:
            return []

        def _build() -> list[RecapReviewTriageForRecap]:
            from recaps.models import CustomRecap, Recap

            ids = [rid for _, rid in parsed]
            if is_custom:
                scoped = {
                    row["id"]: row["tenant_id"]
                    for row in CustomRecap.objects.filter(id__in=ids).values(
                        "id", "tenant_id"
                    )
                }
            else:
                scoped = {
                    row["id"]: row["event__tenant_id"]
                    for row in Recap.objects.filter(id__in=ids).values(
                        "id", "event__tenant_id"
                    )
                }

            allowed: list[int] = []
            for _, rid in parsed:
                row_tenant_id = scoped.get(rid)
                if row_tenant_id is None:
                    continue
                if scope_tenant_id is not None and row_tenant_id != scope_tenant_id:
                    continue
                allowed.append(rid)

            by_id = recap_review_triage_for_ids(allowed, is_custom=is_custom)
            attach_triage_why(by_id)
            bundles: list[RecapReviewTriageForRecap] = []
            for raw_id, rid in parsed:
                (
                    label,
                    reasons,
                    why,
                    why_source,
                    merchandising_signals,
                ) = _build_recap_triage(
                    by_id.get(
                        rid,
                        {
                            "label": LABEL_CLEAN,
                            "reasons": [],
                            "merchandising_signals": [],
                        },
                    )
                )
                bundles.append(
                    RecapReviewTriageForRecap(
                        recap_id=strawberry.ID(raw_id),
                        label=label,
                        reasons=reasons,
                        why=why,
                        why_source=why_source,
                        merchandising_signals=merchandising_signals,
                    )
                )
            return bundles

        try:
            return await run_offthread(_build)
        except Exception:
            logger.exception(
                "recap_review_triage failed is_custom=%s count=%s",
                is_custom,
                len(parsed),
            )
            return [
                RecapReviewTriageForRecap(
                    recap_id=strawberry.ID(raw_id),
                    label=LABEL_CLEAN,
                    reasons=[],
                    why=None,
                    why_source="",
                )
                for raw_id, _ in parsed
            ]


# Maps each ``setTenantGoals`` mutation argument to its ``TenantGoal``
# column. Only arguments the caller actually provides (non-null) are
# written, so a partial update leaves the other targets untouched.
_SET_TENANT_GOAL_FIELDS: tuple[tuple[str, str], ...] = (
    ("target_consumers_reached", "target_consumers_reached"),
    ("target_samples_distributed", "target_samples_distributed"),
    ("target_products_sold", "target_products_sold"),
    ("target_total_engagements", "target_total_engagements"),
)


@strawberry.type
class TenantGoalsMutations:
    """Mutation surface for per-client KPI targets (the clients schema).

    The write side of the ``tenantGoals`` query: upserts one client's
    annual targets and returns the refreshed pace-to-target view. Tenant
    scoping matches the read resolvers exactly
    (:meth:`_CampaignReportService.resolve_target_tenant_id`): admins may
    target any tenant; clients are pinned to their own.
    """

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_tenant_goals(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int,
        target_consumers_reached: int | None = None,
        target_samples_distributed: int | None = None,
        target_products_sold: int | None = None,
        target_total_engagements: int | None = None,
    ) -> TenantGoals:
        """Upsert one client's annual KPI targets; return the refreshed goals.

        Creates or updates the (tenant, year)
        :class:`tenants.models.TenantGoal`, writing ONLY the targets the
        caller supplies (a null argument leaves that target as-is — newly
        created rows keep the model default of 0 for any target left null).
        Returns the same shape as the ``tenantGoals`` query, recomputed
        against the live actuals for ``year``.

        Tenant scoping (see
        :meth:`_CampaignReportService.resolve_target_tenant_id`):
        client-role users may ONLY write their own tenant — the
        ``tenant_id`` argument is overridden to their own; admins
        (spark-admin / staff / superuser / ``@igniteproductions.co``) may
        target any tenant.

        Degrades like the read side rather than raising: an out-of-scope /
        unusable tenant id, or an unknown tenant, resolves to
        ``TenantGoals(year=<year>, items=[])``.
        """
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None:
            return TenantGoals(year=year, items=[])

        # Collect only the targets the caller actually provided (non-null),
        # so a partial mutation never clobbers untouched targets.
        provided = {
            field: value
            for (arg, field), value in zip(
                _SET_TENANT_GOAL_FIELDS,
                (
                    target_consumers_reached,
                    target_samples_distributed,
                    target_products_sold,
                    target_total_engagements,
                ),
            )
            if value is not None
        }

        def _upsert():
            from tenants.models import Tenant, TenantGoal

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None

            with transaction.atomic():
                goal, _created = TenantGoal.objects.get_or_create(
                    tenant_id=target_tenant_id,
                    year=year,
                )
                if provided:
                    update_fields = ["updated_at"]
                    for field, value in provided.items():
                        setattr(goal, field, value)
                        update_fields.append(field)
                    goal.save(update_fields=update_fields)

            return _build_tenant_goals(target_tenant_id, year)

        try:
            data = await sync_to_async(_upsert, thread_sensitive=True)()
        except Exception:
            logger.exception(
                "set_tenant_goals failed tenant=%s year=%s", target_tenant_id, year
            )
            return TenantGoals(year=year, items=[])

        if data is None:
            return TenantGoals(year=year, items=[])
        return data


# ── Scheduled monthly client-report controls (clients schema) ──────────
#
# The write side the web admin's "Scheduled Reports" panel needs for the
# #698 feature (the `send_scheduled_client_reports` cron):
#
#   * setScheduledReportEnabled — flip a tenant's opt-in switch
#     (Tenant.scheduled_report_enabled) on/off.
#   * sendTestClientReport — a SAFE PREVIEW: generate one tenant's monthly
#     report PDF and email it to ONLY the requesting user's own address, so
#     Ignite can eyeball the deliverable WITHOUT ever emailing the client.
#
# Both are tenant-scoped exactly like the read side + TenantGoalsMutations
# (_CampaignReportService.resolve_target_tenant_id): clients are pinned to
# their own tenant; admins (spark-admin / staff / superuser /
# @igniteproductions.co) may target any tenant. Both NEVER raise — every
# failure path resolves to success=False + a human-readable message.


@strawberry.input
class SetScheduledReportEnabledInput(SparkGraphQLInput):
    """Flip one tenant's scheduled-monthly-report opt-in switch.

    ``tenantId`` is the brand to toggle (a client may only toggle their own —
    the value is overridden server-side); ``enabled`` is the new state.
    """

    tenant_id: strawberry.ID
    enabled: bool


@strawberry.type
class SetScheduledReportEnabledResponse:
    success: bool
    message: str
    # The persisted state after the mutation. Authoritative ONLY when
    # ``success`` is true; on a no-op / failure it echoes the requested value
    # (which was NOT applied), so callers should gate on ``success`` first.
    enabled: bool
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class SetClientWeeklyDigestEnabledInput(SparkGraphQLInput):
    """Flip one tenant's weekly client-digest opt-in switch.

    ``tenantId`` is the brand to toggle (a client may only toggle their own —
    the value is overridden server-side); ``enabled`` is the new state.
    """

    tenant_id: strawberry.ID
    enabled: bool


@strawberry.type
class SetClientWeeklyDigestEnabledResponse:
    success: bool
    message: str
    # The persisted state after the mutation. Authoritative ONLY when
    # ``success`` is true; on a no-op / failure it echoes the requested value
    # (which was NOT applied), so callers should gate on ``success`` first.
    enabled: bool
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class SendTestClientReportInput(SparkGraphQLInput):
    """Request a SAFE PREVIEW of a tenant's monthly report.

    ``tenantId`` is the brand to preview (tenant-scoped — a client may only
    preview their own). ``month`` optionally overrides the reporting period as
    ``"YYYY-MM"``; omitted/null → the prior COMPLETE month (the same period the
    cron defaults to). The PDF is emailed to ONLY the requesting user's own
    email — NEVER the tenant's client recipients.
    """

    tenant_id: strawberry.ID
    month: str | None = None


@strawberry.type
class SendTestClientReportResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class ExportExpenseReceiptsInput:
    """Month-end expense receipts export. ``tenant_id`` follows the same
    admin-honored / client-pinned scoping as the report toggles. Dates
    are inclusive ``YYYY-MM-DD``."""
    start_date: str
    end_date: str
    tenant_id: strawberry.ID | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class ExportExpenseReceiptsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    # CSV text — the FE saves it as a Blob download (no extra round trip).
    csv_text: str | None = None
    # GCS public URL of the receipt-image PDF bundle.
    pdf_url: str | None = None
    recap_count: int = 0
    receipt_count: int = 0
    total_spend: float = 0.0


@strawberry.type
class FieldSamplingCalloutSummary:
    """The on-demand AI narrative over one Field Sampling Report
    window's deterministic call-outs feed — see
    :func:`recaps.field_sampling_report.generate_ai_callout_summary`.

    ``summary`` is None when OpenAI is unavailable/fails (never an error —
    the caller already has the deterministic :class:`FieldCallout` feed to
    fall back to) OR when there were no call-outs to summarize.
    """

    summary: str | None


@strawberry.type
class FieldSamplingReportMutations:
    """Mutation surface for the Field Sampling Report's OPTIONAL AI layer.

    Deliberately separate from the (free, deterministic, always-on) read
    side: generating a narrative costs a real OpenAI call, so it only
    happens when a user explicitly clicks "Summarize with AI" — never
    automatically on page load. Matches this codebase's own precedent
    (recaps/tenant_insights.py replaced free-form AI summaries with fixed
    deterministic buckets for reliability on numbers a client sees).
    """

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def generate_field_sampling_callout_summary(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
        event_type_id: strawberry.ID | None = None,
        market: str | None = None,
    ) -> FieldSamplingCalloutSummary:
        """Ask OpenAI to summarize this EXACT window's deterministic
        call-outs feed (same args as ``tenantFieldSamplingReport`` — the
        frontend calls this with whatever window it's currently showing).

        Never raises: an out-of-scope tenant, unparseable dates, no
        call-outs in window, or any AI failure all resolve to
        ``FieldSamplingCalloutSummary(summary=None)`` — the caller keeps
        showing the deterministic feed either way.
        """
        empty = FieldSamplingCalloutSummary(summary=None)
        service = _CampaignReportService()
        target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        if target_tenant_id is None or await service.is_ambassador_caller(info):
            return empty
        is_staff = await service.is_staff_caller(info)

        try:
            start_d = datetime.fromisoformat(start_date).date()
            end_d = datetime.fromisoformat(end_date).date()
        except (ValueError, TypeError):
            return empty

        et_id: int | None = None
        if event_type_id is not None:
            raw = str(event_type_id).strip()
            if raw:
                try:
                    et_id = resolve_id_to_int(raw)
                except Exception:
                    et_id = None

        brand_id: int = target_tenant_id

        def _build() -> str | None:
            from tenants.models import Tenant
            from recaps.field_sampling_report import field_callouts, samples_per_hour
            from spark_mcp.privacy import Scrubber

            tenant = Tenant.objects.filter(id=brand_id).first()
            if tenant is None:
                return None
            anchor = timezone.now().replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            start_dt = anchor.replace(
                year=start_d.year, month=start_d.month, day=start_d.day
            )
            end_dt = anchor.replace(
                year=end_d.year, month=end_d.month, day=end_d.day
            ) + timedelta(days=1)
            # The same recaps the report itself shows this caller: a brand user
            # gets approved recaps only, a distributor user only their own.
            approved_only = not is_staff
            distributor_ids = _caller_distributor_ids(
                info, tenant.id, is_admin=is_staff
            )
            callouts = field_callouts(
                tenant.id,
                start_dt,
                end_dt,
                et_id,
                market,
                approved_only=approved_only,
                distributor_ids=distributor_ids,
            )
            if not callouts:
                return None
            context = samples_per_hour(
                tenant.id,
                start_dt,
                end_dt,
                et_id,
                market,
                approved_only=approved_only,
                distributor_ids=distributor_ids,
            )
            summary = generate_ai_callout_summary(tenant.name, callouts, context)
            if summary and not is_staff:
                summary = Scrubber(tenant.id).text(summary)
            return summary

        try:
            summary = await run_offthread(_build)
        except Exception:
            logger.exception(
                "field_sampling_callout_summary failed tenant=%s", target_tenant_id
            )
            return empty

        return FieldSamplingCalloutSummary(summary=summary)


@strawberry.input
class SetMyReportSubscriptionInput(SparkGraphQLInput):
    """Subscribe / unsubscribe the SIGNED-IN person to a brand's monthly
    report email. ``tenantId`` is overridden server-side for clients (own
    brand only)."""

    tenant_id: strawberry.ID
    subscribed: bool


@strawberry.type
class MyReportSubscriptionResponse:
    success: bool
    message: str
    # Authoritative only when ``success`` is true.
    subscribed: bool
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class SetProgramShareEnabledInput(SparkGraphQLInput):
    """Turn a brand's public program link on or off. ``tenantId`` is
    overridden server-side for clients (own brand only)."""

    tenant_id: strawberry.ID
    enabled: bool
    # When turning the link on: stop it working after this many days.
    # Omitted / null / 0 = no expiry. Ignored when turning the link off.
    expires_in_days: int | None = None


@strawberry.type
class ProgramShareLink:
    """State of a brand's public program link. ``token`` is only present
    while the link is on and not expired."""

    enabled: bool
    token: str | None = None
    # ISO timestamp the link stops working, or null for no expiry.
    expires_at: str | None = None
    expired: bool = False
    # Times the public page has been opened, and when last (ISO).
    views: int = 0
    last_viewed_at: str | None = None


@strawberry.type
class SetProgramShareEnabledResponse:
    success: bool
    message: str
    enabled: bool
    token: str | None = None
    expires_at: str | None = None
    client_mutation_id: strawberry.ID | None = None


async def _program_share_state(info, requested_tenant_id) -> ProgramShareLink | None:
    """The caller's view of a brand's link, or None when out of scope."""
    service = _CampaignReportService()
    try:
        tenant_id = await service.resolve_target_tenant_id(info, requested_tenant_id)
    except Exception:  # noqa: BLE001
        return None
    if tenant_id is None:
        return None
    # The link opens the whole brand's results.
    from events.distributor_scope import works_shifts_only

    if await run_offthread(_caller_distributor_ids, info, tenant_id):
        return None
    if not await service.is_staff_caller(info) and await run_offthread(
        works_shifts_only, info.context.request.user.pk, tenant_id
    ):
        return None

    def _read():
        from tenants.models import Tenant

        return (
            Tenant.objects.filter(id=tenant_id)
            .values_list(
                "program_share_enabled",
                "program_share_expires_at",
                "program_share_views",
                "program_share_last_viewed_at",
            )
            .first()
        )

    row = await run_offthread(_read)
    if row is None:
        return None
    return _program_share_link(tenant_id, *row)


def _program_share_link(tenant_id, enabled, expires_at, views, last_viewed_at):
    from django.utils import timezone as _tz

    from recaps.program_tokens import make_program_token

    expired = bool(enabled and expires_at is not None and expires_at <= _tz.now())
    live = bool(enabled) and not expired
    return ProgramShareLink(
        enabled=bool(enabled),
        token=make_program_token(tenant_id) if live else None,
        expires_at=expires_at.isoformat() if expires_at else None,
        expired=expired,
        views=int(views or 0),
        last_viewed_at=last_viewed_at.isoformat() if last_viewed_at else None,
    )


@strawberry.type
class RecapFieldTotal:
    """One recap-form field rolled up across a brand's approved recaps.
    ``kind`` is ``count`` / ``money`` (``total`` is a sum) or ``average``
    (``total`` is the mean — prices, rates, ratings)."""

    label: str
    kind: str
    total: float
    average: float
    recaps: int
    is_percent: bool
    # True when this question is one of the counts behind consumers sampled.
    sampled_question: bool = False


@strawberry.type
class RecapFieldTotalSection:
    section: str
    fields: list[RecapFieldTotal]


@strawberry.type
class EfficiencyRow:
    """Samples and units per staffed hour for one slice (a weekday, a part
    of the day, a store, or the whole window). Rates are null when the slice
    has no clocked hours. ``conversion_pct`` is ``conversion_sold`` over
    ``conversion_base``, counted from the recaps in the program's conversion
    rate, so slices add up to the window's own rate."""

    label: str
    recaps: int
    sampled: int
    sold: int
    hours: float
    samples_per_hour: float | None
    units_per_hour: float | None
    conversion_sold: int = 0
    conversion_base: int = 0
    conversion_pct: float | None = None
    avg_units_per_visit: float | None = None
    avg_consumers_per_visit: float | None = None


@strawberry.type
class EfficiencyHeatmapCell:
    weekday: str
    daypart: str
    recaps: int
    sampled: int
    sold: int
    hours: float
    samples_per_hour: float | None = None
    units_per_hour: float | None = None
    conversion_sold: int = 0
    conversion_base: int = 0
    conversion_pct: float | None = None
    avg_units_per_visit: float | None = None
    avg_consumers_per_visit: float | None = None


@strawberry.type
class FieldEfficiency:
    total: EfficiencyRow
    by_weekday: list[EfficiencyRow]
    by_daypart: list[EfficiencyRow]
    top_stores: list[EfficiencyRow]
    recaps_without_hours: int
    # The day/shift sentence, worded from rows whose rates were kept.
    headline: str = ""
    # "model" or "template"
    headline_source: str = "template"
    # Slices whose per-hour figure was held because the clock cannot support it.
    rates_held: int = 0
    heatmap: list[EfficiencyHeatmapCell] = strawberry.field(default_factory=list)
    retailers: list[str] = strawberry.field(default_factory=list)


@strawberry.type
class GalleryPhoto:
    id: str
    url: str
    category: str
    recap_uuid: str
    store: str
    state: str
    event_date: str
    # True for a best photo: pinned by staff, or chosen by the scorer and
    # not unpinned. ``caption`` is the scorer's short description of the
    # setup, product and setting ("" when the photo has not been scored).
    is_pick: bool = False
    caption: str = ""
    # True when this photo belongs after the others (blurry, dark, washed out
    # or too small). Nothing is said about who decided what.
    lead_last: bool = False


@strawberry.type
class PhotoGalleryPage:
    total: int
    photos: list[GalleryPhoto]
    categories: list[str]
    states: list[str]


@strawberry.type
class ConsumerWeek:
    """Consumers sampled in one Monday-to-Sunday week.

    ``recaps`` / ``events`` recorded a sampled number (the base for "per
    demo"); ``approved_recaps`` / ``approved_events`` are all of them."""

    week_start: str
    consumers: int
    recaps: int
    events: int = 0
    approved_recaps: int = 0
    approved_events: int = 0


@strawberry.type
class ConsumerMonth:
    """Consumers sampled in one calendar month, by event date. Counted from
    the recaps, not from the weeks: a week can cross two months."""

    month_start: str
    consumers: int
    recaps: int
    events: int = 0
    approved_recaps: int = 0
    approved_events: int = 0


@strawberry.type
class ConsumerBreakdownRow:
    """Consumers sampled at one store or in one state.

    ``kind`` is ``named`` for a real store / state, ``venue`` for a festival
    or event activation named only by its walk-in event title (store split
    only), ``other`` for the folded tail of a long list, and ``missing`` for
    recaps whose event has no store or no state recorded (``label`` is blank
    for the last two).

    A place where nobody was sampled has no row, so ``approved_events`` over
    the rows can be less than the breakdown's own."""

    label: str
    kind: str
    consumers: int
    recaps: int
    # The Account Map store this row is, when it can be placed (store split
    # only): opens /store/<key>.
    store_key: str | None = None
    events: int = 0
    approved_recaps: int = 0
    approved_events: int = 0


@strawberry.type
class ConsumerBreakdown:
    """Consumers sampled over a window, split three ways. Every split adds
    up to ``total``."""

    total: int
    # Approved recaps that recorded a sampled number, and the distinct events
    # they were filed on: the base for "per demo".
    recaps: int
    events: int
    by_week: list[ConsumerWeek]
    # Physical stores ("Total Wine & More — Omaha, NE"); ``store_count`` is
    # how many. ``by_retailer`` is the same recaps by chain or account name.
    by_store: list[ConsumerBreakdownRow]
    by_state: list[ConsumerBreakdownRow]
    store_count: int
    state_count: int
    by_retailer: list[ConsumerBreakdownRow] = strawberry.field(default_factory=list)
    retailer_count: int = 0
    # Every approved recap and its distinct events, sampled number or not:
    # what a page prints as "Events" for the same filters and channel.
    approved_recaps: int = 0
    approved_events: int = 0
    by_month: list[ConsumerMonth] = strawberry.field(default_factory=list)


@strawberry.type
class TenantChannelSplit:
    """Side-by-side scorecard separating In-Store Retail, On-Premise, and Field Events."""

    has_multiple_channels: bool
    retail_recaps: int
    onprem_recaps: int
    field_recaps: int
    total_recaps: int
    store_events: int
    store_sampled: int
    store_units_sold: int
    store_conversion_base: int
    store_conversion_pct: float | None
    store_doors_hit: int
    retail_events: int
    retail_sampled: int
    retail_units_sold: int
    retail_conversion_pct: float | None
    retail_doors_hit: int
    onprem_events: int
    onprem_sampled: int
    onprem_units_sold: int
    onprem_conversion_pct: float | None
    onprem_account_spend: float
    onprem_accounts_hit: int
    field_events: int
    field_sampled: int
    field_people_engaged: int
    field_hours: float
    field_samples_per_hour: float | None
    field_avg_per_event: float | None
    field_purchase_intent_pct: float | None
    field_venues_hit: int
    # Distinct events across every channel. An event with recaps in two
    # channels is in both of theirs and once here; seeding is only here.
    total_events: int = 0


def _iso_date(raw):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).date()
    except (ValueError, TypeError):
        return None


@strawberry.input
class IssueCheckinCodeInput(SparkGraphQLInput):
    """Issue a brand's standing ambassador check-in link (staff only)."""

    tenant_id: strawberry.ID


@strawberry.type
class IssueCheckinCodeResponse:
    success: bool
    message: str
    code: str | None = None
    url: str | None = None
    # False when the brand already had a code (it is never rotated).
    created: bool = False
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class SetBoothDayCountingInput(SparkGraphQLInput):
    """Count one recap per store per day in recap roll-ups (staff only)."""

    tenant_id: strawberry.ID
    enabled: bool


@strawberry.type
class SetBoothDayCountingResponse:
    success: bool
    message: str
    enabled: bool
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class ReportSubscriptionQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def program_share_link(
        self, info: strawberry.Info, tenant_id: strawberry.ID | None = None
    ) -> ProgramShareLink:
        """Whether this brand's public program link is on, and its token.
        Never raises; out of scope reads as off."""
        try:
            state = await _program_share_state(info, tenant_id)
        except Exception:  # noqa: BLE001
            state = None
        return state or ProgramShareLink(enabled=False, token=None)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_recap_field_totals(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> list[RecapFieldTotalSection]:
        """Every numeric recap answer for a brand, totalled field by field
        under the form's own sections. Approved recaps only, windowed by
        event date. Tenant scoping matches ``tenantKpis``. Never raises —
        degrades to an empty list."""
        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
        except Exception:  # noqa: BLE001
            return []
        if target_tenant_id is None:
            return []

        def _d(raw):
            if not raw:
                return None
            try:
                return datetime.fromisoformat(raw).date()
            except (ValueError, TypeError):
                return None

        start_d, end_d = _d(start_date), _d(end_date)

        def _build():
            from recaps.recap_field_totals import tenant_recap_field_totals
            from recaps.report_cache import cached_tenant_report
            from utils.graphql.territory import normalize_chains, normalize_states

            norm_states = sorted(normalize_states(states))
            norm_chains = sorted(normalize_chains(chains), key=str.casefold)
            dids = _caller_distributor_ids(info, target_tenant_id)
            norm_dist = sorted({int(d) for d in dids}) if dids else []
            cache_params: dict = {
                "start": start_d.isoformat() if start_d else None,
                "end": end_d.isoformat() if end_d else None,
                "states": norm_states,
                "chains": norm_chains,
            }
            if norm_dist:
                cache_params["dist"] = norm_dist
            dist_kw = {"distributor_ids": norm_dist} if norm_dist else {}
            return cached_tenant_report(
                "tenant_recap_field_totals",
                target_tenant_id,
                cache_params,
                lambda: tenant_recap_field_totals(
                    target_tenant_id,
                    start_d,
                    end_d,
                    states=norm_states or None,
                    chains=norm_chains or None,
                    **dist_kw,
                ),
                domain="core_recaps",
            )

        try:
            sections = await run_offthread(_build)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "tenantRecapFieldTotals failed tenant=%s: %s", target_tenant_id, exc
            )
            return []
        return [
            RecapFieldTotalSection(
                section=sec["section"],
                fields=[RecapFieldTotal(**f) for f in sec["fields"]],
            )
            for sec in sections
        ]

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_field_efficiency(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> FieldEfficiency | None:
        """Samples and units per staffed hour — overall, by weekday, by part
        of day and by store. Approved recaps, windowed by event date; tenant
        scoping matches ``tenantKpis``. None when out of scope or on error."""
        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
        except Exception:  # noqa: BLE001
            return None
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)

        def _build():
            from recaps.field_efficiency import tenant_field_efficiency

            dids = _caller_distributor_ids(info, target)
            dist_kw = {"distributor_ids": dids} if dids else {}
            return tenant_field_efficiency(
                target, start_d, end_d, states=states, chains=chains, **dist_kw
            )

        try:
            data = await run_offthread(_build)
        except Exception as exc:  # noqa: BLE001
            logger.exception("tenantFieldEfficiency failed tenant=%s: %s", target, exc)
            return None

        def _row(d: dict) -> EfficiencyRow:
            return EfficiencyRow(**d)

        return FieldEfficiency(
            total=_row(data["total"]),
            by_weekday=[_row(d) for d in data["by_weekday"]],
            by_daypart=[_row(d) for d in data["by_daypart"]],
            top_stores=[_row(d) for d in data["top_stores"]],
            recaps_without_hours=data["recaps_without_hours"],
            headline=str(data.get("headline") or ""),
            headline_source=str(data.get("headline_source") or "template"),
            rates_held=int(data.get("rates_held") or 0),
            heatmap=[
                EfficiencyHeatmapCell(**cell) for cell in (data.get("heatmap") or [])
            ],
            retailers=list(data.get("retailers") or []),
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_consumer_breakdown(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
        channel: str | None = None,
    ) -> ConsumerBreakdown | None:
        """Consumers sampled by week, by store and by state, from one pass so
        each split adds up to the same total. Approved recaps, windowed by
        event date; tenant scoping matches ``tenantKpis``. None when out of
        scope or on error, so a chart never draws a partial number."""
        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
        except Exception:  # noqa: BLE001
            return None
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)
        req = getattr(getattr(info, "context", None), "request", None)
        user = getattr(req, "user", None) if req is not None else None
        is_admin: bool | None = None
        if user is not None and getattr(user, "is_authenticated", False):
            role_slug, is_staff, is_super, email = await resolve_request_user_access(
                user, request=req
            )
            is_admin = _is_admin_access(role_slug, is_staff, is_super, email)

        def _build():
            from recaps.consumer_breakdown import tenant_consumer_breakdown

            dids = _caller_distributor_ids(info, target, is_admin=is_admin)
            dist_kw = {"distributor_ids": dids} if dids else {}
            ch_kw = {"channel": channel} if channel else {}
            return tenant_consumer_breakdown(
                target, start_d, end_d, states=states, chains=chains, **dist_kw, **ch_kw
            )

        try:
            data = await run_offthread(_build)
        except Exception as exc:  # noqa: BLE001
            logger.exception("tenantConsumerBreakdown failed tenant=%s: %s", target, exc)
            return None

        return ConsumerBreakdown(
            total=data["total"],
            recaps=data["recaps"],
            events=data["events"],
            by_week=[ConsumerWeek(**w) for w in data["by_week"]],
            by_month=[ConsumerMonth(**m) for m in data["by_month"]],
            by_store=[ConsumerBreakdownRow(**r) for r in data["by_store"]],
            by_retailer=[ConsumerBreakdownRow(**r) for r in data["by_retailer"]],
            retailer_count=data["retailer_count"],
            by_state=[ConsumerBreakdownRow(**r) for r in data["by_state"]],
            store_count=data["store_count"],
            state_count=data["state_count"],
            approved_recaps=data["approved_recaps"],
            approved_events=data["approved_events"],
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_channel_split(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantChannelSplit | None:
        """Channel-separated scorecard (In-Store Retail, On-Premise, and Field Events)."""
        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
        except Exception:  # noqa: BLE001
            return None
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)

        def _build():
            from recaps.tenant_overview import tenant_channel_split

            dids = _caller_distributor_ids(info, target)
            dist_kw = {"distributor_ids": dids} if dids else {}
            return tenant_channel_split(
                target, start_d, end_d, states=states, chains=chains, **dist_kw
            )

        try:
            data = await _run_report_offthread(_build)
        except Exception as exc:  # noqa: BLE001
            logger.exception("tenantChannelSplit failed tenant=%s: %s", target, exc)
            return None
        if not data:
            return None
        return TenantChannelSplit(**data)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_photo_gallery(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        state: str | None = None,
        store: str | None = None,
        category: str | None = None,
        include_paperwork: bool = False,
        first: int = 60,
        offset: int = 0,
        picks_only: bool = False,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> PhotoGalleryPage:
        """Field photos from a brand's approved recaps, newest event first,
        with the filter choices available in the window. Receipts and other
        paperwork are excluded unless ``includePaperwork`` — and only staff
        may ask for them. ``picksOnly`` keeps the best photos only (never a
        receipt), strongest first. Never raises; degrades to an empty page."""
        empty = PhotoGalleryPage(total=0, photos=[], categories=[], states=[])
        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
            user = await service.get_user(info)
            role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        except Exception:  # noqa: BLE001
            return empty
        if target is None:
            return empty
        is_admin = _is_admin_access(role_slug, is_staff, is_super, email)
        paperwork = bool(include_paperwork) and is_admin
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)

        def _build():
            from recaps.photo_gallery import tenant_photo_gallery

            dids = _caller_distributor_ids(info, target, is_admin=is_admin)
            dist_kw = {"distributor_ids": dids} if dids else {}
            return tenant_photo_gallery(
                target,
                start=start_d,
                end=end_d,
                state=state,
                store=store,
                category=category,
                include_paperwork=paperwork,
                picks_only=bool(picks_only),
                first=first,
                offset=offset,
                states=states,
                chains=chains,
                **dist_kw,
            )

        try:
            data = await run_offthread(_build)
        except Exception as exc:  # noqa: BLE001
            logger.exception("tenantPhotoGallery failed tenant=%s: %s", target, exc)
            return empty
        return PhotoGalleryPage(
            total=data["total"],
            photos=[GalleryPhoto(**p) for p in data["photos"]],
            categories=data["categories"],
            states=data["states"],
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_booth_day_counting(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> bool:
        """True when this brand's recap roll-ups count one recap per store
        per day. Tenant scoping matches ``tenantKpis``; never raises."""
        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
        except Exception:  # noqa: BLE001
            return False
        if target is None:
            return False

        def _read() -> bool:
            from tenants.models import Tenant

            return bool(
                Tenant.objects.filter(id=target)
                .values_list("count_one_recap_per_booth_day", flat=True)
                .first()
            )

        try:
            return await run_offthread(_read)
        except Exception:  # noqa: BLE001
            return False

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_report_subscription(
        self, info: strawberry.Info, tenant_id: strawberry.ID | None = None
    ) -> bool:
        """True when the signed-in person is subscribed to this brand's
        monthly report email. Never raises; out-of-scope → False."""
        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(info, tenant_id)
            user = await service.get_user(info)
        except Exception:  # noqa: BLE001
            return False
        if target_tenant_id is None or user is None:
            return False

        def _read() -> bool:
            from tenants.models import ClientReportSubscription

            return ClientReportSubscription.objects.filter(
                user_id=user.pk, tenant_id=target_tenant_id, monthly_report=True
            ).exists()

        try:
            return await run_offthread(_read)
        except Exception:  # noqa: BLE001
            return False


@strawberry.type
class ScheduledReportMutations:
    """Mutation surface for the scheduled monthly client-report controls
    (the clients schema). The write side of the #698 feature; tenant scoping
    matches the read resolvers + ``TenantGoalsMutations`` exactly
    (:meth:`_CampaignReportService.resolve_target_tenant_id`)."""

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_program_share_enabled(
        self,
        info: strawberry.Info,
        input: SetProgramShareEnabledInput,
    ) -> SetProgramShareEnabledResponse:
        """Switch a brand's public program link on or off. Off revokes every
        link shared so far. Client → own brand only; admins → any."""
        desired = bool(input.enabled)
        try:
            days = int(input.expires_in_days or 0)
        except (TypeError, ValueError):
            days = 0
        days = max(0, min(days, 365))

        def _fail(message: str) -> SetProgramShareEnabledResponse:
            return SetProgramShareEnabledResponse(
                success=False,
                message=message,
                enabled=not desired,
                client_mutation_id=input.client_mutation_id,
            )

        service = _CampaignReportService()
        try:
            tenant_id = await service.resolve_target_tenant_id(info, input.tenant_id)
        except Exception:  # noqa: BLE001
            tenant_id = None
        if tenant_id is None:
            return _fail("You do not have access to this brand.")

        def _write():
            from tenants.models import Tenant

            tenant = Tenant.objects.filter(id=tenant_id).first()
            if tenant is None:
                return None
            from datetime import timedelta as _td

            from django.utils import timezone as _tz

            tenant.program_share_enabled = desired
            if desired:
                # Turning on (or re-saving) sets the expiry the caller chose.
                tenant.program_share_expires_at = (
                    _tz.now() + _td(days=days) if days else None
                )
            tenant.save(
                update_fields=[
                    "program_share_enabled",
                    "program_share_expires_at",
                    "updated_at",
                ]
            )
            return tenant.program_share_enabled, tenant.program_share_expires_at

        try:
            state = await sync_to_async(_write, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception("setProgramShareEnabled failed tenant=%s: %s", tenant_id, exc)
            return _fail("Could not update the program link.")
        if state is None:
            return _fail("Brand not found.")
        from recaps.program_tokens import make_program_token

        enabled_now, expires_at = state
        if enabled_now and expires_at:
            message = (
                f"Program link is on for {days} day{'s' if days != 1 else ''}. "
                "Anyone with the link can view it until then."
            )
        elif enabled_now:
            message = "Program link is on. Anyone with the link can view it."
        else:
            message = "Program link is off. Shared links no longer work."
        return SetProgramShareEnabledResponse(
            success=True,
            message=message,
            enabled=bool(enabled_now),
            token=make_program_token(tenant_id) if enabled_now else None,
            expires_at=expires_at.isoformat() if expires_at else None,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def issue_checkin_code(
        self,
        info: strawberry.Info,
        input: IssueCheckinCodeInput,
    ) -> IssueCheckinCodeResponse:
        """Issue the brand's standing check-in link if it does not have one.
        Ignite staff only. An existing code is returned untouched — rotating
        it would break every link already handed to ambassadors."""

        def _fail(message: str) -> IssueCheckinCodeResponse:
            return IssueCheckinCodeResponse(
                success=False,
                message=message,
                client_mutation_id=input.client_mutation_id,
            )

        service = _CampaignReportService()
        try:
            user = await service.get_user(info)
            role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        except Exception:  # noqa: BLE001
            return _fail("Sign in to issue a check-in link.")
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return _fail("Only Ignite staff can issue a check-in link.")
        try:
            tenant_pk = resolve_id_to_int(input.tenant_id)
        except Exception:  # noqa: BLE001
            return _fail("Brand not found.")

        def _issue():
            from tenants.launch import checkin_url, ensure_checkin_code
            from tenants.models import Tenant

            tenant = Tenant.objects.filter(id=tenant_pk).first()
            if tenant is None:
                return None
            code, created = ensure_checkin_code(tenant)
            return code, checkin_url(code), created

        try:
            issued = await sync_to_async(_issue, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception("issueCheckinCode failed tenant=%s: %s", tenant_pk, exc)
            return _fail("Could not issue a check-in link. Try again.")
        if issued is None:
            return _fail("Brand not found.")
        code, url, created = issued
        return IssueCheckinCodeResponse(
            success=True,
            message=(
                "Check-in link issued." if created else "This brand already has a check-in link."
            ),
            code=code,
            url=url,
            created=created,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_booth_day_counting(
        self,
        info: strawberry.Info,
        input: SetBoothDayCountingInput,
    ) -> SetBoothDayCountingResponse:
        """Switch one-recap-per-store-per-day counting on or off for a brand.
        Ignite staff only: it changes the totals a client sees."""
        desired = bool(input.enabled)

        def _fail(message: str) -> SetBoothDayCountingResponse:
            return SetBoothDayCountingResponse(
                success=False,
                message=message,
                enabled=not desired,
                client_mutation_id=input.client_mutation_id,
            )

        service = _CampaignReportService()
        try:
            user = await service.get_user(info)
            role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        except Exception:  # noqa: BLE001
            return _fail("Sign in to change this.")
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return _fail("Only Ignite staff can change how recaps are counted.")
        try:
            tenant_pk = resolve_id_to_int(input.tenant_id)
        except Exception:  # noqa: BLE001
            return _fail("Brand not found.")

        def _write():
            from tenants.models import Tenant

            tenant = Tenant.objects.filter(id=tenant_pk).first()
            if tenant is None:
                return None
            if tenant.count_one_recap_per_booth_day != desired:
                tenant.count_one_recap_per_booth_day = desired
                tenant.save(
                    update_fields=["count_one_recap_per_booth_day", "updated_at"]
                )
            return tenant.count_one_recap_per_booth_day

        try:
            state = await sync_to_async(_write, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception("setBoothDayCounting failed tenant=%s: %s", tenant_pk, exc)
            return _fail("Could not update the setting.")
        if state is None:
            return _fail("Brand not found.")
        return SetBoothDayCountingResponse(
            success=True,
            message=(
                "Counting one recap per store per day."
                if state
                else "Counting every recap."
            ),
            enabled=bool(state),
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_my_report_subscription(
        self,
        info: strawberry.Info,
        input: SetMyReportSubscriptionInput,
    ) -> MyReportSubscriptionResponse:
        """Subscribe / unsubscribe the signed-in person to a brand's monthly
        report. Affects ONLY the caller's own subscription — never the
        brand-wide recipient list. Tenant scoping matches the other report
        resolvers (client → own brand; admins → any). A distributor login can
        only unsubscribe. Never raises."""

        def _fail(message: str) -> MyReportSubscriptionResponse:
            return MyReportSubscriptionResponse(
                success=False,
                message=message,
                subscribed=bool(input.subscribed),
                client_mutation_id=input.client_mutation_id,
            )

        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(
                info, input.tenant_id
            )
            user = await service.get_user(info)
        except Exception:  # noqa: BLE001
            target_tenant_id, user = None, None
        if target_tenant_id is None or user is None:
            return _fail("You do not have access to this brand.")

        desired = bool(input.subscribed)

        def _write():
            from events.distributor_scope import is_distributor_scoped_user
            from tenants.models import ClientReportSubscription, Tenant

            if not Tenant.objects.filter(id=target_tenant_id).exists():
                return None
            email = (getattr(user, "email", "") or "").strip()
            if desired and not email:
                return "no_email"
            # The report covers the whole brand. A distributor login can turn
            # an old subscription off, not on.
            if desired and is_distributor_scoped_user(user, target_tenant_id):
                return "distributor"
            sub, _created = ClientReportSubscription.objects.get_or_create(
                user_id=user.pk,
                tenant_id=target_tenant_id,
                defaults={"monthly_report": desired},
            )
            if sub.monthly_report != desired:
                sub.monthly_report = desired
                sub.save(update_fields=["monthly_report", "updated_at"])
            return sub.monthly_report

        try:
            state = await sync_to_async(_write, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "setMyReportSubscription failed for tenant=%s: %s",
                target_tenant_id,
                exc,
            )
            return _fail("Could not update your subscription.")
        if state is None:
            return _fail("Brand not found.")
        if state == "no_email":
            return _fail("Your account has no email address to send the report to.")
        if state == "distributor":
            return _fail("Distributor accounts do not get the monthly report.")

        return MyReportSubscriptionResponse(
            success=True,
            message=(
                "You'll get this brand's report by email at the start of each month."
                if state
                else "You're unsubscribed from this brand's monthly report email."
            ),
            subscribed=bool(state),
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_scheduled_report_enabled(
        self,
        info: strawberry.Info,
        input: SetScheduledReportEnabledInput,
    ) -> SetScheduledReportEnabledResponse:
        """Toggle a tenant's ``scheduled_report_enabled`` flag; return the new state.

        Resolves the target tenant via
        :meth:`_CampaignReportService.resolve_target_tenant_id` (client → own
        tenant only; admins → any). Persists the requested ``enabled`` state and
        returns it.

        Never raises: an out-of-scope / unusable tenant id, an unknown tenant,
        or any DB failure resolves to ``success=False`` + a clear message (the
        flag is left untouched).
        """
        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(
                info, input.tenant_id
            )
        except Exception:  # noqa: BLE001
            target_tenant_id = None

        if target_tenant_id is None:
            # Out of scope / unusable id — no-op, do not reveal whether the
            # tenant exists. Echo the (un-applied) requested value.
            return SetScheduledReportEnabledResponse(
                success=False,
                message="You do not have access to this brand.",
                enabled=input.enabled,
                client_mutation_id=input.client_mutation_id,
            )

        desired = bool(input.enabled)

        def _set_flag():
            from tenants.models import Tenant

            tenant = Tenant.objects.filter(id=target_tenant_id).first()
            if tenant is None:
                return None
            if tenant.scheduled_report_enabled != desired:
                tenant.scheduled_report_enabled = desired
                tenant.save(update_fields=["scheduled_report_enabled", "updated_at"])
            return tenant.scheduled_report_enabled

        try:
            new_state = await sync_to_async(_set_flag, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "setScheduledReportEnabled failed for tenant=%s: %s",
                target_tenant_id,
                exc,
            )
            return SetScheduledReportEnabledResponse(
                success=False,
                message="Could not update the scheduled-report setting.",
                enabled=input.enabled,
                client_mutation_id=input.client_mutation_id,
            )

        if new_state is None:
            return SetScheduledReportEnabledResponse(
                success=False,
                message="Brand not found.",
                enabled=input.enabled,
                client_mutation_id=input.client_mutation_id,
            )

        message = (
            "Scheduled monthly report turned ON for this brand."
            if new_state
            else "Scheduled monthly report turned OFF for this brand."
        )
        return SetScheduledReportEnabledResponse(
            success=True,
            message=message,
            enabled=bool(new_state),
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_client_weekly_digest_enabled(
        self,
        info: strawberry.Info,
        input: SetClientWeeklyDigestEnabledInput,
    ) -> SetClientWeeklyDigestEnabledResponse:
        """Toggle a tenant's ``client_weekly_digest_enabled`` flag.

        The weekly digest's own opt-in — independent from the monthly report
        toggle above so each rolls out per tenant separately. Tenant scoping,
        no-op posture, and never-raise behavior mirror
        :meth:`set_scheduled_report_enabled` exactly.
        """
        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(
                info, input.tenant_id
            )
        except Exception:  # noqa: BLE001
            target_tenant_id = None

        if target_tenant_id is None:
            return SetClientWeeklyDigestEnabledResponse(
                success=False,
                message="You do not have access to this brand.",
                enabled=input.enabled,
                client_mutation_id=input.client_mutation_id,
            )

        desired = bool(input.enabled)

        def _set_flag():
            from tenants.models import Tenant

            tenant = Tenant.objects.filter(id=target_tenant_id).first()
            if tenant is None:
                return None
            if tenant.client_weekly_digest_enabled != desired:
                tenant.client_weekly_digest_enabled = desired
                tenant.save(
                    update_fields=["client_weekly_digest_enabled", "updated_at"]
                )
            return tenant.client_weekly_digest_enabled

        try:
            new_state = await sync_to_async(_set_flag, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "setClientWeeklyDigestEnabled failed for tenant=%s: %s",
                target_tenant_id,
                exc,
            )
            return SetClientWeeklyDigestEnabledResponse(
                success=False,
                message="Could not update the weekly-digest setting.",
                enabled=input.enabled,
                client_mutation_id=input.client_mutation_id,
            )

        if new_state is None:
            return SetClientWeeklyDigestEnabledResponse(
                success=False,
                message="Brand not found.",
                enabled=input.enabled,
                client_mutation_id=input.client_mutation_id,
            )

        message = (
            "Weekly client digest turned ON for this brand."
            if new_state
            else "Weekly client digest turned OFF for this brand."
        )
        return SetClientWeeklyDigestEnabledResponse(
            success=True,
            message=message,
            enabled=bool(new_state),
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_expense_receipts(
        self,
        info: strawberry.Info,
        input: ExportExpenseReceiptsInput,
    ) -> ExportExpenseReceiptsResponse:
        """Month-end BA expense receipts → bookkeeping CSV + a GCS-hosted
        PDF bundle of every receipt image, captioned BA · event · amount.

        Collects BOTH recap families (custom receipt-category files /
        spend fields + legacy ``account_spend_amount``), scoped by event
        date. Image fetch fans out on a thread pool (same 16-worker
        sweet spot as the recap PDF) and the WeasyPrint render runs
        off-thread on pure dicts — no ORM mid-render.
        """
        from datetime import date as _date

        from recaps.receipts_export import (
            build_expense_rows_csv,
            build_receipts_bundle_pdf,
            collect_expense_rows,
        )

        fail = lambda msg: ExportExpenseReceiptsResponse(  # noqa: E731
            success=False,
            message=msg,
            client_mutation_id=input.client_mutation_id,
        )

        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(
                info, input.tenant_id
            )
        except Exception:  # noqa: BLE001
            target_tenant_id = None
        # Receipts name the ambassador and what they spent: Ignite staff only.
        if target_tenant_id is None or not await service.is_admin_request(info):
            return fail("You do not have access to this brand.")

        try:
            start = _date.fromisoformat(str(input.start_date))
            end = _date.fromisoformat(str(input.end_date))
        except (TypeError, ValueError):
            return fail("Dates must be YYYY-MM-DD.")
        if end < start:
            return fail("End date is before the start date.")

        try:
            rows = await run_offthread(
                collect_expense_rows, target_tenant_id, start, end
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "exportExpenseReceipts collect failed tenant=%s: %s",
                target_tenant_id,
                exc,
            )
            return fail("Couldn't collect receipts for that range.")

        if not rows:
            return fail("No expense receipts or spend in that range.")

        csv_text = build_expense_rows_csv(rows)
        security_log.note(rows=len(rows))

        # Fan out the image downloads + HEIC/JPEG downscaling, then render + upload.
        def _fetch_images() -> dict[str, bytes]:
            import concurrent.futures as _cf

            from recaps.receipts_export import prepare_receipt_image_bytes
            from utils.gcs import download_blob_bytes

            blobs = list(dict.fromkeys(f["blob"] for r in rows for f in r["files"]))

            def _one(blob: str):
                try:
                    data = download_blob_bytes(blob)
                except Exception:  # noqa: BLE001
                    return None
                if not data or len(data) > 25 * 1024 * 1024:
                    return None
                prepared = prepare_receipt_image_bytes(data)
                if not prepared:
                    return None
                return (blob, prepared)

            out: dict[str, bytes] = {}
            if blobs:
                with _cf.ThreadPoolExecutor(max_workers=16) as pool:
                    for entry in pool.map(_one, blobs):
                        if entry is not None:
                            out[entry[0]] = entry[1]
            return out

        @sync_to_async(thread_sensitive=False)
        def _build_and_upload() -> str | None:
            from uuid import uuid4 as _uuid4
            from django.utils import timezone as _tz

            from tenants.models import Tenant
            from utils.db import close_thread_connections
            from utils.gcs import public_url, upload_bytes

            close_thread_connections()
            try:
                tenant = Tenant.objects.filter(id=target_tenant_id).first()
                tenant_name = tenant.name if tenant else "Brand"
            finally:
                close_thread_connections()
            images = _fetch_images()
            pdf = build_receipts_bundle_pdf(
                tenant_name=tenant_name,
                start=start,
                end=end,
                rows=rows,
                images_by_blob=images,
            )
            ts = _tz.now().strftime("%Y%m%d%H%M%S")
            blob = (
                f"exports/receipts/{target_tenant_id}/"
                f"{start.isoformat()}_{end.isoformat()}_{ts}-{_uuid4().hex}.pdf"
            )
            upload_bytes(blob, pdf, content_type="application/pdf")
            return public_url(blob)

        try:
            pdf_url = await _build_and_upload()
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "exportExpenseReceipts pdf failed tenant=%s: %s",
                target_tenant_id,
                exc,
            )
            # CSV still has every number + link — degrade, don't fail.
            pdf_url = None

        total = sum(r["amount"] for r in rows if r["amount"] is not None)
        return ExportExpenseReceiptsResponse(
            success=True,
            message=(
                f"{len(rows)} recap(s), ${total:,.2f} total spend."
                + ("" if pdf_url else " (PDF bundle failed — CSV only.)")
            ),
            client_mutation_id=input.client_mutation_id,
            csv_text=csv_text,
            pdf_url=pdf_url,
            recap_count=len(rows),
            receipt_count=sum(len(r["files"]) for r in rows),
            total_spend=round(total, 2),
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def send_test_client_report(
        self,
        info: strawberry.Info,
        input: SendTestClientReportInput,
    ) -> SendTestClientReportResponse:
        """SAFE PREVIEW: email a tenant's monthly report to the REQUESTER only.

        Generates the monthly performance PDF
        (:func:`recaps.client_report.build_client_monthly_report_pdf`) for the
        prior COMPLETE month (or ``input.month`` ``"YYYY-MM"``) and emails it via
        :class:`recaps.envelopes.ClientMonthlyReportMailer` to ONLY the
        requesting user's own email — NEVER the tenant's configured client
        recipients. This lets Ignite preview the deliverable without ever
        mailing the brand.

        Tenant-scoped via
        :meth:`_CampaignReportService.resolve_target_tenant_id` (a client may
        only test their own brand). ``include_sentiment=False`` is passed to the
        PDF builder so a preview never triggers a fresh (paid) AI sentiment call.

        Never raises. Returns ``success=False`` + a clear message when: the
        tenant is out of scope, the login is limited to distributors, the
        requesting user has no email on file, or PDF
        generation / send fails (wrapped in try/except + ``logger.exception``).
        """
        # The ONLY recipient — the requesting user's own email. Resolved up
        # front so we never even build a PDF if there's nowhere safe to send it.
        user = info.context.request.user
        requester_email = (getattr(user, "email", "") or "").strip()
        if not requester_email:
            return SendTestClientReportResponse(
                success=False,
                message=(
                    "Your account has no email address on file, so there's "
                    "nowhere to send the preview."
                ),
                client_mutation_id=input.client_mutation_id,
            )

        service = _CampaignReportService()
        try:
            target_tenant_id = await service.resolve_target_tenant_id(
                info, input.tenant_id
            )
        except Exception:  # noqa: BLE001
            target_tenant_id = None

        if target_tenant_id is None:
            return SendTestClientReportResponse(
                success=False,
                message="You do not have access to this brand.",
                client_mutation_id=input.client_mutation_id,
            )

        from events.distributor_scope import is_distributor_scoped_user

        # The PDF covers the whole brand.
        if await sync_to_async(is_distributor_scoped_user)(user, target_tenant_id):
            return SendTestClientReportResponse(
                success=False,
                message="This report is not available for distributor accounts.",
                client_mutation_id=input.client_mutation_id,
            )

        # Resolve the reporting period: the cron's helpers, so a preview
        # reports the SAME window the scheduled run would. An invalid override
        # degrades to a clear message rather than raising.
        from django.core.management.base import CommandError

        from tenants.management.commands.send_scheduled_client_reports import (
            _month_label,
            _parse_month_arg,
            _prior_complete_month,
        )

        raw_month = (input.month or "").strip()
        if raw_month:
            try:
                year, month = _parse_month_arg(raw_month)
            except CommandError:
                return SendTestClientReportResponse(
                    success=False,
                    message="Month must be in YYYY-MM format (e.g. 2026-05).",
                    client_mutation_id=input.client_mutation_id,
                )
        else:
            year, month = _prior_complete_month()
        period_label = _month_label(year, month)

        def _generate_and_send() -> str | None:
            """Build the PDF + email it to the requester only. Returns the
            tenant name on success, or None if the tenant vanished."""
            from tenants.management.commands.send_scheduled_client_reports import (
                Command as _ScheduledReportCommand,
            )
            from tenants.models import Tenant

            from recaps.client_report import build_client_monthly_report_pdf
            from recaps.envelopes import ClientMonthlyReportMailer

            tenant = Tenant.objects.filter(id=target_tenant_id).first()
            if tenant is None:
                return None

            # include_sentiment=False: a preview must never trigger a fresh
            # (paid) AI sentiment call on a cache miss.
            pdf_bytes = build_client_monthly_report_pdf(
                tenant.id, year, month, include_sentiment=False
            )
            filename = _ScheduledReportCommand._pdf_filename(tenant, year, month)

            mailer = ClientMonthlyReportMailer(
                # SAFETY-CRITICAL: the requesting user's own email is the ONLY
                # recipient — NEVER tenant.scheduled_report_recipients().
                recipients=[requester_email],
                tenant_name=tenant.name or "",
                period_label=period_label,
                pdf_bytes=pdf_bytes,
                pdf_filename=filename,
            )
            mailer.send()
            return tenant.name or "this brand"

        try:
            tenant_name = await run_offthread(_generate_and_send)
        except Exception as exc:  # noqa: BLE001 — includes ClientMonthlyReportError
            logger.exception(
                "sendTestClientReport failed for tenant=%s period=%s-%s: %s",
                target_tenant_id,
                year,
                month,
                exc,
            )
            return SendTestClientReportResponse(
                success=False,
                message=(
                    "Could not generate the preview report. Please try again."
                ),
                client_mutation_id=input.client_mutation_id,
            )

        if tenant_name is None:
            return SendTestClientReportResponse(
                success=False,
                message="Brand not found.",
                client_mutation_id=input.client_mutation_id,
            )

        return SendTestClientReportResponse(
            success=True,
            message=(
                f"Preview of the {period_label} report for {tenant_name} was "
                f"sent to {requester_email}."
            ),
            client_mutation_id=input.client_mutation_id,
        )
