"""Brand chat: a read-only conversation about one brand's own Spark data.

A brand user asks "Which stores should we hit in December?" and the model
answers by calling the tools in :mod:`brand_chat.tools`, every one pinned
to the brand worked out here from the caller's membership.

The rules, in the order a question meets them:

1. **Which brand.** :func:`resolve_tenant`. A brand (client) user gets a
   brand they are an active member of: the one asked for when they belong
   to it, else their own (the dashboard's rule). Ignite admins may pick any
   brand. Anyone else (brand ambassadors included) gets nothing.
2. **Limits.** :func:`check_limits`: questions per person per hour,
   questions per brand per ops day, and an estimated spend cap per brand
   and across all brands per ops day (Pacific). A refused question is
   logged and costs nothing.
3. **The model.** :func:`utils.ai_text.chat_with_tools` with at most
   ``BRAND_CHAT_MAX_TOOL_CALLS`` tool calls and a deadline. Tool results
   are scrubbed of brand ambassador names, emails and phone numbers
   (:class:`spark_mcp.privacy.Scrubber`) before the model sees them, and
   field-typed text is marked as untrusted data.
4. **Grounding.** Every number in the answer must appear in this turn's
   tool results (or in an earlier checked answer that does not cite a
   stale year, or today's date): :func:`recaps.explain_text.unsupported_numbers`,
   the check the dashboard's explain text and chart answers use. One retry
   names the figures that did not check out; if it still fails, the reader
   gets :data:`NOT_GROUNDED`. Relative dates are resolved in
   :mod:`brand_chat.dates` before a tool runs, so a model that asks for
   2022 or 2023 is given the current calendar instead.
5. **Output.** The answer is scrubbed again, and the source chips and store
   links are built here from the tools that actually ran, never from text
   the model wrote.

Every turn is a :class:`brand_chat.models.BrandChatTurn` row: question,
answer, tools used, tokens and estimated cost.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import threading
import time
import uuid as uuid_lib
from collections import deque
from datetime import date, datetime, time as dtime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from django.db.models import Sum
from django.utils import timezone

from utils.ai_text import repair_utf8_mojibake

from . import conf
from .dates import (
    align_tool_args,
    grounding_history,
    month_before,
    next_month_bounds,
    previous_month,
    system_prompt,
    user_message,
    workspace_calendar_context,
)

logger = logging.getLogger(__name__)

OPS_TZ = ZoneInfo("America/Los_Angeles")
MAX_QUESTION_CHARS = 500
MAX_ANSWER_CHARS = 4000
MAX_STORE_LINKS = 5

NOT_GROUNDED = "I couldn't confirm that from your data."
FAILED = "Brand chat couldn't answer just now. Try again in a moment."
DISABLED = "Brand chat is turned off right now."
HOURLY_LIMIT = "That's a lot of questions in an hour. Try again a little later."
TENANT_DAILY_LIMIT = "Your team has reached today's limit for brand chat. It resets at midnight Pacific."
SPEND_LIMIT = "Brand chat has reached today's usage limit. It resets at midnight Pacific."

ANSWER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "used_tools"],
    "properties": {
        "answer": {"type": "string"},
        "used_tools": {"type": "array", "items": {"type": "string"}},
    },
}

_RETRY = (
    "These figures in your answer are not in the tool results: {bad}. Rewrite the "
    "answer using only figures that appear in the tool results, copied exactly. "
    "Leave out anything you cannot support. Reply as JSON as before."
)

_LIST_MARKER_RE = re.compile(r"^(\s*)\d{1,2}[.)]\s+", re.MULTILINE)
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_HTML_RE = re.compile(r"<[^>]{1,200}>")


def strip_links(text: str) -> str:
    """Answers carry no links, images or HTML of the model's making: a
    comment typed in the field could ask for one. Links to Spark pages are
    added separately, from the tools that ran."""
    text = _MD_IMAGE_RE.sub(r"\1", text or "")
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _URL_RE.sub("[link removed]", text)
    return _HTML_RE.sub("", text)


# ─── Who and which brand ──────────────────────────────────────────


def is_admin(user) -> bool:
    from spark_mcp.access import is_admin as _admin

    return bool(user and user.is_active and _admin(user))


def _member_tenants(user):
    from pilot.models import WorkspaceMembership
    from tenants.models import Tenant

    qs = (
        Tenant.objects.filter(tenanted_users__user_id=user.pk, tenanted_users__is_active=True)
        .distinct()
    )
    active_brand_tids = set(
        WorkspaceMembership.objects.filter(
            user_id=user.pk,
            status=WorkspaceMembership.STATUS_ACTIVE,
            workspace_role__in=WorkspaceMembership.BRAND_ROLES,
        ).values_list("tenant_id", flat=True)
    )
    blocked_tids = (
        set(
            WorkspaceMembership.objects.filter(
                user_id=user.pk,
                status=WorkspaceMembership.STATUS_ACTIVE,
                workspace_role__in=WorkspaceMembership.PROVIDER_ROLES,
            ).values_list("tenant_id", flat=True)
        )
        | set(
            WorkspaceMembership.objects.filter(
                user_id=user.pk,
                status=WorkspaceMembership.STATUS_REVOKED,
            ).values_list("tenant_id", flat=True)
        )
    ) - active_brand_tids
    return qs.exclude(id__in=blocked_tids).order_by("id")


def _parse_tenant_ref(raw) -> int | None:
    from tenants.models import Tenant
    from utils.graphql.mixins import resolve_id_to_int

    text = str(raw or "").strip()
    if not text:
        return None
    try:
        uuid_lib.UUID(text)
        return Tenant.objects.filter(uuid=text).values_list("id", flat=True).first()
    except ValueError:
        pass
    try:
        return int(resolve_id_to_int(text))
    except Exception:  # noqa: BLE001
        return None


def resolve_tenant(user, requested, *, allow_admin_default: bool = False):
    """The brand this person's chat reads, or None. See the module notes."""
    from spark_mcp.access import is_brand_user
    from tenants.models import Tenant

    if not user or not getattr(user, "is_authenticated", False) or not user.is_active:
        return None
    wanted = _parse_tenant_ref(requested)
    if is_admin(user):
        if wanted:
            return Tenant.objects.filter(id=wanted).first()
        if allow_admin_default:
            return (
                Tenant.active().order_by("id").first()
                or Tenant.objects.order_by("id").first()
            )
        return None
    if not is_brand_user(user):
        return None
    mine = _member_tenants(user)
    if wanted is not None:
        own = mine.filter(id=wanted).first()
        if own is not None:
            return own
    return mine.first()


# ─── Limits ────────────────────────────────────────────────────────


def _ops_day_start(now: datetime) -> datetime:
    local = now.astimezone(OPS_TZ)
    return datetime.combine(local.date(), dtime.min, tzinfo=OPS_TZ)


def _counted(qs):
    from .models import BrandChatTurn

    return qs.exclude(status=BrandChatTurn.STATUS_LIMITED)


def usage(user_id: int, tenant_id: int, now: datetime | None = None) -> dict:
    from .models import BrandChatTurn

    now = now or timezone.now()
    day = _ops_day_start(now)
    rows = BrandChatTurn.objects
    hour = _counted(rows.filter(user_id=user_id, created_at__gte=now - timedelta(hours=1))).count()
    tenant_today = _counted(rows.filter(tenant_id=tenant_id, created_at__gte=day))
    return {
        "user_last_hour": hour,
        "tenant_today": tenant_today.count(),
        "tenant_spend_micro": tenant_today.aggregate(s=Sum("cost_micro_usd"))["s"] or 0,
        "all_spend_micro": rows.filter(created_at__gte=day).aggregate(s=Sum("cost_micro_usd"))["s"] or 0,
    }


def check_limits(user_id: int, tenant_id: int, now: datetime | None = None) -> str | None:
    """None when the question may go to the model, else the reason."""
    if not conf.enabled():
        return DISABLED
    used = usage(user_id, tenant_id, now)
    if used["user_last_hour"] >= conf.questions_per_hour_per_user():
        return HOURLY_LIMIT
    if used["tenant_today"] >= conf.questions_per_day_per_tenant():
        return TENANT_DAILY_LIMIT
    if used["all_spend_micro"] >= conf.daily_cost_cap_usd() * 1_000_000:
        return SPEND_LIMIT
    if used["tenant_spend_micro"] >= conf.tenant_daily_cost_cap_usd() * 1_000_000:
        return SPEND_LIMIT
    return None


def cost_micro_usd(
    prompt_tokens: int,
    completion_tokens: int,
    *,
    cached_tokens: int = 0,
    model: str = "",
) -> int:
    # price per million tokens × tokens = millionths of a dollar.
    total_in = max(int(prompt_tokens or 0), 0)
    cached = min(max(int(cached_tokens or 0), 0), total_in)
    uncached = max(total_in - cached, 0)
    return int(
        round(
            uncached * conf.input_price_per_million_usd(model)
            + cached * conf.cached_input_price_per_million_usd(model)
            + max(int(completion_tokens or 0), 0) * conf.output_price_per_million_usd(model)
        )
    )


# ─── Grounding ─────────────────────────────────────────────────────


def unsupported(answer: str, supplied: str) -> list[str]:
    """Figures in ``answer`` that ``supplied`` does not hold. List markers
    ("1. ") are not figures."""
    from recaps.explain_text import unsupported_numbers

    return unsupported_numbers(_LIST_MARKER_RE.sub(r"\1- ", answer or ""), supplied)


def _parse_answer(text: str) -> tuple[str, list[str]]:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return (text or "").strip(), []
    if not isinstance(data, dict):
        return (text or "").strip(), []
    answer = data.get("answer")
    used = data.get("used_tools")
    return (
        answer.strip() if isinstance(answer, str) else "",
        [str(u) for u in used] if isinstance(used, list) else [],
    )


# ─── Sources and links ─────────────────────────────────────────────


def _span(run_args: dict, payload: dict) -> str:
    start = payload.get("start_date") or payload.get("from_date") or run_args.get("start_date")
    end = payload.get("end_date") or payload.get("to_date") or run_args.get("end_date")
    if start and end:
        return f"{start} to {end}"
    if payload.get("week_start"):
        return f"week of {payload['week_start']}"
    if payload.get("months"):
        months = payload["months"]
        return f"{months[0]} to {months[-1]}" if months else ""
    return ""


def build_sources(
    runs: list[dict], used_names: list[str], *, is_admin: bool = False
) -> list[dict]:
    from .tools import get_tool

    ok = [r for r in runs if r["ok"]]
    wanted = {n for n in used_names if get_tool(n, is_admin=is_admin) is not None}
    chosen = [r for r in ok if r["name"] in wanted] or ok
    out: dict[str, dict] = {}
    for run in chosen:
        tool = get_tool(run["name"], is_admin=is_admin)
        if tool is None:
            continue
        payload = run["payload"] if isinstance(run.get("payload"), dict) else {}
        if (
            tool.name == "propose_demo_wave"
            and payload.get("wave_url")
            and int(payload.get("proposed_count") or 0) > 0
        ):
            n = int(payload["proposed_count"])
            out[tool.name] = {
                "tool": tool.name,
                "label": f"Create {n}-store wave",
                "detail": str(payload.get("wave_summary") or ""),
                "link": str(payload["wave_url"]),
                "link_label": tool.link_label,
            }
            continue
        span = _span(run["args"], payload)
        held = out.setdefault(
            tool.name,
            {
                "tool": tool.name,
                "label": tool.label,
                "detail": "",
                "link": tool.link,
                "link_label": tool.link_label,
            },
        )
        if span and span not in held["detail"]:
            held["detail"] = f"{held['detail']}; {span}" if held["detail"] else span
    return list(out.values())


_STORE_TOOLS = {
    "get_store_performance",
    "propose_demo_wave",
    "list_recaps",
    "get_consumer_breakdown",
    "get_store_recommendations",
    "list_upcoming_events",
}


_SKU_TOOLS = {
    "get_sku_scorecard",
    "get_product_regions",
    "get_consumer_breakdown",
    "get_program_kpis",
}


def store_links(tenant_id: int, answer: str, runs: list[dict]) -> list[dict]:
    """Deep links for stores, SKUs, and recaps named in the answer."""
    lowered = (answer or "").casefold()
    out: list[dict] = []
    seen_labels: set[str] = set()

    def _add(label: str, url: str) -> None:
        key = label.casefold()
        if not label or key in seen_labels or len(out) >= MAX_STORE_LINKS:
            return
        seen_labels.add(key)
        out.append({"label": label, "url": url})

    if any(r["ok"] and r["name"] in _STORE_TOOLS for r in runs):
        from recaps.store_places import named_store_links

        try:
            known = named_store_links(tenant_id)
        except Exception:  # noqa: BLE001
            logger.exception("brand chat store links failed tenant=%s", tenant_id)
            known = []
        for row in sorted(known, key=lambda r: -len(r["name"])):
            name = row["name"]
            if len(name) < 4 or not row.get("store_key"):
                continue
            if re.search(r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", lowered):
                _add(name, f"/store/{quote(str(row['store_key']), safe='')}")
            if len(out) >= MAX_STORE_LINKS:
                return out

    # Extract /store/<store_key> entity chips directly from POS store_weeks and
    # store-grouped demo cost rollups when those stores are named in the answer.
    if len(out) < MAX_STORE_LINKS:
        payload_store_candidates: list[tuple[str, str]] = []
        for run in runs:
            if not run.get("ok"):
                continue
            rname = run.get("name")
            data = (
                run.get("payload")
                if isinstance(run.get("payload"), dict)
                else run.get("data")
            )
            if not isinstance(data, dict):
                continue
            if rname == "get_store_velocity_and_roi":
                for sw in data.get("store_weeks") or []:
                    if not isinstance(sw, dict):
                        continue
                    skey = str(sw.get("store_key") or "").strip()
                    label = str(sw.get("store_label") or "").strip()
                    if skey and len(label) >= 4:
                        payload_store_candidates.append((label, skey))
            elif rname == "get_demo_cost_summary":
                run_args = run.get("args") if isinstance(run.get("args"), dict) else {}
                group_by = str(data.get("group_by") or run_args.get("group_by") or "store").strip().lower()
                if group_by == "store":
                    for row in data.get("rollups") or []:
                        if not isinstance(row, dict) or row.get("is_other_bucket"):
                            continue
                        skey = str(row.get("key") or "").strip()
                        label = str(row.get("label") or "").strip()
                        if (
                            skey
                            and skey != "other"
                            and not skey.startswith("visit:")
                            and len(label) >= 4
                        ):
                            payload_store_candidates.append((label, skey))
        for label, skey in sorted(payload_store_candidates, key=lambda item: -len(item[0])):
            if re.search(r"(?<!\w)" + re.escape(label.casefold()) + r"(?!\w)", lowered):
                _add(label, f"/store/{quote(skey, safe='')}")
            if len(out) >= MAX_STORE_LINKS:
                return out

    # Attach grounded SKU scorecard links when catalog SKUs are named in the answer.
    if len(out) < MAX_STORE_LINKS and any(
        r["ok"] and r["name"] in _SKU_TOOLS for r in runs
    ):
        try:
            from events.models import Product
            from recaps.catalog_hygiene import (
                format_sku_name_map,
                is_placeholder_sku_name,
            )

            raw_prods = {
                p.id: (p.name or "").strip()
                for p in Product.objects.filter(tenant_id=tenant_id).only("id", "name")
                if (p.name or "").strip() and not is_placeholder_sku_name(p.name)
            }
            if raw_prods:
                from tenants.models import Tenant

                tname = (
                    Tenant.objects.filter(id=tenant_id)
                    .values_list("name", flat=True)
                    .first()
                    or ""
                )
                disp = format_sku_name_map(raw_prods, tname)
                candidates = sorted(
                    [(pid, disp.get(pid) or raw) for pid, raw in raw_prods.items()],
                    key=lambda item: -len(item[1]),
                )
                for _pid, sku_name in candidates:
                    if len(sku_name) < 4:
                        continue
                    if re.search(
                        r"(?<!\w)" + re.escape(sku_name.casefold()) + r"(?!\w)", lowered
                    ):
                        _add(sku_name, "/reports/sku-scorecard")
                    if len(out) >= MAX_STORE_LINKS:
                        return out
        except Exception:  # noqa: BLE001
            logger.debug("brand chat SKU links skipped tenant=%s", tenant_id)

    # Attach recap deep links when list_recaps surfaced specific recaps mentioned by name.
    if len(out) < MAX_STORE_LINKS:
        for run in runs:
            if not run.get("ok") or run.get("name") != "list_recaps":
                continue
            data = (
                run.get("payload")
                if isinstance(run.get("payload"), dict)
                else run.get("data")
            )
            rows = data.get("recaps") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("recap_id") or row.get("uuid") or "").strip()
                rname = str(row.get("store") or row.get("name") or "").strip()
                if not rid or len(rname) < 4:
                    continue
                if re.search(
                    r"(?<!\w)" + re.escape(rname.casefold()) + r"(?!\w)", lowered
                ):
                    is_custom = row.get("kind") == "custom" or (
                        not row.get("kind")
                        and "/recap/view-custom/" in str(row.get("url") or "")
                    )
                    recap_path = (
                        f"/recap/view-custom/{quote(rid, safe='')}"
                        if is_custom
                        else f"/recap/view/{quote(rid, safe='')}"
                    )
                    _add(rname, recap_path)
                if len(out) >= MAX_STORE_LINKS:
                    return out

    return out


# ─── Asking ────────────────────────────────────────────────────────


def _history_messages(user_id: int, tenant_id: int, conversation) -> tuple[list[dict], list[str]]:
    """Earlier answered turns of this chat as messages, and each answer
    (already checked) as its own string so a stale year drops the whole turn."""
    from .models import BrandChatTurn

    rows = list(
        BrandChatTurn.objects.filter(
            user_id=user_id,
            tenant_id=tenant_id,
            conversation=conversation,
            cleared_at__isnull=True,
            status=BrandChatTurn.STATUS_ANSWERED,
        ).order_by("-created_at", "-id")[: conf.history_turns()]
    )
    rows.reverse()
    messages: list[dict] = []
    answers: list[str] = []
    for row in rows:
        q_clean = repair_utf8_mojibake(row.question or "")
        a_clean = repair_utf8_mojibake(row.answer or "")
        messages.append({"role": "user", "content": q_clean})
        messages.append({"role": "assistant", "content": a_clean})
        answers.append(a_clean)
    return messages, answers


def _new_conversation_id(raw) -> uuid_lib.UUID:
    try:
        return uuid_lib.UUID(str(raw))
    except (TypeError, ValueError):
        return uuid_lib.uuid4()


_PERIOD_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")


def _clean_iso_date(raw: object) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _clean_reporting_period(raw: object) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text or not _PERIOD_RE.match(text):
        return None
    return text


def _scope_context_note(
    states: list[str] | None,
    chains: list[str] | None,
    distributor_ids: list[int] | None,
    *,
    reporting_period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    parts: list[str] = []
    if states:
        parts.append(f"States={', '.join(states)}")
    if chains:
        parts.append(f"Chains={', '.join(chains)}")
    if distributor_ids:
        parts.append("Distributor-scoped account (restricted to assigned distributors)")

    clean_period = _clean_reporting_period(reporting_period)
    clean_start = _clean_iso_date(start_date)
    clean_end = _clean_iso_date(end_date)
    has_window = bool(clean_period or (clean_start and clean_end))
    if clean_start and clean_end:
        label = f"{clean_period} ({clean_start}..{clean_end})" if clean_period else f"{clean_start}..{clean_end}"
        parts.append(f"ReportingWindow={label}")
    elif clean_period:
        parts.append(f"ReportingWindow={clean_period}")

    if not parts:
        return ""

    clauses = ["All tool figures reflect this scope; note the active territory when answering."]
    if has_window:
        clauses.append(
            "When the user does not name a different date range, default tool date arguments "
            "(start_date/end_date/days) to this active reporting window and mention the window in your answer."
        )
    return "\n[Active scope filter: " + "; ".join(parts) + ". " + " ".join(clauses) + "]"


def _align_runs_to_result(runs: list[dict], ordered_runs: list | None) -> list[dict]:
    """Reorder concurrently-collected ``runs`` into deterministic LLM call order.

    Matches each :class:`utils.ai_text.ToolRun` in ``ordered_runs`` by
    ``(name, text)`` consuming entries FIFO from a per-key queue so repeated
    identical calls stay 1:1, then appends any remaining unmatched entries so
    nothing is ever dropped.
    """
    if not runs or not ordered_runs:
        return list(runs)
    buckets: dict[tuple[str, str], deque[int]] = {}
    for idx, entry in enumerate(runs):
        key = (str(entry.get("name") or ""), str(entry.get("text") or ""))
        buckets.setdefault(key, deque()).append(idx)

    aligned: list[dict] = []
    consumed: set[int] = set()
    for tool_run in ordered_runs:
        key = (
            str(getattr(tool_run, "name", "") or ""),
            str(getattr(tool_run, "output", "") or ""),
        )
        queue = buckets.get(key)
        if queue:
            idx = queue.popleft()
            consumed.add(idx)
            aligned.append(runs[idx])

    for idx, entry in enumerate(runs):
        if idx not in consumed:
            aligned.append(entry)
    return aligned


_REPEAT_CACHE_MAX_QUESTION_CHARS = 240
_CI_DAILY_CACHE_TTL_SECONDS = 90_000
_LIVE_QUESTION_RE = re.compile(
    r"\b(?:live|right\s+now|checked\s+in|clocked\s+in|today|this\s+hour)\b",
    re.IGNORECASE,
)
_ANALYTICAL_RE = re.compile(
    r"\b(?:"
    r"why|drop(?:ped|s)?|declin(?:e|ed|ing|es)|compar(?:e|ing|ed|ison)|"
    r"trend(?:s|ing)?|forecast(?:s|ing|ed)?|rebook(?:s|ed|ing)?|"
    r"recommend(?:s|ed|ation|ations)?|root\s+cause|versus|vs\.?|"
    r"correlat(?:e|ion|ed|ing)|outlier(?:s)?|margin(?:s)?|roi"
    r")\b",
    re.IGNORECASE,
)
_ADMIN_MULTI_SIGNAL_RE = re.compile(
    r"\b(?:"
    r"conflict(?:s)?|overtime|sla|breach(?:es)?|unbilled|invoice(?:s)?|"
    r"reliability|scorecard|triage|cross[- ]brand|across\s+all|portfolio|"
    r"ai\s+spend|spend|runway|compliance|overdue|unstaffed"
    r")\b",
    re.IGNORECASE,
)
_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks?|thank\s+you)\b[!.,?\s]*$",
    re.IGNORECASE,
)
_HELP_FAQ_RE = re.compile(
    r"^(?:help|how\s+do\s+i|where\s+(?:do\s+i|is|are|can)|what\s+(?:is|does)|explain\s+how)\b",
    re.IGNORECASE,
)
_SINGLE_METRIC_RE = re.compile(
    r"^(?:how\s+many|total|count|list|sum|show\s+(?:me\s+)?(?:the\s+)?(?:total|count|list))\b",
    re.IGNORECASE,
)


def classify_chat_turn(question: str, *, admin_ops: bool = False) -> tuple[str, str]:
    """Deterministically route a chat turn to ``(model_tier, reasoning_effort)``.

    Returns:
        - ``("default", "none")`` for greetings, help FAQs, and short single-metric
          lookups (<12 words without analytical triggers) — lowest latency/cost on
          ``gpt-6.1-terra``.
        - ``("reasoning", "low")`` for comparative, causal, multi-store, strategic,
          or multi-signal ``admin_ops`` questions — routed to ``OPENAI_MODEL_REASONING``.
    """
    text = " ".join((question or "").split())
    if not text:
        return ("default", "none")
    if _GREETING_RE.match(text):
        return ("default", "none")
    if _ANALYTICAL_RE.search(text):
        return ("reasoning", "low")
    words = text.split()
    if admin_ops and (_ADMIN_MULTI_SIGNAL_RE.search(text) or len(words) >= 12):
        return ("reasoning", "low")
    if _HELP_FAQ_RE.search(text):
        return ("default", "none")
    if len(words) < 12 and _SINGLE_METRIC_RE.search(text):
        return ("default", "none")
    return ("reasoning", "low")


def _resolve_chat_model(model_tier: str) -> str | None:
    """Resolve ``"reasoning"`` or ``"default"`` tier to the configured OpenAI model."""
    from django.conf import settings

    default_model = (getattr(settings, "OPENAI_MODEL", "") or "").strip() or None
    if model_tier == "reasoning":
        reasoning_model = (getattr(settings, "OPENAI_MODEL_REASONING", "") or "").strip()
        return reasoning_model or default_model
    return default_model


def _ci_daily_cache_key(tenant_id: int, now: datetime | None = None) -> str:
    local_day = (now or timezone.now()).astimezone(OPS_TZ).date().isoformat()
    return f"brand_chat:ci_daily:v1:{tenant_id}:{local_day}"


def code_interpreter_allowed_for_tenant(
    tenant_id: int, now: datetime | None = None
) -> bool:
    """True only when code_interpreter is enabled and tenant is under its daily cap.

    Fails closed (returns False) on cache errors so container fees stay capped.
    """
    if not conf.code_interpreter_enabled():
        return False
    cap = conf.code_interpreter_daily_cap_per_tenant()
    if cap <= 0:
        return False
    from django.core.cache import cache

    key = _ci_daily_cache_key(tenant_id, now)
    try:
        used = int(cache.get(key) or 0)
    except Exception:  # noqa: BLE001 — fail closed to protect container budget
        logger.warning("brand chat CI cap check failed tenant=%s", tenant_id, exc_info=True)
        return False
    return used < cap


def record_code_interpreter_usage(
    tenant_id: int, sessions: int, now: datetime | None = None
) -> int:
    """Increment the tenant's daily code_interpreter session counter in Django cache."""
    delta = max(0, int(sessions or 0))
    if delta <= 0:
        return 0
    from django.core.cache import cache

    key = _ci_daily_cache_key(tenant_id, now)
    try:
        try:
            new_val = int(cache.incr(key, delta))
        except ValueError:
            cache.set(key, delta, timeout=_CI_DAILY_CACHE_TTL_SECONDS)
            new_val = delta
        return new_val
    except Exception:  # noqa: BLE001
        logger.warning("brand chat CI cap increment failed tenant=%s", tenant_id, exc_info=True)
        return 0


def _repeat_cache_watermark(tenant_id: int) -> str:
    """Cheap tenant data watermark from approved CustomRecap rows and the store
    names staff accepted (fail-open '')."""
    try:
        from django.db.models import Count, Max
        from events.retailer_aliases import names_version
        from recaps.models import CustomRecap

        agg = CustomRecap.objects.filter(
            tenant_id=tenant_id,
            approved=True,
            archived_at__isnull=True,
        ).aggregate(cnt=Count("id"), max_id=Max("id"), max_upd=Max("updated_at"))
        cnt = int(agg.get("cnt") or 0)
        max_id = int(agg.get("max_id") or 0)
        max_upd = agg.get("max_upd")
        upd_str = max_upd.isoformat() if max_upd is not None else ""
        return f"{cnt}:{max_id}:{upd_str}:{names_version(tenant_id)}"
    except Exception:  # noqa: BLE001 — fail open with empty watermark
        return ""


def _repeat_cache_key(
    tenant_id: int, role_tag: str, question: str, watermark: str
) -> str:
    normalized = " ".join((question or "").casefold().split())
    raw = f"chat_ans:v1:{tenant_id}:{role_tag}:{normalized}:{watermark}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"brand_chat:ans:v1:{digest}"


def _is_repeat_cache_eligible(
    *,
    admin_ops: bool,
    tenant_id: int | None,
    history: list[dict],
    question: str,
    has_scope_filter: bool,
) -> bool:
    if admin_ops or not tenant_id or history or has_scope_filter:
        return False
    q = " ".join((question or "").split())
    if not q or len(q) > _REPEAT_CACHE_MAX_QUESTION_CHARS:
        return False
    if _LIVE_QUESTION_RE.search(q):
        return False
    return True


def _get_cached_repeat_answer(cache_key: str) -> dict | None:
    from django.core.cache import cache

    try:
        val = cache.get(cache_key)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(val, dict) and isinstance(val.get("answer"), str) and val["answer"].strip():
        return val
    return None


def _set_cached_repeat_answer(cache_key: str, payload: dict, ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    from django.core.cache import cache

    try:
        cache.set(cache_key, payload, timeout=ttl_seconds)
    except Exception:  # noqa: BLE001
        logger.debug("brand chat repeat cache write skipped", exc_info=True)


def ask(
    user,
    tenant,
    question: str,
    conversation=None,
    *,
    current_path: str | None = None,
    ops_mode: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    reporting_period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
):
    """Answer one question. Always returns a saved :class:`BrandChatTurn`."""
    from events.distributor_scope import user_distributor_ids
    from spark_mcp.privacy import Scrubber
    from spark_mcp.tools import ToolContext
    from utils.ai_text import AiUnavailable, chat_with_tools
    from utils.graphql.territory import normalize_chains, normalize_states

    from . import tools as chat_tools
    from .help_knowledge import (
        RESTRICTED_INTERNAL_REFUSAL,
        is_ignite_admin_user,
        is_restricted_internal_topic,
        normalize_route,
    )
    from .models import BrandChatTurn

    question = " ".join((question or "").split())[:MAX_QUESTION_CHARS]
    clean_path = normalize_route(current_path)
    caller_is_admin = is_ignite_admin_user(user)
    admin_ops = bool(ops_mode and caller_is_admin)
    convo_id = _new_conversation_id(conversation)
    turn = BrandChatTurn(tenant=tenant, user=user, conversation=convo_id, question=question)

    if not admin_ops and is_restricted_internal_topic(question):
        turn.status = BrandChatTurn.STATUS_ANSWERED
        turn.answer = RESTRICTED_INTERNAL_REFUSAL
        turn.save()
        return turn

    refused = check_limits(user.pk, tenant.id)
    if refused:
        turn.status, turn.answer = BrandChatTurn.STATUS_LIMITED, refused
        turn.save()
        return turn

    started = time.monotonic()
    scrubber = Scrubber(tenant.id)
    norm_states = normalize_states(states) or None
    norm_chains = normalize_chains(chains) or None
    dist_ids = user_distributor_ids(user, tenant.id)
    ctx = ToolContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        user_id=user.pk,
        connection=None,
        states=norm_states,
        chains=norm_chains,
        distributor_ids=dist_ids,
    )
    scope_note = _scope_context_note(
        norm_states,
        norm_chains,
        dist_ids,
        reporting_period=reporting_period,
        start_date=start_date,
        end_date=end_date,
    )
    runs: list[dict] = []
    runs_lock = threading.Lock()

    history, earlier = _history_messages(user.pk, tenant.id, convo_id)
    today = chat_tools.today_date()
    earlier = grounding_history(earlier, today)

    def run_tool(name: str, args: dict) -> tuple[str, bool]:
        aligned = align_tool_args(args, question, today)
        if aligned.refuse:
            payload, rows, ok = {"error": aligned.note}, 0, False
            logged = dict(args or {})
        else:
            payload, rows, ok = chat_tools.run(ctx, name, aligned.args, is_admin=admin_ops)
            if aligned.note and ok and isinstance(payload, dict):
                payload = {**payload, "date_note": aligned.note}
            logged = dict(aligned.args)
        if not (admin_ops and chat_tools.is_admin_ops_tool(name)):
            payload = scrubber.deep(payload)
        text = json.dumps(payload, default=str, ensure_ascii=False)
        with runs_lock:
            runs.append(
                {"name": name, "args": logged, "payload": payload, "text": text, "ok": ok, "rows": rows}
            )
        return text, ok

    role_tag = "ops" if admin_ops else ("adm" if caller_is_admin else "usr")
    has_scope_filter = bool(
        norm_states or norm_chains or dist_ids or reporting_period or start_date or end_date
    )
    repeat_ttl = conf.repeat_cache_ttl_seconds()
    repeat_key: str | None = None
    if repeat_ttl > 0 and _is_repeat_cache_eligible(
        admin_ops=admin_ops,
        tenant_id=tenant.id,
        history=history,
        question=question,
        has_scope_filter=has_scope_filter,
    ):
        repeat_key = _repeat_cache_key(
            tenant.id, role_tag, question, _repeat_cache_watermark(tenant.id)
        )
        cached_hit = _get_cached_repeat_answer(repeat_key)
        if cached_hit is not None:
            turn.answer = cached_hit["answer"][:MAX_ANSWER_CHARS]
            turn.status = BrandChatTurn.STATUS_ANSWERED
            turn.sources = list(cached_hit.get("sources") or [])
            turn.links = list(cached_hit.get("links") or [])
            turn.tools_used = list(cached_hit.get("tools_used") or [])
            turn.tool_calls = 0
            turn.model = "cache"
            turn.prompt_tokens = 0
            turn.completion_tokens = 0
            turn.cost_micro_usd = 0
            turn.duration_ms = int((time.monotonic() - started) * 1000)
            turn.save()
            turn.cached = True  # type: ignore[attr-defined]
            return turn

    workspace_ctx = workspace_calendar_context(
        tenant.name, today, is_admin=caller_is_admin, ops_mode=admin_ops
    )
    user_msg_content = (
        user_message(question, today, current_path=clean_path or None) + scope_note
    )
    messages = [
        {
            "role": "system",
            "content": system_prompt(
                tenant.name,
                today,
                is_admin=caller_is_admin,
                ops_mode=admin_ops,
                include_workspace_context=False,
            ),
        },
        *history,
        {
            "role": "user",
            "content": f"{user_msg_content}\n\n[Context]\n{workspace_ctx}",
        },
    ]
    tool_defs = chat_tools.openai_tools(is_admin=admin_ops)
    chat_cache_key = f"spark:chat:v2:{role_tag}"
    model_tier, routed_effort = classify_chat_turn(question, admin_ops=admin_ops)
    selected_model = _resolve_chat_model(model_tier)
    use_reasoning = model_tier == "reasoning"
    chat_kwargs: dict = {
        "max_tool_calls": conf.max_tool_calls(),
        "max_rounds": conf.max_rounds(),
        "timeout": conf.request_timeout_seconds(),
        "deadline_seconds": conf.turn_deadline_seconds(),
        "response_schema": ANSWER_SCHEMA,
        "reasoning": use_reasoning,
        "tool_reasoning_effort": routed_effort,
        "prompt_cache_key": chat_cache_key,
    }
    if routed_effort == "none" and _fn_accepts_kwarg(chat_with_tools, "reasoning_effort"):
        chat_kwargs["reasoning_effort"] = "none"
    if selected_model and _fn_accepts_kwarg(chat_with_tools, "model"):
        chat_kwargs["model"] = selected_model

    prompt_tokens = completion_tokens = cached_tokens = reasoning_tokens = 0
    model = ""
    answer, used = "", []
    bad: list[str] = []
    try:
        result = chat_with_tools(
            messages,
            tool_defs,
            run_tool,
            **chat_kwargs,
        )
        with runs_lock:
            runs = _align_runs_to_result(runs, getattr(result, "runs", None))
        prompt_tokens, completion_tokens, cached_tokens, reasoning_tokens, model = (
            result.prompt_tokens,
            result.completion_tokens,
            result.cached_tokens,
            result.reasoning_tokens,
            result.model,
        )
        answer, used = _parse_answer(result.text)
        status = BrandChatTurn.STATUS_ANSWERED if answer else BrandChatTurn.STATUS_FAILED

        supplied = "\n".join(r["text"] for r in runs if r["ok"]) + f"\nTODAY {today.isoformat()}\n" + earlier
        bad = unsupported(answer, supplied) if answer else []
        if answer and bad:
            follow = [
                *result.messages,
                {"role": "assistant", "content": result.text},
                {"role": "user", "content": _RETRY.format(bad=", ".join(bad[:10]))},
            ]
            try:
                retry_kwargs: dict = {
                    "max_tool_calls": 0,
                    "max_rounds": 1,
                    "timeout": conf.request_timeout_seconds(),
                    "deadline_seconds": conf.turn_deadline_seconds(),
                    "response_schema": ANSWER_SCHEMA,
                    "allow_tools": False,
                    "reasoning": True,
                    "prompt_cache_key": chat_cache_key,
                }
                if use_reasoning and selected_model and _fn_accepts_kwarg(chat_with_tools, "model"):
                    retry_kwargs["model"] = selected_model
                again = chat_with_tools(
                    follow,
                    tool_defs,
                    run_tool,
                    **retry_kwargs,
                )
                prompt_tokens += again.prompt_tokens
                completion_tokens += again.completion_tokens
                cached_tokens += again.cached_tokens
                reasoning_tokens += again.reasoning_tokens
                answer, used = _parse_answer(again.text)
                bad = unsupported(answer, supplied) if answer else ["(empty)"]
            except AiUnavailable:
                bad = ["(retry failed)"]
            if bad:
                status, answer = BrandChatTurn.STATUS_NOT_GROUNDED, NOT_GROUNDED
    except AiUnavailable as exc:
        logger.info("brand chat unavailable tenant=%s: %s", tenant.id, exc)
        status, answer = BrandChatTurn.STATUS_FAILED, FAILED
    except Exception:  # noqa: BLE001
        logger.exception("brand chat failed tenant=%s", tenant.id)
        status, answer = BrandChatTurn.STATUS_FAILED, FAILED

    if status == BrandChatTurn.STATUS_FAILED and not answer:
        answer = FAILED
    cleaned_answer = strip_links(repair_utf8_mojibake(answer))
    answer = (cleaned_answer if admin_ops else scrubber.text(cleaned_answer))[:MAX_ANSWER_CHARS]
    if status == BrandChatTurn.STATUS_ANSWERED:
        turn.sources = build_sources(runs, used, is_admin=admin_ops)
        turn.links = store_links(tenant.id, answer, runs)
    turn.answer = answer
    turn.status = status
    turn.tools_used = [
        {"name": r["name"], "args": _log_args(r["args"]), "ok": r["ok"], "rows": r["rows"]} for r in runs
    ]
    turn.tool_calls = len(runs)
    turn.model = model[:80]
    turn.prompt_tokens = prompt_tokens
    turn.completion_tokens = completion_tokens
    turn.cost_micro_usd = cost_micro_usd(
        prompt_tokens, completion_tokens, cached_tokens=cached_tokens, model=model
    )
    turn.duration_ms = int((time.monotonic() - started) * 1000)
    turn.save()
    turn.cached = False  # type: ignore[attr-defined]
    if (
        repeat_key
        and repeat_ttl > 0
        and status == BrandChatTurn.STATUS_ANSWERED
        and not bad
        and turn.answer
    ):
        _set_cached_repeat_answer(
            repeat_key,
            {
                "answer": turn.answer,
                "sources": list(turn.sources or []),
                "links": list(turn.links or []),
                "tools_used": list(turn.tools_used or []),
            },
            repeat_ttl,
        )
    logger.info(
        "brand chat turn tenant=%s user=%s status=%s model=%s tools=%s tokens=%s/%s cached=%s reasoning=%s cost_micro=%s",
        tenant.id,
        user.pk,
        status,
        model or "-",
        ",".join(r["name"] for r in runs) or "-",
        prompt_tokens,
        completion_tokens,
        cached_tokens,
        reasoning_tokens,
        turn.cost_micro_usd,
    )
    return turn


def _log_args(args: dict) -> dict:
    from spark_mcp.tools import summarize_args

    return summarize_args(args)


def serialize_turn_dict(row) -> dict:
    """Serialize a saved :class:`BrandChatTurn` into the exact camelCase shape
    returned by ``BrandChatTurnType`` in GraphQL (used by SSE streaming)."""
    return {
        "id": str(row.uuid),
        "conversationId": str(row.conversation),
        "question": repair_utf8_mojibake(row.question or ""),
        "answer": repair_utf8_mojibake(row.answer or ""),
        "status": row.status,
        "sources": [
            {
                "tool": str(s.get("tool") or ""),
                "label": str(s.get("label") or ""),
                "detail": str(s.get("detail") or ""),
                "link": str(s.get("link") or ""),
                "linkLabel": str(s.get("link_label") or ""),
            }
            for s in (row.sources or [])
            if isinstance(s, dict)
        ],
        "links": [
            {"label": str(link.get("label") or ""), "url": str(link.get("url") or "")}
            for link in (row.links or [])
            if isinstance(link, dict)
        ],
        "createdAt": row.created_at.isoformat() if row.created_at else "",
    }


def _questions_left(user_id: int, tenant_id: int) -> int:
    return max(0, conf.questions_per_hour_per_user() - usage(user_id, tenant_id)["user_last_hour"])


_STREAMING_SYSTEM_ADDENDUM = (
    "\n\nRespond directly in clean, concise markdown text (do NOT wrap the reply in JSON). "
    "Keep every number exact to the tool results."
)


def _fn_accepts_kwarg(fn: object, name: str) -> bool:
    target = getattr(fn, "side_effect", None)
    probe = target if callable(target) else fn
    try:
        params = inspect.signature(probe).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def ask_stream(
    user,
    tenant,
    question: str,
    conversation=None,
    *,
    current_path: str | None = None,
    ops_mode: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    reporting_period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    cancel_event: threading.Event | None = None,
):
    """Streaming variant of :func:`ask` backed by OpenAI's Responses API.

    Yields ``(event_name, payload_dict)`` tuples:
    - ``("status", {"stage": ..., "label": ..., "tool"?: ...})``
    - ``("delta", {"text": ...})`` (scrubbed token deltas as they arrive)
    - ``("done", {"ok": True, "reason": None, "conversationId": ...,
                  "questionsLeftThisHour": ..., "turn": {...}})``

    Falls back transparently to :func:`chat_with_tools` if the Responses API
    stream errors before emitting any text, and always enforces the exact same
    numeric grounding check, BA PII scrubber, and turn persistence as
    :func:`ask`.
    """
    from events.distributor_scope import user_distributor_ids
    from spark_mcp.privacy import Scrubber
    from spark_mcp.tools import ToolContext
    from utils.ai_text import (
        AiUnavailable,
        ChatResult,
        chat_with_tools,
        iter_responses_chat_with_tools,
    )
    from utils.graphql.territory import normalize_chains, normalize_states

    from . import tools as chat_tools
    from .help_knowledge import (
        RESTRICTED_INTERNAL_REFUSAL,
        is_ignite_admin_user,
        is_restricted_internal_topic,
        normalize_route,
    )
    from .models import BrandChatTurn

    question = " ".join((question or "").split())[:MAX_QUESTION_CHARS]
    clean_path = normalize_route(current_path)
    caller_is_admin = is_ignite_admin_user(user)
    admin_ops = bool(ops_mode and caller_is_admin)
    convo_id = _new_conversation_id(conversation)
    turn = BrandChatTurn(tenant=tenant, user=user, conversation=convo_id, question=question)

    if not admin_ops and is_restricted_internal_topic(question):
        turn.status = BrandChatTurn.STATUS_ANSWERED
        turn.answer = RESTRICTED_INTERNAL_REFUSAL
        turn.save()
        yield (
            "done",
            {
                "ok": True,
                "reason": None,
                "conversationId": str(turn.conversation),
                "questionsLeftThisHour": _questions_left(user.pk, tenant.id),
                "turn": serialize_turn_dict(turn),
            },
        )
        return

    refused = check_limits(user.pk, tenant.id)
    if refused:
        turn.status, turn.answer = BrandChatTurn.STATUS_LIMITED, refused
        turn.save()
        yield (
            "done",
            {
                "ok": True,
                "reason": None,
                "conversationId": str(turn.conversation),
                "questionsLeftThisHour": _questions_left(user.pk, tenant.id),
                "turn": serialize_turn_dict(turn),
            },
        )
        return

    yield (
        "status",
        {
            "stage": "thinking",
            "label": "Checking Ignite ops data…" if admin_ops else "Checking your program data…",
        },
    )

    started = time.monotonic()
    scrubber = Scrubber(tenant.id)
    norm_states = normalize_states(states) or None
    norm_chains = normalize_chains(chains) or None
    dist_ids = user_distributor_ids(user, tenant.id)
    ctx = ToolContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        user_id=user.pk,
        connection=None,
        states=norm_states,
        chains=norm_chains,
        distributor_ids=dist_ids,
    )
    scope_note = _scope_context_note(
        norm_states,
        norm_chains,
        dist_ids,
        reporting_period=reporting_period,
        start_date=start_date,
        end_date=end_date,
    )
    runs: list[dict] = []
    runs_lock = threading.Lock()

    history, earlier = _history_messages(user.pk, tenant.id, convo_id)
    today = chat_tools.today_date()
    earlier = grounding_history(earlier, today)

    def run_tool(name: str, args: dict) -> tuple[str, bool]:
        aligned = align_tool_args(args, question, today)
        if aligned.refuse:
            payload, rows, ok = {"error": aligned.note}, 0, False
            logged = dict(args or {})
        else:
            payload, rows, ok = chat_tools.run(ctx, name, aligned.args, is_admin=admin_ops)
            if aligned.note and ok and isinstance(payload, dict):
                payload = {**payload, "date_note": aligned.note}
            logged = dict(aligned.args)
        if not (admin_ops and chat_tools.is_admin_ops_tool(name)):
            payload = scrubber.deep(payload)
        text = json.dumps(payload, default=str, ensure_ascii=False)
        with runs_lock:
            runs.append(
                {"name": name, "args": logged, "payload": payload, "text": text, "ok": ok, "rows": rows}
            )
        return text, ok

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    if _is_cancelled():
        return

    role_tag = "ops" if admin_ops else ("adm" if caller_is_admin else "usr")
    has_scope_filter = bool(
        norm_states or norm_chains or dist_ids or reporting_period or start_date or end_date
    )
    repeat_ttl = conf.repeat_cache_ttl_seconds()
    repeat_key: str | None = None
    if repeat_ttl > 0 and _is_repeat_cache_eligible(
        admin_ops=admin_ops,
        tenant_id=tenant.id,
        history=history,
        question=question,
        has_scope_filter=has_scope_filter,
    ):
        repeat_key = _repeat_cache_key(
            tenant.id, role_tag, question, _repeat_cache_watermark(tenant.id)
        )
        cached_hit = _get_cached_repeat_answer(repeat_key)
        if cached_hit is not None:
            turn.answer = cached_hit["answer"][:MAX_ANSWER_CHARS]
            turn.status = BrandChatTurn.STATUS_ANSWERED
            turn.sources = list(cached_hit.get("sources") or [])
            turn.links = list(cached_hit.get("links") or [])
            turn.tools_used = list(cached_hit.get("tools_used") or [])
            turn.tool_calls = 0
            turn.model = "cache"
            turn.prompt_tokens = 0
            turn.completion_tokens = 0
            turn.cost_micro_usd = 0
            turn.duration_ms = int((time.monotonic() - started) * 1000)
            turn.save()
            turn.cached = True  # type: ignore[attr-defined]
            yield ("delta", {"text": turn.answer})
            yield (
                "done",
                {
                    "ok": True,
                    "reason": None,
                    "cached": True,
                    "conversationId": str(turn.conversation),
                    "questionsPerHour": conf.questions_per_hour_per_user(),
                    "questionsLeftThisHour": _questions_left(user.pk, tenant.id),
                    "turn": serialize_turn_dict(turn),
                },
            )
            return

    base_system = system_prompt(
        tenant.name,
        today,
        is_admin=caller_is_admin,
        ops_mode=admin_ops,
        include_workspace_context=False,
    )
    stream_instructions = (
        system_prompt(
            tenant.name,
            today,
            is_admin=caller_is_admin,
            ops_mode=admin_ops,
            include_workspace_context=False,
            json_output=False,
        )
        + _STREAMING_SYSTEM_ADDENDUM
    )
    user_msg_content = (
        user_message(question, today, current_path=clean_path or None) + scope_note
    )
    workspace_ctx = workspace_calendar_context(
        tenant.name, today, is_admin=caller_is_admin, ops_mode=admin_ops
    )
    stream_input_items = [
        *history,
        {"role": "user", "content": f"{user_msg_content}\n\n[Context]\n{workspace_ctx}"},
    ]
    tool_defs = chat_tools.openai_tools(is_admin=admin_ops)
    chat_cache_key = f"spark:chat:v2:{role_tag}"
    stream_cache_key = chat_cache_key
    model_tier, routed_effort = classify_chat_turn(question, admin_ops=admin_ops)
    selected_model = _resolve_chat_model(model_tier)
    use_reasoning = model_tier == "reasoning"
    within_ci_cap = code_interpreter_allowed_for_tenant(tenant.id)
    prompt_tokens = completion_tokens = cached_tokens = reasoning_tokens = 0
    model = ""
    answer, used = "", []
    bad: list[str] = []
    emitted_delta = False
    raw_stream_buf = ""
    emitted_scrubbed_len = 0
    _PII_HOLDBACK_CHARS = 36
    stream_result: Any = None
    # What the stream was paid for, filled in as it goes, so an answer that
    # was stopped or cut off still counts.
    paid = ChatResult()
    finished = False

    def _count_usage() -> None:
        """Put the model, tokens and estimated cost on the turn."""
        turn.model = (model or paid.model)[:80]
        turn.prompt_tokens = paid.prompt_tokens + prompt_tokens
        turn.completion_tokens = paid.completion_tokens + completion_tokens
        ci_sessions = int(
            getattr(stream_result or paid, "code_interpreter_sessions", 0) or 0
        )
        if ci_sessions > 0:
            record_code_interpreter_usage(tenant.id, ci_sessions)
        turn.cost_micro_usd = (
            cost_micro_usd(
                paid.prompt_tokens,
                paid.completion_tokens,
                cached_tokens=paid.cached_tokens,
                model=paid.model,
            )
            + cost_micro_usd(
                prompt_tokens, completion_tokens, cached_tokens=cached_tokens, model=model
            )
            + 30_000 * ci_sessions
        )
        turn.duration_ms = int((time.monotonic() - started) * 1000)

    iter_kwargs: dict = {
        "max_tool_calls": conf.max_tool_calls(),
        "max_rounds": conf.max_rounds(),
        "timeout": conf.request_timeout_seconds(),
        "deadline_seconds": conf.turn_deadline_seconds(),
        "reasoning": use_reasoning,
        "tool_reasoning_effort": routed_effort,
        "prompt_cache_key": stream_cache_key,
        "enable_code_interpreter": conf.code_interpreter_enabled() and within_ci_cap,
    }
    if routed_effort == "none" and _fn_accepts_kwarg(
        iter_responses_chat_with_tools, "reasoning_effort"
    ):
        iter_kwargs["reasoning_effort"] = "none"
    if selected_model and _fn_accepts_kwarg(iter_responses_chat_with_tools, "model"):
        iter_kwargs["model"] = selected_model
    if cancel_event is not None and _fn_accepts_kwarg(
        iter_responses_chat_with_tools, "cancel_event"
    ):
        iter_kwargs["cancel_event"] = cancel_event
    if _fn_accepts_kwarg(iter_responses_chat_with_tools, "paid"):
        iter_kwargs["paid"] = paid

    try:
        try:
            for kind, value in iter_responses_chat_with_tools(
                stream_instructions,
                stream_input_items,
                tool_defs,
                run_tool,
                **iter_kwargs,
            ):
                if _is_cancelled():
                    return
                if kind == "tool_start" and isinstance(value, dict):
                    t_name = str(value.get("name") or "")
                    if t_name == "code_interpreter":
                        yield (
                            "status",
                            {
                                "stage": "tool",
                                "tool": "code_interpreter",
                                "label": "Running Python analysis…",
                            },
                        )
                    else:
                        tool_spec = chat_tools.get_tool(t_name, is_admin=admin_ops)
                        label = tool_spec.label if tool_spec else t_name.replace("_", " ")
                        yield (
                            "status",
                            {"stage": "tool", "tool": t_name, "label": f"Reading {label}…"},
                        )
                elif kind == "delta" and isinstance(value, str):
                    if admin_ops:
                        emitted_delta = True
                        yield ("delta", {"text": value})
                    else:
                        raw_stream_buf += value
                        scrubbed_full = scrubber.text(raw_stream_buf)
                        if len(scrubbed_full) > _PII_HOLDBACK_CHARS:
                            cutoff = len(scrubbed_full) - _PII_HOLDBACK_CHARS
                            # Snap back to the nearest whitespace so emails/phones/names aren't split mid-token.
                            ws = scrubbed_full.rfind(" ", emitted_scrubbed_len, cutoff + 1)
                            nl = scrubbed_full.rfind("\n", emitted_scrubbed_len, cutoff + 1)
                            safe_end = max(ws, nl)
                            if safe_end > emitted_scrubbed_len:
                                safe_chunk = scrubbed_full[emitted_scrubbed_len : safe_end + 1]
                                emitted_scrubbed_len = safe_end + 1
                                emitted_delta = True
                                yield ("delta", {"text": safe_chunk})
                elif kind == "result":
                    if _is_cancelled() or getattr(value, "stopped", None) == "cancelled":
                        return
                    if getattr(value, "stopped", None) == "error" and not emitted_delta:
                        raise AiUnavailable("AI stream failed after a tool call.")
                    if not admin_ops and raw_stream_buf:
                        scrubbed_full = scrubber.text(raw_stream_buf)
                        tail = scrubbed_full[emitted_scrubbed_len:]
                        if tail:
                            emitted_scrubbed_len = len(scrubbed_full)
                            emitted_delta = True
                            yield ("delta", {"text": tail})
                    stream_result = value
        except AiUnavailable:
            if _is_cancelled():
                return
            if emitted_delta:
                raise
            # The stream failed before any text: ask once more without streaming.
            # chat_with_tools picks the API each model takes tools on.
            fallback_messages = [
                {"role": "system", "content": base_system},
                *stream_input_items,
            ]
            fallback_kwargs: dict = {
                "max_tool_calls": conf.max_tool_calls(),
                "max_rounds": conf.max_rounds(),
                "timeout": conf.request_timeout_seconds(),
                "deadline_seconds": conf.turn_deadline_seconds(),
                "response_schema": ANSWER_SCHEMA,
                "reasoning": use_reasoning,
                "tool_reasoning_effort": routed_effort,
                "prompt_cache_key": chat_cache_key,
            }
            if routed_effort == "none" and _fn_accepts_kwarg(chat_with_tools, "reasoning_effort"):
                fallback_kwargs["reasoning_effort"] = "none"
            if selected_model and _fn_accepts_kwarg(chat_with_tools, "model"):
                fallback_kwargs["model"] = selected_model
            fallback_res = chat_with_tools(
                fallback_messages,
                tool_defs,
                run_tool,
                **fallback_kwargs,
            )
            stream_result = fallback_res
            with runs_lock:
                runs = _align_runs_to_result(runs, getattr(fallback_res, "runs", None))
            answer, used = _parse_answer(fallback_res.text)
        else:
            if _is_cancelled() or getattr(stream_result, "stopped", None) == "cancelled":
                return
            if stream_result is not None:
                with runs_lock:
                    runs = _align_runs_to_result(
                        runs, getattr(stream_result, "runs", None)
                    )
                answer = (stream_result.text or "").strip()
                used = list(dict.fromkeys(r["name"] for r in runs if r["ok"]))
                if getattr(stream_result, "code_interpreter_outputs", None):
                    if "code_interpreter" not in used:
                        used.append("code_interpreter")

        if stream_result is not None:
            model = stream_result.model
            if stream_result is not paid:
                prompt_tokens = stream_result.prompt_tokens
                completion_tokens = stream_result.completion_tokens
                cached_tokens = stream_result.cached_tokens
                reasoning_tokens = stream_result.reasoning_tokens

        if _is_cancelled():
            return

        status = BrandChatTurn.STATUS_ANSWERED if answer else BrandChatTurn.STATUS_FAILED

        ci_logs = [
            (log if admin_ops else scrubber.text(log))
            for log in (getattr(stream_result, "code_interpreter_outputs", None) or [])
        ]
        ci_text = ("\n" + "\n".join(ci_logs)) if ci_logs else ""
        supplied = "\n".join(r["text"] for r in runs if r["ok"]) + ci_text + f"\nTODAY {today.isoformat()}\n" + earlier
        bad = unsupported(answer, supplied) if answer else []
        if answer and bad:
            if _is_cancelled():
                return
            yield (
                "status",
                {"stage": "verifying", "label": "Verifying figures against your data…"},
            )
            tool_summary_msgs = [
                {"role": "system", "content": base_system},
                *stream_input_items,
                {
                    "role": "user",
                    "content": "TOOL DATA:\n" + "\n".join(f"[{r['name']}] {r['text']}" for r in runs if r["ok"]),
                },
                {"role": "assistant", "content": answer},
                {"role": "user", "content": _RETRY.format(bad=", ".join(bad[:10]))},
            ]
            try:
                again = chat_with_tools(
                    tool_summary_msgs,
                    tool_defs,
                    run_tool,
                    max_tool_calls=0,
                    max_rounds=1,
                    timeout=conf.request_timeout_seconds(),
                    deadline_seconds=conf.turn_deadline_seconds(),
                    response_schema=ANSWER_SCHEMA,
                    allow_tools=False,
                    reasoning=True,
                    prompt_cache_key=chat_cache_key,
                )
                prompt_tokens += again.prompt_tokens
                completion_tokens += again.completion_tokens
                cached_tokens += again.cached_tokens
                reasoning_tokens += again.reasoning_tokens
                answer, retry_used = _parse_answer(again.text)
                if retry_used:
                    used = retry_used
                bad = unsupported(answer, supplied) if answer else ["(empty)"]
            except AiUnavailable:
                bad = ["(retry failed)"]
            if bad:
                status, answer = BrandChatTurn.STATUS_NOT_GROUNDED, NOT_GROUNDED
        finished = not _is_cancelled()
    except AiUnavailable as exc:
        if _is_cancelled():
            return
        logger.info("brand chat stream unavailable tenant=%s: %s", tenant.id, exc)
        status, answer = BrandChatTurn.STATUS_FAILED, FAILED
        finished = True
    except Exception:  # noqa: BLE001
        if _is_cancelled():
            return
        logger.exception("brand chat stream failed tenant=%s", tenant.id)
        status, answer = BrandChatTurn.STATUS_FAILED, FAILED
        finished = True
    finally:
        # Stopped, closed or left. The person's own screen keeps what it
        # showed, so only what counts toward the limits is saved.
        if not finished:
            _count_usage()
            if turn.prompt_tokens:
                turn.status = BrandChatTurn.STATUS_STOPPED
                turn.question, turn.cleared_at = "", timezone.now()
                turn.save()
            logger.info("brand chat stream stopped tenant=%s user=%s", tenant.id, user.pk)

    if not finished:
        return

    if status == BrandChatTurn.STATUS_FAILED and not answer:
        answer = FAILED
    cleaned_stream_answer = strip_links(repair_utf8_mojibake(answer))
    answer = (
        cleaned_stream_answer if admin_ops else scrubber.text(cleaned_stream_answer)
    )[:MAX_ANSWER_CHARS]
    if status == BrandChatTurn.STATUS_ANSWERED:
        turn.sources = build_sources(runs, used, is_admin=admin_ops)
        turn.links = store_links(tenant.id, answer, runs)
    turn.answer = answer
    turn.status = status
    turn.tools_used = [
        {"name": r["name"], "args": _log_args(r["args"]), "ok": r["ok"], "rows": r["rows"]} for r in runs
    ]
    turn.tool_calls = len(runs)
    _count_usage()
    turn.save()
    turn.cached = False  # type: ignore[attr-defined]
    if (
        repeat_key
        and repeat_ttl > 0
        and status == BrandChatTurn.STATUS_ANSWERED
        and not bad
        and turn.answer
    ):
        _set_cached_repeat_answer(
            repeat_key,
            {
                "answer": turn.answer,
                "sources": list(turn.sources or []),
                "links": list(turn.links or []),
                "tools_used": list(turn.tools_used or []),
            },
            repeat_ttl,
        )
    logger.info(
        "brand chat stream turn tenant=%s user=%s status=%s model=%s tools=%s tokens=%s/%s cached=%s reasoning=%s cost_micro=%s",
        tenant.id,
        user.pk,
        status,
        turn.model or "-",
        ",".join(r["name"] for r in runs) or "-",
        turn.prompt_tokens,
        turn.completion_tokens,
        paid.cached_tokens + cached_tokens,
        paid.reasoning_tokens + reasoning_tokens,
        turn.cost_micro_usd,
    )
    yield (
        "done",
        {
            "ok": True,
            "reason": None,
            "cached": False,
            "conversationId": str(turn.conversation),
            "questionsPerHour": conf.questions_per_hour_per_user(),
            "questionsLeftThisHour": _questions_left(user.pk, tenant.id),
            "turn": serialize_turn_dict(turn),
        },
    )


# ─── History ───────────────────────────────────────────────────────


def visible_turns(user_id: int, tenant_id: int, conversation=None) -> tuple[uuid_lib.UUID | None, list]:
    """The person's own chat for this brand: the asked conversation, or the
    latest one. Cleared turns are never shown."""
    from .models import BrandChatTurn

    mine = BrandChatTurn.objects.filter(user_id=user_id, tenant_id=tenant_id, cleared_at__isnull=True)
    convo = None
    if conversation:
        try:
            convo = uuid_lib.UUID(str(conversation))
        except ValueError:
            convo = None
    if convo is None:
        latest = mine.order_by("-created_at", "-id").first()
        if latest is None:
            return None, []
        convo = latest.conversation
    return convo, list(mine.filter(conversation=convo).order_by("created_at", "id")[:50])


def list_sessions(
    user_id: int, tenant_id: int, *, limit: int = 15
) -> list[dict]:
    """Recent non-cleared chat threads for this user + brand, newest first.

    Aggregates the top ``limit`` conversations in SQL via ``GROUP BY`` instead
    of hydrating all historical ``BrandChatTurn`` rows into Python, then loads
    titles in one primary-key-indexed lookup of at most ``limit`` rows.
    """
    from django.db.models import Count, Max, Min, Q

    from .models import BrandChatTurn

    capped_limit = max(1, min(int(limit), 30))
    base = BrandChatTurn.objects.filter(
        user_id=user_id, tenant_id=tenant_id, cleared_at__isnull=True
    )
    agg_rows = list(
        base.values("conversation")
        .annotate(
            turn_count=Count("id"),
            last_at=Max("created_at"),
            first_non_empty_id=Min("id", filter=~Q(question="")),
        )
        .order_by("-last_at", "-first_non_empty_id")[:capped_limit]
    )
    if not agg_rows:
        return []

    title_ids = [
        row["first_non_empty_id"]
        for row in agg_rows
        if row.get("first_non_empty_id") is not None
    ]
    titles_by_convo: dict[str, str] = {}
    if title_ids:
        for convo, question in (
            BrandChatTurn.objects.filter(id__in=title_ids)
            .order_by()
            .values_list("conversation", "question")
        ):
            q_clean = " ".join(str(question or "").split())[:72]
            if q_clean:
                titles_by_convo[str(convo)] = q_clean

    out: list[dict] = []
    for row in agg_rows:
        cid = str(row["conversation"])
        last_at = row.get("last_at")
        out.append(
            {
                "conversation_id": cid,
                "title": titles_by_convo.get(cid) or "Conversation",
                "turn_count": int(row.get("turn_count") or 0),
                "last_at": last_at.isoformat() if last_at else "",
            }
        )
    return out


def clear(user_id: int, tenant_id: int, conversation=None) -> int:
    """Wipe the text of the person's own turns for this brand (one chat or
    all). The log fields (tools, tokens, cost) stay for limits and spend."""
    from .models import BrandChatTurn

    rows = BrandChatTurn.objects.filter(user_id=user_id, tenant_id=tenant_id, cleared_at__isnull=True)
    if conversation:
        try:
            rows = rows.filter(conversation=uuid_lib.UUID(str(conversation)))
        except ValueError:
            return 0
    return rows.update(question="", answer="", sources=[], links=[], cleared_at=timezone.now())


# ─── Suggested questions ───────────────────────────────────────────


def suggestions(tenant_id: int) -> list[str]:
    """Up to four questions this brand's own data can answer. Worked out
    from cheap counts; no model. Cached ten minutes per brand."""
    from django.core.cache import cache

    key = f"brand_chat:suggestions:v2:{tenant_id}"
    cached = cache.get(key)
    if isinstance(cached, list):
        return cached
    out = _suggestions(tenant_id)
    cache.set(key, out, 600)
    return out


def _suggestions(tenant_id: int) -> list[str]:
    from consumer_mentions.models import RecapMentionTag
    from events.models import Request
    from recaps.models import CustomRecap, Recap
    from spark_mcp.tools import _ops_today

    today = _ops_today()
    last_start, _last_end = previous_month(today)
    before_start, _before_end = month_before(last_start)
    next_start, _next_end = next_month_bounds(today)
    last_label = last_start.strftime("%B %Y")
    before_label = before_start.strftime("%B %Y")
    next_label = next_start.strftime("%B %Y")
    out: list[str] = []
    recent = today - timedelta(days=62)
    has_recaps = (
        CustomRecap.objects.filter(tenant_id=tenant_id, approved=True, created_at__date__gte=recent).exists()
        or Recap.objects.filter(event__tenant_id=tenant_id, approved=True, created_at__date__gte=recent).exists()
    )
    if has_recaps:
        out.append(f"Which stores converted best in {last_label}?")
    if RecapMentionTag.objects.filter(tenant_id=tenant_id).exists():
        theme = _top_theme(tenant_id)
        spoken = f"What are shoppers saying about {theme}" if theme else "What are shoppers saying about price"
        out.append(f"{spoken} in the last 90 days?")
        if len(out) < 4:
            out.append("Which competitor brands are shoppers mentioning in the last six months?")
    if has_recaps or CustomRecap.objects.filter(tenant_id=tenant_id, approved=True).exists():
        out.append(f"Which stores should we hit in {next_label}?")
    if len(out) < 4 and has_recaps:
        out.append("How is our on-shelf rate over the last 30 days?")
    if Request.objects.filter(
        tenant_id=tenant_id, deleted_at__isnull=True, date__date__gte=today, date__date__lte=today + timedelta(days=14)
    ).exists():
        out.append("What's coming up in the next two weeks?")
    if len(out) < 4:
        out.append(f"How did {last_label} compare with {before_label}?")
    if len(out) < 4:
        out.append("What's waiting on my approval?")
    return out[:4]


def _top_theme(tenant_id: int) -> str | None:
    """The most-mentioned theme label in the last six months, lower-cased."""
    try:
        from consumer_mentions.trends import get_mention_trends

        data = get_mention_trends(tenant_id)
    except Exception:  # noqa: BLE001
        return None
    themes = sorted(data.get("themes") or [], key=lambda s: -int(s.get("total") or 0))
    for s in themes:
        label = str(s.get("label") or "").strip()
        if label and len(label) <= 40:
            return label[0].lower() + label[1:]
    return None
