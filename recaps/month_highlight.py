"""Highlight of the month: a best store, a quote and a photo, picked by rule.

``monthHighlight(tenantId, month)`` for one brand and one calendar month,
by EVENT date, from approved, non-archived recaps under live requests
(:func:`recaps.explain_facts.recap_facts`). Everything is chosen here, in
code. The model chooses nothing and writes neither the quote nor a number:
it may only reword the one caption sentence, and its wording is kept only
when every number in it is one it was given (:mod:`recaps.explain_text`).

THE RULES

* Floor: fewer than :data:`MIN_MONTH_RECAPS` approved recaps in the month
  and there is no highlight. Nor is there one when neither a best store nor
  a quote can be picked.
* Best store: stores are the Account Map's (:mod:`recaps.store_places`). A
  store qualifies with at least :data:`MIN_STORE_CONSUMERS` consumers
  sampled in the month and a conversion base. The highest conversion rate
  wins; ties go to more units sold, then more consumers sampled, then the
  store key. A recap that cannot be tied to one store counts for no store.
* Quote: a whole consumer comment from the recap the store link opens
  (:func:`recaps.feedback_themes.gather_comments`: comment fields only,
  never an ambassador's notes; names, emails and phone numbers removed), at
  least :data:`MIN_QUOTE_CHARS` characters. A comment is a candidate when
  it is a general comment (not a reason to decline, not a question), holds
  a word of praise and holds no word of complaint. The longest candidate
  wins. The model may return that comment; any other wording is dropped
  and the whole comment is shown. Comments from other recaps are not used.
* Photo (:mod:`recaps.photo_picks`): a photo staff pinned, else the
  scorer's pick with the highest score, else the first photo, oldest event
  first, in a category that reads as sampling or table set-up. At each step
  the best store's recaps come before the rest of the month. Never a
  receipt or other paperwork, and never a photo staff unpinned.

No ambassador name and no cost figure is read here. Same result for staff
and for the brand.

READ-ONLY.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import re
from datetime import date

import strawberry

from utils.db import run_offthread
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

KIND = "month_highlight"
MIN_MONTH_RECAPS = 5
MIN_STORE_CONSUMERS = 30
MIN_QUOTE_CHARS = 40

_PRAISE_RE = re.compile(
    r"\b(lov(?:e|ed|es|ing)|great|delicious|favou?rite|amazing|awesome|"
    r"enjoy(?:ed|s|ing)?|tasty|refreshing|excellent|perfect|fantastic|"
    r"wonderful|impressed|obsessed|best|liked|likes|smooth|yum(?:my)?|"
    r"will (?:buy|purchase)|bought|buying)\b",
    re.IGNORECASE,
)
_COMPLAINT_RE = re.compile(
    r"\b(not|no|never|n't|dont|didnt|but|too|bad|hate[ds]?|dislike[ds]?|"
    r"expensive|pricey|bitter|bland|gross|awful|terrible|weird|strange|"
    r"confus\w+|disappoint\w+|unfortunately|however|complain\w*|worse|worst)\b"
    r"|n't\b",
    re.IGNORECASE,
)
_SAMPLING_PHOTO_RE = re.compile(r"sampl|table|set[\s-]?up|display|booth|footprint", re.I)


@strawberry.type
class HighlightStore:
    store_key: str
    name: str
    market: str
    conversion: float
    # What conversion divides by: units_sold of this many people or samples.
    conversion_base: int
    consumers: int
    units_sold: int
    recaps: int
    # The store's recap with the most units sold that month, to open.
    recap_uuid: str | None
    recap_kind: str | None
    # That recap's own counts, separate from the store totals above.
    linked_consumers: int
    linked_units_sold: int


@strawberry.type
class HighlightQuote:
    text: str
    recap_uuid: str | None
    recap_kind: str | None


@strawberry.type
class HighlightPhoto:
    url: str
    category: str
    recap_uuid: str


@strawberry.type
class MonthHighlight:
    # "2026-10"
    month: str
    # "October 2026"
    label: str
    caption: str
    # "model" or "template"
    caption_source: str
    recaps: int
    store: HighlightStore | None
    quote: HighlightQuote | None
    photo: HighlightPhoto | None


def parse_month(raw) -> tuple[date, date] | None:
    """First and last day of "YYYY-MM", or None."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", str(raw or "").strip())
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        return None
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def pick_store(facts: list[dict], store_of: dict[int, str]) -> dict | None:
    """The best store among per-recap ``facts``; ``store_of`` maps an event
    to its store key."""
    stores: dict[str, dict] = {}
    for fact in facts:
        key = store_of.get(fact["event_id"])
        if not key:
            continue
        held = stores.setdefault(
            key,
            {"key": key, "consumers": 0, "units": 0, "base": 0, "recaps": 0, "top": None},
        )
        held["recaps"] += 1
        held["consumers"] += fact["consumers"] or 0
        if fact["base"]:
            held["base"] += fact["base"]
            held["units"] += fact["units"] or 0
            top = held["top"]
            if top is None or (fact["units"] or 0, -fact["id"]) > (top["units"] or 0, -top["id"]):
                held["top"] = fact
    qualified = [
        s for s in stores.values() if s["base"] > 0 and s["consumers"] >= MIN_STORE_CONSUMERS
    ]
    if not qualified:
        return None
    for store in qualified:
        store["conversion"] = round(store["units"] / store["base"] * 100, 1)

    def _number(key: str) -> int:
        return int(key[1:]) if key[1:].isdigit() else 0

    qualified.sort(
        key=lambda s: (-s["conversion"], -s["units"], -s["consumers"], _number(s["key"]))
    )
    return qualified[0]


def pick_quote(comments, liked_quotes: list[str] | None = None):
    """The standout comment, or None. ``comments`` come newest event first."""
    from recaps.feedback_themes import KIND_GENERAL

    def _matches_liked(text: str) -> bool:
        for quote in liked_quotes or ():
            stem = quote.rstrip("…").strip()
            if stem and text.startswith(stem):
                return True
        return False

    candidates = []
    for order, comment in enumerate(comments):
        text = comment.text
        if len(text) < MIN_QUOTE_CHARS:
            continue
        if liked_quotes:
            ok = _matches_liked(text)
        else:
            ok = (
                comment.kind == KIND_GENERAL
                and bool(_PRAISE_RE.search(text))
                and not _COMPLAINT_RE.search(text)
            )
        if ok:
            candidates.append((-len(text), order, comment))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _pick_photo(
    tenant_id: int,
    start: date,
    end: date,
    preferred_ids: list[int],
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    """Staff pins first, then the scorer's picks by score, then the best
    ranked photo in a sampling or table bucket, oldest first. A blurry, dark
    or tiny one only when the month has nothing better. Within each step the
    best store's recaps come before the rest of the month. Never a photo that
    must not be featured (``recaps/photo_rank.py``), never one staff
    unpinned."""
    from django.db.models import F, Q

    from recaps.photo_gallery import _base_queryset, _image_url
    from recaps.photo_rank import (
        RANK_LAST_RESORT,
        RANK_PICK,
        RANK_PINNED,
        with_feature_rank,
    )

    base = (
        with_feature_rank(_base_queryset(tenant_id, start, end))
        .exclude(staff_pick__choice="unpinned")
        .select_related("file_recap_category", "custom_recap")
    )
    if states or chains or distributor_ids:
        from events.distributor_scope import recap_distributor_q
        from utils.graphql.territory import recap_chains_q, recap_states_q

        st_q = recap_states_q(
            states,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
        )
        if st_q is not None:
            base = base.filter(st_q)
        ch_q = recap_chains_q(
            chains,
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
        )
        if ch_q is not None:
            base = base.filter(ch_q)
        if distributor_ids:
            base = base.filter(
                recap_distributor_q(
                    distributor_ids, event_prefix="custom_recap__event__"
                )
            )
    oldest = ("custom_recap__event__date", "custom_recap_id", "id")
    by_score = (F("photo_score__score").desc(nulls_last=True), *oldest)
    sampling = Q(file_recap_category__name__iregex=_SAMPLING_PHOTO_RE.pattern)
    steps = (
        base.filter(_feature_rank=RANK_PINNED).order_by(*by_score),
        base.filter(_feature_rank=RANK_PICK).order_by(*by_score),
        base.filter(sampling, _feature_rank__lt=RANK_LAST_RESORT).order_by(
            "_feature_rank", *oldest
        ),
        base.filter(
            sampling | Q(photo_score__model_pick=True), _feature_rank=RANK_LAST_RESORT
        ).order_by(*oldest),
    )
    for step in steps:
        pools = [step.filter(custom_recap_id__in=preferred_ids)] if preferred_ids else []
        pools.append(step)
        for pool in pools:
            for f in pool[:20]:
                url = _image_url(f)
                if url:
                    return HighlightPhoto(
                        url=url,
                        category=getattr(f.file_recap_category, "name", None) or "",
                        recap_uuid=str(f.custom_recap.uuid),
                    )
    return None


def _recap_uuids(keys: set[tuple[str, int]]) -> dict[tuple[str, int], str]:
    from recaps.models import CustomRecap, Recap

    out: dict[tuple[str, int], str] = {}
    for kind, model in (("custom", CustomRecap), ("legacy", Recap)):
        ids = [pk for k, pk in keys if k == kind]
        if ids:
            for pk, uuid in model.objects.filter(id__in=ids).values_list("id", "uuid"):
                out[(kind, pk)] = str(uuid)
    return out


def _linked_counts(store: dict | None) -> tuple[int, int]:
    top = (store or {}).get("top") or {}
    return int(top.get("consumers") or 0), int(top.get("units") or 0)


def caption_draft(label: str, store: dict | None, recaps: int):
    from recaps.explain_text import Draft, n, pct, plural

    if store is None:
        template = f"{label} had {plural(recaps, 'approved recap')}."
        return Draft("caption", template, f"Month: {label}.\nApproved recaps: {n(recaps)}.")
    place = store["name"] or "One store"
    if store["market"]:
        place += f" in {store['market']}"
    linked_consumers, linked_units = _linked_counts(store)
    template = (
        f"{place} had {plural(store['recaps'], 'approved recap')} in {label}, "
        f"{n(store['consumers'])} consumers sampled and {n(store['units'])} units sold, "
        f"a {pct(store['conversion'])}% conversion on {n(store['base'])} "
        "counted for conversion. "
        f"The recap this opens sampled {n(linked_consumers)} and sold {n(linked_units)}."
    )
    facts = "\n".join(
        [
            f"Month: {label}.",
            f"Store: {place}.",
            f"Approved recaps at that store: {n(store['recaps'])}.",
            f"Its conversion rate: {pct(store['conversion'])}%.",
            f"Counted for its conversion rate: {n(store['base'])}.",
            f"Consumers sampled there: {n(store['consumers'])}.",
            f"Units sold there: {n(store['units'])}.",
            f"Consumers sampled on the recap this opens: {n(linked_consumers)}.",
            f"Units sold on the recap this opens: {n(linked_units)}.",
        ]
    )
    return Draft("caption", template, facts)


def _norm_text(text: str | None) -> str:
    return " ".join(str(text or "").split())


def whole_comment(text: str | None, comments) -> str | None:
    """The model's text when it is one whole comment, else None."""
    cleaned = _norm_text(text)
    if not cleaned:
        return None
    for comment in comments:
        if _norm_text(comment.text) == cleaned:
            return comment.text
    return None


def quote_draft(comment):
    from recaps.explain_text import Draft

    text = comment.text
    return Draft(
        "quote",
        text,
        "Return this whole comment and nothing else.\nWhole comment: " + text,
    )


def build_month_highlight(
    tenant_id: int,
    raw_month,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> MonthHighlight | None:
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    bounds = parse_month(raw_month)
    if bounds is None:
        return None
    start, end = bounds
    month = f"{start.year:04d}-{start.month:02d}"
    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {"month": month}
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    return cached_tenant_report(
        # v2: adds the store's conversion_base.
        "month_highlight_v2",
        tenant_id,
        cache_params,
        lambda: _build_month_highlight_uncached(
            tenant_id,
            start,
            end,
            month,
            states=norm_states or None,
            chains=norm_chains or None,
            distributor_ids=norm_dist or None,
        ),
        deepcopy_result=False,
        domain="core_recaps",
        # Its sentence comes from the AI service.
        share=False,
    )


def _build_month_highlight_uncached(
    tenant_id: int,
    start: date,
    end: date,
    month: str,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> MonthHighlight | None:
    from recaps import explain_text
    from recaps.explain_facts import recap_facts
    from recaps.feedback_themes import gather_comments
    from recaps.store_places import store_header, tenant_places

    facts = recap_facts(
        tenant_id,
        start,
        end,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    if len(facts) < MIN_MONTH_RECAPS:
        return None

    places = tenant_places(tenant_id)
    store = pick_store(facts, places.for_event_ids(f["event_id"] for f in facts))
    comments, _cut = gather_comments(
        tenant_id,
        start,
        end,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    linked_comments = []
    top = (store or {}).get("top")
    if top is not None:
        prefix = "C" if top["kind"] == "custom" else "L"
        linked_key = f"{prefix}{top['id']}"
        linked_comments = [c for c in comments if c.recap == linked_key]
    # The quote is from the recap the link opens, not from another store.
    chosen = pick_quote(linked_comments) if linked_comments else None
    if store is None and chosen is None:
        return None

    wanted: set[tuple[str, int]] = set()
    if store is not None and store["top"] is not None:
        wanted.add((store["top"]["kind"], store["top"]["id"]))
    if chosen is not None:
        quote_key = ("custom" if chosen.recap.startswith("C") else "legacy", int(chosen.recap[1:]))
        wanted.add(quote_key)
    uuids = _recap_uuids(wanted)

    preferred: list[int] = []
    store_type = None
    if store is not None:
        header = store_header(tenant_id, places, store["key"])
        store["name"] = header["name"]
        store["market"] = ", ".join(p for p in (header["city"], header["state"]) if p)
        store_events = {
            pk for pk, key in places.for_event_ids(f["event_id"] for f in facts).items()
            if key == store["key"]
        }
        preferred = [
            f["id"] for f in facts if f["kind"] == "custom" and f["event_id"] in store_events
        ]
        top = store["top"]
        linked_consumers, linked_units = _linked_counts(store)
        store_type = HighlightStore(
            store_key=store["key"],
            name=store["name"],
            market=store["market"],
            conversion=store["conversion"],
            conversion_base=store["base"],
            consumers=store["consumers"],
            units_sold=store["units"],
            recaps=store["recaps"],
            recap_uuid=uuids.get((top["kind"], top["id"])) if top else None,
            recap_kind=top["kind"] if top else None,
            linked_consumers=linked_consumers,
            linked_units_sold=linked_units,
        )

    label = f"{calendar.month_name[start.month]} {start.year}"
    text_scope = month
    if states or chains or distributor_ids:
        digest = hashlib.sha256(
            json.dumps(
                {"s": states or [], "c": chains or [], "d": distributor_ids or []},
                sort_keys=True,
            ).encode()
        ).hexdigest()[:16]
        text_scope = f"{month}:{digest}"
    drafts = [caption_draft(label, store, len(facts))]
    if chosen is not None:
        drafts.append(quote_draft(chosen))
    written = {item.key: item for item in explain_text.write(tenant_id, KIND, text_scope, drafts)}
    caption = written["caption"]

    quote_type = None
    if chosen is not None:
        offered = written.get("quote")
        quote_text = whole_comment(offered.text if offered else None, [chosen]) or chosen.text
        quote_type = HighlightQuote(
            text=quote_text,
            recap_uuid=uuids.get(quote_key),
            recap_kind=quote_key[0] if uuids.get(quote_key) else None,
        )
    return MonthHighlight(
        month=month,
        label=label,
        caption=caption.text,
        caption_source=caption.source,
        recaps=len(facts),
        store=store_type,
        quote=quote_type,
        photo=_pick_photo(
            tenant_id,
            start,
            end,
            preferred,
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        ),
    )


@strawberry.type
class MonthHighlightQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def month_highlight(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        month: str,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> MonthHighlight | None:
        """The highlight for a brand and a "YYYY-MM" month. Null when the
        month has too little to show, so the screen shows nothing."""
        from recaps.explain_schema import _scope

        target, _staff = await _scope(info, tenant_id)
        if target is None:
            return None

        user = getattr(getattr(info.context, "request", None), "user", None)

        def _build() -> MonthHighlight | None:
            from events.distributor_scope import user_distributor_ids

            dids = user_distributor_ids(user, target) if user is not None else None
            return build_month_highlight(
                target,
                month,
                states=states,
                chains=chains,
                distributor_ids=dids,
            )

        try:
            return await run_offthread(_build)
        except Exception as exc:  # noqa: BLE001
            logger.exception("monthHighlight failed tenant=%s: %s", target, exc)
            return None
