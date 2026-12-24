"""A written summary of a brand's week, for the brand to read.

Each brand gets a few short paragraphs about the last finished week,
Monday to Sunday by event date: what ran, the headline numbers, what
consumers said, and anything the brand should look at. A weekly one is
published to the brand's dashboard as soon as it is written; staff can edit
it, put it back to draft, and email the branded HTML to brand recipients via
``send_weekly_client_summary`` (stamps ``sent_at`` / ``sent_by`` /
``sent_to``). A monthly one stays a draft until staff review it.

How it differs from :mod:`recaps.weekly_narration` (the ops paragraph on the
dashboard): that one is written for Ignite, about FILED recaps, from the
insight buckets. This one is written to be passed on to the brand, so it is
built only from what the brand is shown (and read back through
:mod:`recaps.client_text`, which keeps notes to staff away from the brand):

* the numbers are the dashboard's own roll-ups over the week
  (:func:`recaps.tenant_overview._tenant_kpi_totals_window`,
  :func:`recaps.consumer_breakdown.tenant_consumer_breakdown`,
  :func:`recaps.tenant_overview.tenant_conversion_kpis`), handed to the
  model as facts. It is told to copy them, and a draft holding a number
  that is not in the facts is thrown away
  (:func:`recaps.weekly_narration.numbers_are_grounded`);
* the comments are those of approved, unarchived recaps under a live
  request, with ambassador names, emails and phone numbers taken out
  (:func:`recaps.feedback_themes.gather_comments`).

Each figure is handed over once, under one label, so the text cannot print
the same number twice as if it were two results.

When the model cannot be reached no draft is stored and the caller is told
it is not available.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

import strawberry
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Max
from django.utils import timezone

from recaps.client_text import sentences, split_staff_notes
from recaps.consumer_breakdown import (
    KIND_NAMED,
    KIND_VENUE,
    LABELED_KINDS,
    tenant_consumer_breakdown,
)
from recaps.feedback_themes import (
    KIND_DECLINE,
    KIND_QUESTION,
    STATUS_READY,
    gather_comments,
    get_feedback_themes,
)
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import CustomRecap, Recap
from recaps.tenant_overview import (
    _approved_only,
    _filter_event_window,
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
    _tenant_kpi_totals_window,
    tenant_conversion_kpis,
    thin_period,
)
from recaps.weekly_narration import (
    numbers_are_grounded,
    previous_complete_week,
    ungrounded_tokens,
)
from utils.ai_text import AiUnavailable, generate_summary
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

MAX_STORES = 5
MAX_COMMENTS = 40
MAX_EDIT_CHARS = 6000

REASON_UNAVAILABLE = "The summary could not be written right now."
REASON_NO_RECAPS = "No approved recaps for this week."
REASON_UNGROUNDED = (
    "The draft used a number that is not in the approved recaps, so it was not kept."
)
REASON_NOT_FOUND = "Summary not found."
REASON_NO_RECIPIENTS = "Add at least one recipient email."
REASON_BAD_EMAIL = "One of the recipient emails does not look valid."
REASON_TOO_MANY = "Send to up to 20 recipients at a time."
REASON_EMPTY_BODY = "Write or save the summary before sending."
REASON_ALL_HELD_BACK = (
    "Nothing is left to send: every line reads as a note to staff or has a "
    "person's name, email or phone number in it. Edit the summary first."
)
REASON_SEND_FAILED = "Could not send the summary email. Try again."
MAX_SEND_RECIPIENTS = 20
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_TO_THE_BRAND = (
    "The brand reads exactly what you write. Write to the brand in plain, "
    "short sentences. Never address or mention Ignite staff, and never add a "
    "note, instruction, reminder or comment about FACTS or this request. "
    "State each figure once: do not repeat a total in a later sentence. Name "
    "each store or chain once, exactly as FACTS spells it. A row of stores is "
    "one retailer with all of its stores added together, so call it a "
    "retailer, not a store; store_count is the number of stores. "
    "conversion_counted_on is not always people, so call it 'counted for "
    "conversion', never consumers or samples, and give the conversion percent "
    "only with the counts listed beside it. When FACTS has comparison_note, "
    "do not call anything a rise, a drop or a trend. "
)

_SYSTEM = (
    "You write a short summary of one week of a brand's in-store sampling "
    "program. "
    + _TO_THE_BRAND
    + "Use ONLY what is in FACTS. Copy "
    "every number exactly as given, with the label it has; never "
    "add, subtract, average, round or estimate, and never write a number "
    "that is not in FACTS. Write three or four short paragraphs separated by "
    "a blank line, in this order: what ran (events and where), the headline "
    "numbers, what consumers said, and then anything the brand should look "
    "at, such as reasons people gave for not buying, questions people asked, "
    "or a change from the previous week. Leave a paragraph out when FACTS "
    "has nothing for it. Do not name any brand ambassador or shopper. No "
    "greeting, no sign-off, no headings, no bullet points, no markdown, no "
    "exclamation marks, no sales language. Stay under 170 words."
)


# Saved beside a summary's facts (the model never sees it). Change it when
# ``week_facts`` renames a key or groups a list differently, so that weeks
# already published are not rewritten for it.
FACTS_FORMAT_KEY = "facts_format"
FACTS_FORMAT = "one-row-per-chain"

_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}\b(?:,\s*\d{4})?"
)

PERIOD_WEEK = "week"
PERIOD_MONTH = "month"
PERIODS = (PERIOD_WEEK, PERIOD_MONTH)

_SYSTEM_MONTH = (
    "You draft a short monthly email from Ignite to a brand about its "
    "in-store sampling program. "
    + _TO_THE_BRAND
    + "Use ONLY what is in FACTS. Copy "
    "every number exactly as given, with the label "
    "it has; never add, subtract, average, round or estimate, and never "
    "write a number that is not in FACTS. Start with the line 'Hi team,' "
    "then three or four short paragraphs separated by a blank line, in this "
    "order: what ran in the month (events and where), the headline numbers, "
    "what consumers said (use feedback_themes and their recap counts when "
    "present), and then anything the brand should look at, such as reasons "
    "people gave for not buying, questions people asked, or a change from "
    "the previous month. Leave a paragraph out when FACTS has nothing for "
    "it. Do not name any brand ambassador or shopper. No sign-off, no "
    "subject line, no headings, no bullet points, no markdown, no "
    "exclamation marks, no sales language. Stay under 220 words."
)


def month_bounds(raw: str | None, today: date | None = None) -> tuple[date, date] | None:
    """First to last day of the month holding ``raw`` (YYYY-MM-DD), or of
    the last finished month when ``raw`` is empty. None when unreadable."""
    if raw:
        try:
            first = date.fromisoformat(raw).replace(day=1)
        except ValueError:
            return None
    else:
        if today is None:
            from events.live_board import _ops_today

            today = _ops_today()
        first = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, following - timedelta(days=1)


def period_bounds(
    period: str, raw: str | None, today: date | None = None
) -> tuple[date, date] | None:
    """The window for a period: a Monday-to-Sunday week or a calendar month."""
    if period == PERIOD_MONTH:
        return month_bounds(raw, today)
    if period != PERIOD_WEEK:
        return None
    if raw:
        return week_bounds(raw)
    return _ops_week(today)


def _previous_period(period: str, start: date, end: date) -> tuple[date, date]:
    if period == PERIOD_MONTH:
        prev_end = start - timedelta(days=1)
        return prev_end.replace(day=1), prev_end
    return start - timedelta(days=7), end - timedelta(days=7)


def _period_label(period: str, start: date, end: date) -> str:
    if period == PERIOD_MONTH:
        return start.strftime("%B %Y")
    return _week_label(start, end)


def week_bounds(raw: str | None, today: date | None = None) -> tuple[date, date] | None:
    """Monday to Sunday for ``raw`` (YYYY-MM-DD, any day of that week), or
    the last finished week when ``raw`` is empty. None when unreadable."""
    if not raw:
        return previous_complete_week(today)
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def _ops_week(today: date | None = None) -> tuple[date, date]:
    if today is None:
        from events.live_board import _ops_today

        today = _ops_today()
    return previous_complete_week(today)


def _week_label(start: date, end: date) -> str:
    return f"{start.strftime('%b %-d')} to {end.strftime('%b %-d, %Y')}"


def samples_handed_out(kpis, sampled: int) -> int | None:
    """Samples handed out, only when that is a figure of its own. A program
    that records consumers sampled counts one sample per person, so there it
    is ``consumers_sampled`` again under a second name."""
    samples = int(kpis.samples_distributed or 0)
    if int(kpis.consumers_reached or 0) or samples == sampled:
        return None
    return samples or None


def week_facts(
    tenant_id: int, start: date, end: date, period: str = PERIOD_WEEK
) -> dict:
    """Everything the draft may say, from approved recaps of that week or
    month. A month also carries the feedback themes for its dates."""
    from tenants.models import Tenant

    window = _inclusive_dates_to_window(start, end)
    events, recaps = _tenant_event_recap_counts_window(tenant_id, window)
    kpis = _tenant_kpi_totals_window(tenant_id, window)
    breakdown = tenant_consumer_breakdown(tenant_id, start, end)
    sampled = int(breakdown["total"])

    facts: dict = {
        "brand": Tenant.objects.filter(id=tenant_id).values_list("name", flat=True).first()
        or "",
        period: _period_label(period, start, end),
        "events_run": events,
        "approved_recaps": recaps,
    }
    for label, value in (
        # Left out when no recap recorded it: "sampled 0 consumers" is wrong
        # for a program that only counts samples handed out.
        ("consumers_sampled", sampled),
        ("samples_handed_out", samples_handed_out(kpis, sampled)),
        ("units_sold", kpis.products_sold),
        ("first_time_consumers", kpis.first_time_consumers),
    ):
        if value:
            facts[label] = int(value)

    try:
        from recaps.tenant_overview import tenant_channel_split

        ch_split = tenant_channel_split(tenant_id, start, end)
        if (ch_split["retail_recaps"] + ch_split["onprem_recaps"]) > 0 and ch_split[
            "field_recaps"
        ] > 0:
            facts["channel_split"] = {
                "in_store_and_on_premise": {
                    "events": ch_split["store_events"],
                    "consumers_sampled": ch_split["store_sampled"],
                    **(
                        {"account_spend": ch_split["onprem_account_spend"]}
                        if ch_split["onprem_account_spend"] > 0
                        else {}
                    ),
                },
                "field_events": {
                    "events": ch_split["field_events"],
                    "consumers_sampled": ch_split["field_sampled"],
                    "people_engaged": ch_split["field_people_engaged"],
                    **(
                        {
                            "samples_per_scheduled_or_clocked_hour": ch_split[
                                "field_samples_per_hour"
                            ]
                        }
                        if ch_split["field_samples_per_hour"] is not None
                        else {}
                    ),
                },
            }
    except Exception:  # noqa: BLE001
        pass

    conversion = tenant_conversion_kpis(tenant_id, start, end)
    if conversion.get("pct") is not None and conversion.get("sold"):
        facts["conversion"] = {
            "conversion_percent": conversion["pct"],
            "covers": "retail and on-premise events only",
        }
        # A count already stated above is not listed a second time.
        in_store = (facts.get("channel_split") or {}).get("in_store_and_on_premise") or {}
        if conversion["sold"] != facts.get("units_sold"):
            facts["conversion"]["units_sold"] = conversion["sold"]
        if conversion["engagements"] not in (
            facts.get("consumers_sampled"),
            facts.get("samples_handed_out"),
            in_store.get("consumers_sampled"),
        ):
            facts["conversion"]["conversion_counted_on"] = conversion["engagements"]

    # One row per chain, as the dashboard lists them.
    stores = [r for r in breakdown["by_retailer"] if r["kind"] in LABELED_KINDS][:MAX_STORES]
    if stores:
        facts["stores"] = [
            {
                "store": r["label"],
                "consumers_sampled": r["consumers"],
                # A festival / activation venue, not a store.
                **({"event_venue": True} if r["kind"] == KIND_VENUE else {}),
            }
            for r in stores
        ]
        facts["store_count"] = breakdown["store_count"]
    states = [r for r in breakdown["by_state"] if r["kind"] == KIND_NAMED]
    if states:
        facts["states"] = [
            {"state": r["label"], "consumers_sampled": r["consumers"]} for r in states
        ]
        facts["state_count"] = len(states)

    prev_start, prev_end = _previous_period(period, start, end)
    prev_events, prev_recaps = _tenant_event_recap_counts_window(
        tenant_id, _inclusive_dates_to_window(prev_start, prev_end)
    )
    if prev_events:
        previous = facts[f"previous_{period}"] = {
            period: _period_label(period, prev_start, prev_end),
            "events_run": prev_events,
        }
        prev_sampled = int(tenant_consumer_breakdown(tenant_id, prev_start, prev_end)["total"])
        if prev_sampled:
            previous["consumers_sampled"] = prev_sampled
        thin = thin_period(
            (_period_label(period, start, end), recaps),
            (_period_label(period, prev_start, prev_end), prev_recaps),
        )
        if thin is not None:
            label, count = thin
            facts["comparison_note"] = (
                f"{label} had only {count} approved {'recap' if count == 1 else 'recaps'}, "
                "too few to compare."
            )

    comments, _cut = gather_comments(tenant_id, start, end)
    kinds = {KIND_DECLINE: "reason given for not buying", KIND_QUESTION: "question asked"}
    facts["consumer_comments"] = [
        {"type": kinds.get(c.kind, "comment"), "text": c.text}
        for c in comments[:MAX_COMMENTS]
    ]
    if facts["consumer_comments"]:
        facts["comment_count"] = len(facts["consumer_comments"])
    if period == PERIOD_MONTH:
        # The same stored themes the report shows for these dates; the
        # counts are the ones computed there, not the model's.
        themes = get_feedback_themes(tenant_id, start, end)
        if themes["status"] == STATUS_READY:
            sections = {
                "liked": "what people liked",
                "passed": "why people passed",
                "asked": "questions people asked",
            }
            facts["feedback_themes"] = [
                {
                    "section": sections.get(t["section"], t["section"]),
                    "theme": t["label"],
                    "recaps_mentioning_it": t["recap_count"],
                }
                for t in themes["themes"]
            ]
    return facts


def _tidy(text: str) -> str:
    """Plain paragraphs: no markdown marks, one blank line between."""
    paragraphs = []
    for block in (text or "").replace("\r", "").split("\n\n"):
        line = " ".join(block.replace("**", "").replace("__", "").split())
        line = line.lstrip("#-*• ").strip()
        if line:
            paragraphs.append(line)
    return "\n\n".join(paragraphs)


def fallback_weekly_summary(facts: dict, period: str = PERIOD_WEEK) -> str:
    """Deterministic, 100%-grounded summary built strictly from ``facts``."""
    brand = (facts.get("brand") or "The program").strip()
    span = (facts.get(period) or "").strip()
    events_run = int(facts.get("events_run") or 0)
    event_word = "event" if events_run == 1 else "events"

    state_codes = [
        str(s.get("state")).strip()
        for s in (facts.get("states") or [])
        if isinstance(s, dict) and s.get("state")
    ]
    stores = [
        s for s in (facts.get("stores") or []) if isinstance(s, dict) and s.get("store")
    ][:3]

    p1 = f"{brand} ran {events_run} {event_word}"
    if span:
        p1 += f" from {span}" if period == PERIOD_WEEK else f" in {span}"
    if state_codes:
        p1 += f" across {', '.join(state_codes)}."
    else:
        p1 += "."
    if stores:
        # A row is a chain with all of its stores.
        kind = "Locations" if any(s.get("event_venue") for s in stores) else "Retailers"
        p1 += f" {kind} included {', '.join(str(s['store']).strip() for s in stores)}."

    metric_parts = []
    if int(facts.get("consumers_sampled") or 0):
        metric_parts.append(f"sampled {int(facts['consumers_sampled'])} consumers")
    if "samples_handed_out" in facts:
        metric_parts.append(f"handed out {facts['samples_handed_out']} samples")
    if "units_sold" in facts:
        metric_parts.append(f"sold {facts['units_sold']} units")
    if not metric_parts:
        p2 = "The approved recaps show no consumers sampled and no units sold."
    elif len(metric_parts) == 1:
        p2 = f"The program {metric_parts[0]}."
    elif len(metric_parts) == 2:
        p2 = f"The program {metric_parts[0]} and {metric_parts[1]}."
    else:
        p2 = f"The program {', '.join(metric_parts[:-1])}, and {metric_parts[-1]}."
    if "first_time_consumers" in facts:
        p2 += f" First-time consumers totaled {facts['first_time_consumers']}."
    conv = facts.get("conversion")
    if isinstance(conv, dict) and conv.get("conversion_percent") is not None:
        p2 += f" Conversion was {conv['conversion_percent']}% at retail and on-premise events"
        sold, counted = conv.get("units_sold"), conv.get("conversion_counted_on")
        if sold and counted:
            p2 += f", {sold} sold of {counted} counted for conversion"
        elif sold:
            p2 += f", on {sold} units sold there"
        elif counted:
            p2 += f", on {counted} counted for conversion"
        p2 += "."
    ch_split = facts.get("channel_split")
    if isinstance(ch_split, dict):
        store_lane = ch_split.get("in_store_and_on_premise") or {}
        field_lane = ch_split.get("field_events") or {}
        if store_lane.get("events") and field_lane.get("events"):
            s_ev = int(store_lane["events"])
            f_ev = int(field_lane["events"])
            s_sm = int(store_lane.get("consumers_sampled") or 0)
            f_sm = int(field_lane.get("consumers_sampled") or 0)
            field_rate = field_lane.get("samples_per_scheduled_or_clocked_hour")
            rate_txt = (
                f" ({field_rate} samples per scheduled or clocked hour)" if field_rate else ""
            )
            p2 += (
                f" By channel, in-store and on-premise samplings accounted for "
                f"{s_sm} sampled across {s_ev} {'event' if s_ev == 1 else 'events'}, "
                f"while field events reached {f_sm} sampled across {f_ev} "
                f"{'event' if f_ev == 1 else 'events'}{rate_txt}."
            )

    paragraphs = [p1, p2]
    if period == PERIOD_MONTH:
        paragraphs.insert(0, "Hi team,")

    prev = facts.get(f"previous_{period}")
    if isinstance(prev, dict) and prev.get("events_run"):
        prev_events = int(prev["events_run"])
        prev_word = "event" if prev_events == 1 else "events"
        prev_span = prev.get(period) or f"the previous {period}"
        prep = "From" if period == PERIOD_WEEK else "In"
        before = f"{prep} {prev_span}, the program ran {prev_events} {prev_word}"
        if prev.get("consumers_sampled"):
            before += f" and sampled {prev['consumers_sampled']} consumers"
        paragraphs.append(f"{before}.")

    return "\n\n".join(paragraphs)


def _repeated_totals(body: str, facts: dict) -> list[str]:
    """Headline totals that ``body`` states in more than one sentence, which
    reads as two results. Small numbers are left alone: they also turn up as
    dates and other counts."""
    pieces = [_DATE_RE.sub("", s) for line in body.split("\n") for s in sentences(line)]
    repeated = []
    for key in ("consumers_sampled", "samples_handed_out", "units_sold"):
        value = int(facts.get(key) or 0)
        if value < 10:
            continue
        shown = re.compile(rf"(?<![\d.,])(?:{value}|{value:,})(?![\d%]|[.,]\d)")
        if sum(1 for piece in pieces if shown.search(piece)) > 1:
            repeated.append(str(value))
    return repeated


def compose_summary(
    facts: dict, period: str = PERIOD_WEEK
) -> tuple[str | None, str | None]:
    """``(body, None)``, or ``(None, reason)`` when no draft can be kept.

    A draft with a number that is not in the facts is never kept. One that
    holds a note to staff, or states a total twice, gets one more try; after
    that it is kept without the note."""
    if not int(facts.get("approved_recaps") or 0):
        return None, REASON_NO_RECAPS
    system = _SYSTEM_MONTH if period == PERIOD_MONTH else _SYSTEM
    base_user = "FACTS:\n" + json.dumps(facts, indent=2, ensure_ascii=False)
    user = base_user
    usable: str | None = None
    # One more try, naming exactly what was wrong so the model can fix it.
    for _attempt in range(2):
        try:
            text = generate_summary(system, user, service_tier="flex")
        except AiUnavailable:
            return (usable, None) if usable else (None, REASON_UNAVAILABLE)
        except Exception:  # noqa: BLE001
            logger.exception("weekly summary: model call failed")
            return (usable, None) if usable else (None, REASON_UNAVAILABLE)
        body, notes = split_staff_notes(_tidy(text or ""))
        if not body and not notes:
            return (usable, None) if usable else (None, REASON_UNAVAILABLE)
        problems = []
        offenders = ungrounded_tokens(body, facts)
        if offenders:
            problems.append(
                "Your previous draft included numbers or terms not "
                f"present in FACTS ({', '.join(offenders)}). Rewrite the summary "
                "using ONLY exact numbers that appear verbatim in FACTS. Never count "
                "items, derive new percentages, or write any number not in FACTS."
            )
        if notes:
            problems.append(
                "Your previous draft held a note to staff "
                f"({' '.join(notes)}). The brand reads this text. Leave the note out."
            )
        repeated = _repeated_totals(body, facts)
        if repeated:
            problems.append(
                "Your previous draft stated the same total in more than one "
                f"sentence ({', '.join(repeated)}). State each total once."
            )
        if body and not offenders:
            usable = body
        if not problems:
            break
        user = f"{base_user}\n\nIMPORTANT: {' '.join(problems)}"
    return (usable, None) if usable else (None, REASON_UNGROUNDED)


def generate_summary_draft(
    tenant_id: int,
    start: date,
    end: date,
    period: str = PERIOD_WEEK,
    *,
    facts: dict | None = None,
    allow_grounded_fallback: bool = False,
):
    """Write (or rewrite) the summary for one brand and week.

    Returns ``(row, None)`` or ``(None, reason)``. A rewrite replaces the
    text and clears any edit; the caller asks first. When nothing can be
    written the stored row is left as it was.

    A WEEKLY summary is published to the brand as soon as it is written
    (status "reviewed", no reviewer): every number in it is checked against
    the approved recaps before it is kept, and staff can still edit it or
    put it back to draft to hide it. A MONTHLY one is an email Ignite sends,
    so it stays a draft until staff review it.
    """
    from tenants.models import TenantWeeklySummary

    if facts is None:
        facts = week_facts(tenant_id, start, end, period)
    body, reason = compose_summary(facts, period)
    if (
        body is None
        and reason == REASON_UNGROUNDED
        and allow_grounded_fallback
        and int(facts.get("approved_recaps") or 0) > 0
    ):
        candidate = fallback_weekly_summary(facts, period)
        if candidate and numbers_are_grounded(candidate, facts):
            body, reason = candidate, None
    if body is None:
        return None, reason
    now = timezone.now()
    auto_publish = period == PERIOD_WEEK
    row, _created = TenantWeeklySummary.objects.update_or_create(
        tenant_id=tenant_id,
        period=period,
        week_start=start,
        defaults={
            "week_end": end,
            "body": body,
            "edited_body": "",
            "status": (
                TenantWeeklySummary.STATUS_REVIEWED
                if auto_publish
                else TenantWeeklySummary.STATUS_DRAFT
            ),
            "facts": {**facts, FACTS_FORMAT_KEY: FACTS_FORMAT},
            "generated_at": now,
            "reviewed_by": None,
            "reviewed_at": now if auto_publish else None,
        },
    )
    return row, None


def _facts_changed(stored: dict, fresh: dict) -> bool:
    """True when the week's results moved since its summary was published.

    A row stored under another ``FACTS_FORMAT`` differs from ``fresh`` in key
    names and in how stores are grouped even when nothing happened, and a
    published week must not be rewritten for that. Only the results that mean
    the same in every format are compared there."""
    stored = dict(stored)
    if stored.pop(FACTS_FORMAT_KEY, None) == FACTS_FORMAT:
        return stored != fresh
    return any(
        int(stored.get(key) or 0) != int(fresh.get(key) or 0)
        for key in ("approved_recaps", "events_run", "consumers_sampled", "units_sold")
    )


def _is_auto_refreshable_summary(row) -> bool:
    """True only when ``row`` is an untouched, unsent, auto-published weekly summary.

    Any summary that a staff member manually edited (``edited_body``), emailed
    (``sent_at`` / ``sent_to``), manually stamped reviewed (``reviewed_by_id``),
    or pulled back to ``draft`` to hide from the brand is locked from
    background auto-refresh. Monthly drafts are always locked.
    """
    from tenants.models import TenantWeeklySummary

    if row.period != PERIOD_WEEK:
        return False
    if (row.edited_body or "").strip():
        return False
    if getattr(row, "sent_at", None) is not None:
        return False
    if _sent_to_list(getattr(row, "sent_to", None)):
        return False
    if row.reviewed_by_id is not None:
        return False
    return row.status == TenantWeeklySummary.STATUS_REVIEWED


def _latest_approved_recap_activity(window) -> dict[int, datetime]:
    """Latest ``updated_at`` / ``approved_at`` per tenant across approved recaps in ``window``."""
    legacy = _approved_only(_filter_event_window(Recap.objects.all(), "event__", window), "")
    custom = _approved_only(_filter_event_window(CustomRecap.objects.all(), "event__", window), "")

    latest: dict[int, datetime] = {}
    for tid, max_upd, max_app in (
        legacy.order_by()
        .values_list("event__tenant_id")
        .annotate(max_upd=Max("updated_at"), max_app=Max("approved_at"))
    ):
        ts = max((t for t in (max_upd, max_app) if t is not None), default=None)
        if tid is not None and ts is not None:
            prev = latest.get(tid)
            if prev is None or ts > prev:
                latest[tid] = ts
    for tid, max_upd, max_app in (
        custom.order_by()
        .values_list("tenant_id")
        .annotate(max_upd=Max("updated_at"), max_app=Max("approved_at"))
    ):
        ts = max((t for t in (max_upd, max_app) if t is not None), default=None)
        if tid is not None and ts is not None:
            prev = latest.get(tid)
            if prev is None or ts > prev:
                latest[tid] = ts
    return latest


def _recap_counts(window, *, approved: bool) -> dict[int, int]:
    """Recaps per tenant in the window. ``approved=False`` is the filed
    recaps still waiting for review, which no draft includes."""
    legacy = _filter_event_window(Recap.objects.all(), "event__", window)
    custom = _filter_event_window(CustomRecap.objects.all(), "event__", window)
    if approved:
        legacy, custom = _approved_only(legacy, ""), _approved_only(custom, "")
    else:
        legacy = legacy.filter(approved=False, archived_at__isnull=True).filter(
            legacy_filed_q()
        )
        custom = custom.filter(approved=False, archived_at__isnull=True).filter(
            custom_filed_q()
        )
    counts: dict[int, int] = {}
    for tenant_id, n in (
        legacy.order_by().values_list("event__tenant_id").annotate(n=Count("id"))
    ):
        counts[tenant_id] = counts.get(tenant_id, 0) + n
    for tenant_id, n in (
        custom.order_by().values_list("tenant_id").annotate(n=Count("id"))
    ):
        counts[tenant_id] = counts.get(tenant_id, 0) + n
    return counts


def week_rows(start: date, end: date, period: str = PERIOD_WEEK) -> list[dict]:
    """One row per brand that ran something that week or has a draft."""
    from tenants.models import Tenant, TenantWeeklySummary

    window = _inclusive_dates_to_window(start, end)
    approved = _recap_counts(window, approved=True)
    pending = _recap_counts(window, approved=False)
    drafts = {
        row.tenant_id: row
        for row in TenantWeeklySummary.objects.filter(
            period=period, week_start=start
        ).select_related("reviewed_by", "sent_by")
    }
    wanted = set(approved) | set(pending) | set(drafts)
    tenants = list(Tenant.active().filter(id__in=wanted).order_by("name"))
    # One TenantedUser query for the whole page — not N per brand.
    suggested_by_tenant = _suggested_recipients_for_tenants(tenants)
    rows = []
    for tenant in tenants:
        rows.append(
            {
                "tenant_id": tenant.id,
                "tenant_name": tenant.name or "",
                "approved_recaps": approved.get(tenant.id, 0),
                "pending_recaps": pending.get(tenant.id, 0),
                "suggested_recipients": suggested_by_tenant.get(tenant.id, []),
                "summary": drafts.get(tenant.id),
            }
        )
    return rows


def generate_week_drafts(
    start: date,
    end: date,
    *,
    tenant_id: int | None = None,
    apply: bool = False,
    period: str = PERIOD_WEEK,
    deadline: float | None = None,
) -> dict:
    """Draft missing summaries and auto-refresh untouched weekly summaries when new recaps are approved.

    - Any brand with approved recaps in ``[start, end]`` and no stored row gets a new summary.
    - Any brand with an untouched, unsent, auto-published weekly summary whose
      approved-recap facts changed since ``generated_at`` is refreshed automatically.
    - Any summary that staff manually edited, emailed, manually reviewed, or
      pulled back to draft stays locked (``result = "exists"``). Sends nothing.
    - Past ``deadline`` (``time.monotonic()``) no other brand is started; the next
      run finds what is still missing.
    """
    from tenants.models import Tenant, TenantWeeklySummary

    window = _inclusive_dates_to_window(start, end)
    approved = _recap_counts(window, approved=True)
    latest_activity = (
        _latest_approved_recap_activity(window) if period == PERIOD_WEEK else {}
    )
    existing_qs = TenantWeeklySummary.objects.filter(period=period, week_start=start)
    if tenant_id is not None:
        existing_qs = existing_qs.filter(tenant_id=tenant_id)
    existing_rows = {row.tenant_id: row for row in existing_qs}

    tenants = Tenant.active().filter(id__in=set(approved))
    if tenant_id is not None:
        tenants = tenants.filter(id=tenant_id)
    results = []
    for tenant in tenants.order_by("id"):
        entry = {"tenant_id": tenant.id, "tenant_name": tenant.name}
        if deadline is not None and time.monotonic() > deadline:
            entry["result"] = "next_run"
            results.append(entry)
            continue
        existing_row = existing_rows.get(tenant.id)
        if existing_row is not None:
            if not _is_auto_refreshable_summary(existing_row):
                entry["result"] = "exists"
                results.append(entry)
                continue

            stored_approved = int((existing_row.facts or {}).get("approved_recaps") or 0)
            latest_ts = latest_activity.get(tenant.id)
            maybe_changed = (approved.get(tenant.id, 0) != stored_approved) or (
                latest_ts is not None
                and existing_row.generated_at is not None
                and latest_ts > existing_row.generated_at
            )
            if not maybe_changed:
                entry["result"] = "exists"
                results.append(entry)
                continue

            new_facts = week_facts(tenant.id, start, end, period)
            if not _facts_changed(existing_row.facts or {}, new_facts):
                entry["result"] = "exists"
                results.append(entry)
                continue

            if not apply:
                entry["result"] = "would_refresh"
            else:
                try:
                    row, reason = generate_summary_draft(
                        tenant.id,
                        start,
                        end,
                        period,
                        facts=new_facts,
                        allow_grounded_fallback=(period == PERIOD_WEEK),
                    )
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "weekly summary refresh failed tenant=%s", tenant.id
                    )
                    row, reason = None, REASON_UNAVAILABLE
                entry["result"] = "refreshed" if row is not None else "not_written"
                if reason:
                    entry["reason"] = reason
            results.append(entry)
            continue

        if not apply:
            entry["result"] = "would_write"
        else:
            try:
                row, reason = generate_summary_draft(
                    tenant.id,
                    start,
                    end,
                    period,
                    allow_grounded_fallback=(period == PERIOD_WEEK),
                )
            except Exception:  # noqa: BLE001
                logger.exception("weekly summary failed tenant=%s", tenant.id)
                row, reason = None, REASON_UNAVAILABLE
            entry["result"] = "written" if row is not None else "not_written"
            if reason:
                entry["reason"] = reason
        results.append(entry)
    return {
        "period": period,
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "mode": "apply" if apply else "dry_run",
        "written": sum(1 for r in results if r["result"] == "written"),
        "refreshed": sum(1 for r in results if r["result"] == "refreshed"),
        "failed": sum(1 for r in results if r.get("reason") == REASON_UNAVAILABLE),
        "next_run": sum(1 for r in results if r["result"] == "next_run"),
        "emails_sent": 0,
        "tenants": results,
    }


def catch_up_week_drafts(
    *,
    lookback_weeks: int = 4,
    tenant_id: int | None = None,
    apply: bool = False,
    today: date | None = None,
    deadline: float | None = None,
) -> dict:
    """Sweep the last ``lookback_weeks`` finished weeks (oldest to newest).

    Catches any finished week whose first recaps were approved after Monday
    morning, and refreshes any unedited, unsent auto-published summary when
    additional recaps for that week were approved later in the week.
    """
    n_weeks = max(1, min(int(lookback_weeks or 1), 12))
    bounds = week_bounds(None, today)
    assert bounds is not None
    latest_start, latest_end = bounds
    weeks_out: list[dict] = []
    for offset in range(n_weeks - 1, -1, -1):
        w_start = latest_start - timedelta(days=7 * offset)
        w_end = w_start + timedelta(days=6)
        weeks_out.append(
            generate_week_drafts(
                w_start,
                w_end,
                tenant_id=tenant_id,
                apply=apply,
                period=PERIOD_WEEK,
                deadline=deadline,
            )
        )
    latest = weeks_out[-1]
    return {
        "period": PERIOD_WEEK,
        "week_start": latest_start.isoformat(),
        "week_end": latest_end.isoformat(),
        "lookback_weeks": n_weeks,
        "mode": "apply" if apply else "dry_run",
        "written": sum(w["written"] for w in weeks_out),
        "refreshed": sum(w["refreshed"] for w in weeks_out),
        "failed": sum(w["failed"] for w in weeks_out),
        "next_run": sum(w["next_run"] for w in weeks_out),
        "emails_sent": 0,
        "tenants": latest["tenants"],
        "weeks": weeks_out,
    }


def refresh_finished_week_for_event(
    event_id: int | None, *, tenant_id: int | None = None
) -> dict | None:
    """If ``event_id`` falls inside an already-finished week, draft or auto-refresh its summary."""
    if not event_id:
        return None
    from events.models import Event

    ev = Event.objects.filter(pk=int(event_id)).only("id", "tenant_id", "date").first()
    if ev is None or getattr(ev, "date", None) is None:
        return None
    tid = int(tenant_id) if tenant_id is not None else getattr(ev, "tenant_id", None)
    if not tid:
        return None
    ev_day = ev.date.date() if isinstance(ev.date, datetime) else ev.date
    bounds = week_bounds(ev_day.isoformat())
    if bounds is None:
        return None
    w_start, w_end = bounds
    _, latest_finished_end = _ops_week()
    if w_end > latest_finished_end:
        return None
    return generate_week_drafts(
        w_start, w_end, tenant_id=tid, apply=True, period=PERIOD_WEEK
    )


def schedule_weekly_summary_catchup(
    event_id: int | None, *, tenant_id: int | None = None
) -> None:
    """Best-effort, non-blocking weekly summary catch-up/refresh when a recap is approved."""
    if not event_id:
        return
    from utils.outbound import block_if_suppressed

    eid = int(event_id)
    tid = int(tenant_id) if tenant_id is not None else None
    if block_if_suppressed("refresh weekly summary", eid):
        return

    def _run_bg() -> None:
        from utils.db import close_thread_connections, fresh_db_connection

        close_thread_connections()
        try:
            fresh_db_connection(refresh_finished_week_for_event)(eid, tenant_id=tid)
        except Exception:  # noqa: BLE001
            logger.debug(
                "weekly_summary: async catch-up skipped event_id=%s",
                eid,
                exc_info=True,
            )
        finally:
            close_thread_connections()

    def _kick() -> None:
        from utils.cloud_tasks import enqueue

        payload: dict[str, int] = {"event_id": eid}
        if tid is not None:
            payload["tenant_id"] = tid
        if enqueue("/api/tasks/refresh-weekly-summary", payload):
            return
        if "pytest" in sys.modules:
            if getattr(settings, "WEEKLY_SUMMARY_EAGER_IN_TESTS", False):
                try:
                    refresh_finished_week_for_event(eid, tenant_id=tid)
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "weekly_summary: inline pytest catch-up skipped event_id=%s",
                        eid,
                        exc_info=True,
                    )
            return
        threading.Thread(target=_run_bg, daemon=True).start()

    if connection.in_atomic_block:
        transaction.on_commit(_kick)
    else:
        _kick()


# ─── GraphQL (Ignite staff only) ────────────────────────────────────


@strawberry.type
class WeeklyClientSummary:
    """One brand's stored draft. ``text`` is the edit when there is one,
    otherwise the draft as written."""

    id: strawberry.ID
    period: str
    week_start: str
    week_end: str
    body: str
    edited_body: str
    text: str
    status: str
    generated_at: str
    reviewed_by_name: str | None
    reviewed_at: str | None
    sent_at: str | None
    sent_by_name: str | None
    sent_to: list[str]
    row: strawberry.Private[Any] = None

    def _split(self) -> tuple[str, list[str]]:
        from recaps.client_text import split_summary

        return split_summary(self.row) if self.row is not None else (self.text, [])

    @strawberry.field
    async def brand_text(self) -> str | None:
        """What the brand reads and is emailed: ``text`` without the notes to
        staff and without lines that name an ambassador. "" when nothing is
        left; null when it could not be worked out."""
        try:
            return (await sync_to_async(self._split, thread_sensitive=True)())[0]
        except Exception:  # noqa: BLE001
            logger.exception("weekly summary brand text failed id=%s", self.id)
            return None

    async def _held_back(self) -> list[str]:
        try:
            return (await sync_to_async(self._split, thread_sensitive=True)())[1]
        except Exception:  # noqa: BLE001
            logger.exception("weekly summary held-back lines failed id=%s", self.id)
            return []

    @strawberry.field
    async def held_back(self) -> list[str]:
        """The sentences of ``text`` the brand is not given."""
        return await self._held_back()

    @strawberry.field
    async def staff_notes(self) -> list[str]:
        """``heldBack`` under the name the staff page reads."""
        return await self._held_back()


@strawberry.type
class WeeklyClientSummaryRow:
    tenant_id: strawberry.ID
    tenant_name: str
    approved_recaps: int
    # Filed that week and still waiting for review: not in the draft.
    pending_recaps: int
    # Brand contacts staff usually email (recap recipients + client users).
    suggested_recipients: list[str]
    summary: WeeklyClientSummary | None


@strawberry.type
class WeeklyClientSummaryWeek:
    # "week" or "month". For a month, week_start / week_end are its first
    # and last day.
    period: str
    week_start: str
    week_end: str
    rows: list[WeeklyClientSummaryRow]


@strawberry.type
class WeeklyClientSummaryResult:
    ok: bool
    reason: str | None
    summary: WeeklyClientSummary | None
    sent_count: int | None = None
    # A send only: the text that went to the brand, and the sentences that did
    # not. Also filled when nothing was left to send.
    brand_text: str | None = None
    held_back: list[str] = strawberry.field(default_factory=list)


def _person(user) -> str | None:
    if user is None:
        return None
    name = " ".join(
        part for part in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if part
    ).strip()
    return name or (getattr(user, "email", None) or None)


def _sent_to_list(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(e).strip() for e in raw if str(e).strip()]
    return []


def _summary_type(row) -> WeeklyClientSummary:
    return WeeklyClientSummary(
        id=strawberry.ID(f"{_ID_PREFIX}{row.id}"),
        period=row.period,
        week_start=row.week_start.isoformat(),
        week_end=row.week_end.isoformat(),
        body=row.body,
        edited_body=row.edited_body,
        text=row.edited_body.strip() or row.body,
        status=row.status,
        generated_at=row.generated_at.isoformat(),
        reviewed_by_name=_person(row.reviewed_by),
        reviewed_at=row.reviewed_at.isoformat() if row.reviewed_at else None,
        sent_at=row.sent_at.isoformat() if getattr(row, "sent_at", None) else None,
        sent_by_name=_person(getattr(row, "sent_by", None)),
        sent_to=_sent_to_list(getattr(row, "sent_to", None)),
        row=row,
    )


def _clean_recipients(raw: list[str] | None) -> tuple[list[str] | None, str | None]:
    """Deduped emails, or ``(None, reason)`` when the list is unusable."""
    clean: list[str] = []
    seen: set[str] = set()
    for item in list(raw or []):
        email = (item or "").strip()
        if not email:
            continue
        if not _EMAIL_RE.match(email):
            return None, REASON_BAD_EMAIL
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        clean.append(email)
    if not clean:
        return None, REASON_NO_RECIPIENTS
    if len(clean) > MAX_SEND_RECIPIENTS:
        return None, REASON_TOO_MANY
    return clean, None


def _suggested_recipients(tenant) -> list[str]:
    """Brand contacts for the Send modal prefill (single-tenant path)."""
    return _suggested_recipients_for_tenants([tenant]).get(
        getattr(tenant, "id", None), []
    )


def _suggested_recipients_for_tenants(tenants: list) -> dict[int, list[str]]:
    """Prefill emails per tenant: recap recipients + client-role users.

    Batches the ``TenantedUser`` lookup so ``week_rows`` does one query for
    the whole page instead of one per brand (same membership set as
    :func:`recaps.weekly_digest.client_digest_recipients`).
    """
    from events.distributor_scope import hears_about_brand
    from tenants.models import Role, TenantedUser

    out: dict[int, list[str]] = {}
    seen: dict[int, set[str]] = {}
    if not tenants:
        return out

    def _push(tenant_id: int, email: str | None) -> None:
        e = (email or "").strip()
        if not e:
            return
        key = e.lower()
        bucket = seen.setdefault(tenant_id, set())
        if key in bucket:
            return
        bucket.add(key)
        out.setdefault(tenant_id, []).append(e)

    try:
        for tenant in tenants:
            tid = getattr(tenant, "id", None)
            if tid is None:
                continue
            for e in tenant.scheduled_report_recipients():
                _push(tid, e)
        tenant_ids = [t.id for t in tenants if getattr(t, "id", None) is not None]
        if tenant_ids:
            rows = (
                TenantedUser.objects.filter(
                    hears_about_brand(),
                    tenant_id__in=tenant_ids,
                    is_active=True,
                    user__role__slug=Role.CLIENT_SLUG,
                )
                .exclude(user__email__in=["system@spark.local", "admin@spark.local"])
                .values_list("tenant_id", "user__email")
            )
            for tid, email in rows:
                _push(tid, email)
    except Exception:  # noqa: BLE001
        logger.exception("weekly summary: suggested recipients batch failed")
        return {t.id: [] for t in tenants if getattr(t, "id", None) is not None}
    return out


@strawberry.type
class TenantWeeklySummary:
    """The summary shown on a brand's dashboard. ``is_draft`` is only ever
    true for Ignite staff: a brand user is never given an unreviewed one."""

    week_start: str
    week_end: str
    text: str
    is_draft: bool
    reviewed_at: str | None


# Rows read past the ones asked for, to stand in for a week with no text left.
_SPARE_ROWS = 8


def recent_summaries(
    tenant_id: int, *, staff: bool, limit: int = 12
) -> list[TenantWeeklySummary]:
    """The newest stored weekly summaries for a brand's dashboard.

    Ignite staff get every row, drafts included, as it is stored. A brand gets
    reviewed rows only, read through ``client_text``: a note to staff is left
    out, and a week that was nothing but a note is skipped for an older one."""
    from recaps.client_text import usable_summaries
    from tenants.models import TenantWeeklySummary as Row

    cap = max(1, min(int(limit or 12), 26))
    rows = Row.objects.filter(tenant_id=tenant_id, period=PERIOD_WEEK).order_by("-week_start")
    if staff:
        shown = [(row, row.edited_body.strip() or row.body) for row in rows[:cap]]
    else:
        reviewed = rows.filter(status=Row.STATUS_REVIEWED)[: cap + _SPARE_ROWS]
        shown = usable_summaries(tenant_id, reviewed, cap)
    return [
        TenantWeeklySummary(
            week_start=row.week_start.isoformat(),
            week_end=row.week_end.isoformat(),
            text=text,
            is_draft=row.status != Row.STATUS_REVIEWED,
            reviewed_at=row.reviewed_at.isoformat() if row.reviewed_at else None,
        )
        for row, text in shown
    ]


def _dashboard_summaries(
    info: strawberry.Info, tenant_id: int, *, staff: bool, limit: int
) -> list[TenantWeeklySummary]:
    from recaps.report_types import _caller_distributor_ids

    # Written about the whole brand, and its sentences cannot be narrowed to
    # one distributor's stores.
    if _caller_distributor_ids(info, tenant_id, is_admin=staff):
        return []
    return recent_summaries(tenant_id, staff=staff, limit=limit)


def _fail(reason: str) -> WeeklyClientSummaryResult:
    return WeeklyClientSummaryResult(ok=False, reason=reason, summary=None)


async def _staff_user(info: strawberry.Info):
    """The caller when they are Ignite staff, else None. Decided from the
    database (``events.staffing_board._accessible_tenants``), never from the
    role on the request user."""
    from events.staffing_board import _accessible_tenants
    from utils.graphql.mixins import SparkGraphQLMixin

    user = await SparkGraphQLMixin().get_user(info)
    is_admin, _allowed = await _accessible_tenants(user)
    return user if is_admin else None


# The web client keys its cache on ``id`` across every type, so a bare
# row number could collide with another type's. The prefix keeps it apart.
_ID_PREFIX = "WeeklyClientSummary:"


def _row_id(raw) -> int | None:
    text = str(raw or "").strip().removeprefix(_ID_PREFIX)
    return int(text) if text.isdigit() else None


@strawberry.type
class WeeklySummaryQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_weekly_summary(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> TenantWeeklySummary | None:
        """The latest weekly summary for a brand's dashboard, or null.

        A brand user reads their own tenant whatever id is passed, and only
        a published summary, without any note to staff in it. Ignite staff
        may pass any tenant and also get the latest unreviewed draft
        (``isDraft``). Reads a stored row; never calls the model.
        """
        from recaps.report_types import _CampaignReportService

        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
            staff = await service.is_staff_caller(info)
            if await service.is_ambassador_caller(info):
                return None
        except Exception:  # noqa: BLE001
            return None
        if target is None:
            return None
        try:
            rows = await sync_to_async(_dashboard_summaries, thread_sensitive=True)(
                info, target, staff=staff, limit=1
            )
        except Exception:  # noqa: BLE001
            logger.exception("tenantWeeklySummary failed tenant=%s", target)
            return None
        return rows[0] if rows else None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_weekly_summaries(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        limit: int = 12,
    ) -> list[TenantWeeklySummary]:
        """Recent weekly summaries (newest first) for archive stepping on the
        dashboard. Brand users only ever receive reviewed rows for their own
        tenant; Ignite staff also receive drafts."""
        from recaps.report_types import _CampaignReportService

        service = _CampaignReportService()
        try:
            target = await service.resolve_target_tenant_id(info, tenant_id)
            staff = await service.is_staff_caller(info)
            if await service.is_ambassador_caller(info):
                return []
        except Exception:  # noqa: BLE001
            return []
        if target is None:
            return []
        try:
            return await sync_to_async(_dashboard_summaries, thread_sensitive=True)(
                info, target, staff=staff, limit=limit
            )
        except Exception:  # noqa: BLE001
            logger.exception("tenantWeeklySummaries failed tenant=%s", target)
            return []

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def weekly_client_summaries(
        self,
        info: strawberry.Info,
        week_start: str | None = None,
        period: str = PERIOD_WEEK,
    ) -> WeeklyClientSummaryWeek | None:
        """Every brand's draft for one week, or with ``period: "month"`` one
        month (``weekStart`` is then any day in it). Ignite staff only:
        anyone else gets null. Reads stored rows; never calls the model."""
        if await _staff_user(info) is None:
            return None
        bounds = period_bounds(period, week_start)
        if bounds is None:
            return None
        start, end = bounds

        def _build():
            return [
                WeeklyClientSummaryRow(
                    tenant_id=strawberry.ID(str(r["tenant_id"])),
                    tenant_name=r["tenant_name"],
                    approved_recaps=r["approved_recaps"],
                    pending_recaps=r["pending_recaps"],
                    suggested_recipients=list(r.get("suggested_recipients") or []),
                    summary=_summary_type(r["summary"]) if r["summary"] else None,
                )
                for r in week_rows(start, end, period)
            ]

        try:
            rows = await sync_to_async(_build, thread_sensitive=True)()
        except Exception:  # noqa: BLE001
            logger.exception("weeklyClientSummaries failed")
            return None
        return WeeklyClientSummaryWeek(
            period=period,
            week_start=start.isoformat(), week_end=end.isoformat(), rows=rows
        )


@strawberry.type
class WeeklySummaryMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def generate_weekly_client_summary(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        week_start: str,
        period: str = PERIOD_WEEK,
    ) -> WeeklyClientSummaryResult:
        """Write the draft for one brand and week, replacing any stored one
        (and its edit). Staff only. Sends nothing."""
        if await _staff_user(info) is None:
            return _fail("Not available.")
        bounds = period_bounds(period, week_start) if week_start else None
        if bounds is None:
            return _fail("Pick a week or a month.")
        try:
            tid = resolve_id_to_int(str(tenant_id).strip())
        except Exception:  # noqa: BLE001
            return _fail("Pick a brand.")
        start, end = bounds

        def _build():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=tid).exists():
                return None, "Pick a brand."
            row, reason = generate_summary_draft(tid, start, end, period)
            return (_summary_type(row) if row is not None else None), reason

        from utils.db import run_offthread

        try:
            summary, reason = await run_offthread(_build)
        except Exception:  # noqa: BLE001
            logger.exception("generateWeeklyClientSummary failed tenant=%s", tid)
            return _fail(REASON_UNAVAILABLE)
        if summary is None:
            return _fail(reason or REASON_UNAVAILABLE)
        return WeeklyClientSummaryResult(ok=True, reason=None, summary=summary)

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def save_weekly_client_summary(
        self, info: strawberry.Info, id: strawberry.ID, edited_body: str
    ) -> WeeklyClientSummaryResult:
        """Keep staff's wording. The generated draft is left as it was; an
        edit equal to the draft is stored as no edit. Staff only."""
        if await _staff_user(info) is None:
            return _fail("Not available.")
        rid = _row_id(id)
        if rid is None:
            return _fail(REASON_NOT_FOUND)
        text = (edited_body or "").strip()[:MAX_EDIT_CHARS]

        def _save():
            from tenants.models import TenantWeeklySummary

            row = (
                TenantWeeklySummary.objects.select_related("reviewed_by", "sent_by")
                .filter(id=rid)
                .first()
            )
            if row is None:
                return None
            row.edited_body = "" if text == row.body.strip() else text
            row.save(update_fields=["edited_body", "updated_at"])
            return _summary_type(row)

        summary = await sync_to_async(_save, thread_sensitive=True)()
        if summary is None:
            return _fail(REASON_NOT_FOUND)
        return WeeklyClientSummaryResult(ok=True, reason=None, summary=summary)

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_weekly_client_summary_reviewed(
        self, info: strawberry.Info, id: strawberry.ID, reviewed: bool
    ) -> WeeklyClientSummaryResult:
        """Mark a draft reviewed (recording who and when) or put it back to
        draft. Staff only. Marking it reviewed sends nothing."""
        user = await _staff_user(info)
        if user is None:
            return _fail("Not available.")
        rid = _row_id(id)
        if rid is None:
            return _fail(REASON_NOT_FOUND)

        def _save():
            from tenants.models import TenantWeeklySummary

            row = TenantWeeklySummary.objects.filter(id=rid).first()
            if row is None:
                return None
            if reviewed:
                row.status = TenantWeeklySummary.STATUS_REVIEWED
                row.reviewed_by_id = user.pk
                row.reviewed_at = timezone.now()
            else:
                row.status = TenantWeeklySummary.STATUS_DRAFT
                row.reviewed_by = None
                row.reviewed_at = None
            row.save(
                update_fields=["status", "reviewed_by", "reviewed_at", "updated_at"]
            )
            row = (
                TenantWeeklySummary.objects.select_related("reviewed_by", "sent_by")
                .filter(id=rid)
                .first()
            )
            return _summary_type(row)

        summary = await sync_to_async(_save, thread_sensitive=True)()
        if summary is None:
            return _fail(REASON_NOT_FOUND)
        return WeeklyClientSummaryResult(ok=True, reason=None, summary=summary)

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def send_weekly_client_summary(
        self,
        info: strawberry.Info,
        id: strawberry.ID,
        recipients: list[str],
        message: str | None = None,
    ) -> WeeklyClientSummaryResult:
        """Email the branded summary HTML to brand recipients. Staff only.

        Stamps ``sent_at`` / ``sent_by`` / ``sent_to`` on a successful send
        and marks the row reviewed so the brand dashboard also shows it.
        Re-sends are allowed (audit fields update to the latest send).
        """
        user = await _staff_user(info)
        if user is None:
            return _fail("Not available.")
        rid = _row_id(id)
        if rid is None:
            return _fail(REASON_NOT_FOUND)
        clean, bad = _clean_recipients(recipients)
        if clean is None:
            return _fail(bad or REASON_NO_RECIPIENTS)
        note = (message or "").strip()[:1000] or None

        def _send():
            from events.event_confirmations import public_page_base
            from recaps.client_text import split_summary
            from recaps.envelopes import WeeklyClientSummaryMailer
            from tenants.models import TenantWeeklySummary

            row = (
                TenantWeeklySummary.objects.select_related(
                    "tenant", "reviewed_by", "sent_by"
                )
                .filter(id=rid)
                .first()
            )
            if row is None:
                return _fail(REASON_NOT_FOUND)
            text, held = split_summary(row)
            if not text:
                result = _fail(REASON_ALL_HELD_BACK if held else REASON_EMPTY_BODY)
                result.held_back = held
                return result

            sender_name = _person(user) or getattr(user, "email", "") or "Ignite"
            period_label = _period_label(row.period, row.week_start, row.week_end)
            base = public_page_base()
            dashboard_url = f"{base}/" if base else None

            delivered: list[str] = []
            for recipient in clean:
                mailer = WeeklyClientSummaryMailer(
                    recipients=[recipient],
                    tenant_name=getattr(row.tenant, "name", "") or "Your brand",
                    period=row.period,
                    period_label=period_label,
                    body=text,
                    sender_name=sender_name,
                    message=note,
                    dashboard_url=dashboard_url,
                )
                try:
                    ok = mailer.send()
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "send_weekly_client_summary failed id=%s",
                        rid,
                    )
                    continue
                # False = provider rejected; None = nothing to send (skip).
                if ok is False:
                    logger.error(
                        "send_weekly_client_summary provider rejected id=%s",
                        rid,
                    )
                    continue
                if ok is None:
                    continue
                delivered.append(recipient)
            if not delivered:
                return _fail(REASON_SEND_FAILED)

            now = timezone.now()
            row.sent_at = now
            row.sent_by_id = user.pk
            # Audit only addresses that actually got the mail.
            row.sent_to = list(delivered)
            if row.status != TenantWeeklySummary.STATUS_REVIEWED:
                row.status = TenantWeeklySummary.STATUS_REVIEWED
                row.reviewed_by_id = user.pk
                row.reviewed_at = now
            row.save(
                update_fields=[
                    "sent_at",
                    "sent_by",
                    "sent_to",
                    "status",
                    "reviewed_by",
                    "reviewed_at",
                    "updated_at",
                ]
            )
            row = (
                TenantWeeklySummary.objects.select_related("reviewed_by", "sent_by")
                .filter(id=rid)
                .first()
            )
            return WeeklyClientSummaryResult(
                ok=True,
                reason=None,
                summary=_summary_type(row),
                sent_count=len(delivered),
                brand_text=text,
                held_back=held,
            )

        try:
            return await sync_to_async(_send, thread_sensitive=True)()
        except Exception:  # noqa: BLE001
            logger.exception("sendWeeklyClientSummary failed id=%s", rid)
            return _fail(REASON_SEND_FAILED)
