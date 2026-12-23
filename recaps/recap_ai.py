"""Per-recap feedback tags and the ops reviewer summary.

Two jobs, both off the page-view path for the model:

* :func:`extract_recap_feedback` runs when a recap is submitted (ops, or
  walk-up in the check-in finishing job). It reads the verbatim
  consumer-feedback / notes already stored on the recap and, when there is
  enough text and an API key, stores structured
  tags. It never rewrites the BA's fields. Quotes and competitor names that
  are not in the source text are dropped. Thin text stores nothing.

* :func:`reviewer_summary` is the admin recap-detail read. The note is
  prepared after filing (:func:`prepare_recap_ai`) and saved with a hash of
  what was filed; while that matches it is returned as-is. Once the recap
  changes, the note is written again. Rule-check labels come from
  :func:`recaps.recap_quality.deterministic_quality_flags` — no score is
  produced here. Numbers in model prose that were not filed are replaced
  with a fact-sheet sentence.

Neither path approves, rejects, archives, or edits metrics. Neither path
changes how sampled / reach / handed-out KPIs are computed. The extract is
shaped so a later tenant-sentiment refresh can read it; that card is not
rewired here.

A missing ``OPENAI_API_KEY`` skips the model quietly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from datetime import datetime

import strawberry
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from recaps.recap_quality import (
    _CUSTOM_FEEDBACK_NAME_RE,
    _is_blank,
    deterministic_quality_flags,
)
from recaps.saved_text import SENTENCE_END_RE, tags_wait
from recaps.shared_answers import is_private_label
from utils.ai_text import (
    AiUnavailable,
    generate_json,
    generate_multi_vision_json,
    moderate_content,
)
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
)

logger = logging.getLogger(__name__)

MIN_FEEDBACK_CHARS = 40
MAX_THEMES = 5
MAX_COMPETITORS = 8
MAX_OBJECTIONS = 5
MAX_QUOTES = 3
MAX_NOTE_CHARS = 240
MAX_SUMMARY_CHARS = 700
MAX_QUESTION_CHARS = 280
REDO_WAIT_SECONDS = 600

_PURCHASE_INTENT = ("likely", "unlikely", "mixed", "not_stated")
_INTENT_CUES = re.compile(
    r"\b(buy|bought|purchase|purchasing|price|pricey|expensive|cheap|"
    r"take home|not interested|won't buy|will buy|willing)\b",
    re.IGNORECASE,
)
_EXTRA_NOTE_RE = re.compile(
    r"competitor|objection|purchase|why they|what they drink|drinks?",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_IMAGE_EXT_RE = re.compile(r"\.(jpe?g|png|webp|gif|heic|heif)(\?|$)", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z]{4,}")
_STOPWORDS = frozenset(
    """
    this that with from they them were been have what when your about into
    just like really very more some than then their there would could should
    consumers people product brand taste said says very good nice great
    really thing things other another
    """.split()
)

_EXTRACT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "themes",
        "competitor_products",
        "objections",
        "purchase_intent",
        "quotes",
    ],
    "properties": {
        "themes": {
            "type": "array",
            "maxItems": MAX_THEMES,
            "items": {"type": "string"},
        },
        "competitor_products": {
            "type": "array",
            "maxItems": MAX_COMPETITORS,
            "items": {"type": "string"},
        },
        "objections": {
            "type": "array",
            "maxItems": MAX_OBJECTIONS,
            "items": {"type": "string"},
        },
        "purchase_intent": {"type": "string", "enum": list(_PURCHASE_INTENT)},
        "quotes": {
            "type": "array",
            "maxItems": MAX_QUOTES,
            "items": {"type": "string"},
        },
    },
}

_SUMMARY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["what_happened", "follow_up_question"],
    "properties": {
        "what_happened": {"type": "string"},
        "follow_up_question": {"type": "string"},
    },
}

_EXTRACT_SYSTEM = (
    "You extract structured tags from REAL field-recap notes. Use ONLY the "
    "verbatim text in the user message. If a category is not supported by "
    "that text, return an empty list (or purchase_intent=not_stated). Never "
    "invent a theme, competitor, objection, or quote. Every quote and every "
    "competitor product name MUST be copied from the notes. Themes and "
    "objections must use words that appear in the notes. Do not rewrite the "
    "notes and do not add numbers."
)

_SUMMARY_SYSTEM = (
    "You write a short ops review note for one filed field-marketing recap. "
    "Use ONLY the filed facts in the user message. Do not invent numbers, "
    "venues, people, samples, or quotes. Do not compute a score. Do not "
    "approve, reject, or archive. what_happened is 2-3 factual sentences. "
    "follow_up_question is one question a reviewer could send the BA, "
    "grounded in a blank or a rule check when one is listed."
)


def _collapse(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(str(text).split()).strip()


def _norm_num(token: str) -> str:
    if "." in token:
        token = token.rstrip("0").rstrip(".")
    stripped = token.lstrip("0")
    return stripped or "0"


def _numbers_in(text: str) -> set[str]:
    return {_norm_num(match) for match in _NUMBER_RE.findall(text or "")}


def _numbers_allowed(text: str, allowed: set[str]) -> bool:
    return _numbers_in(text).issubset(allowed)


def _verbatim_span(needle: str, haystack: str) -> str | None:
    cleaned = _collapse(needle)
    source = _collapse(haystack)
    if len(cleaned) < 2 or not source:
        return None
    idx = source.lower().find(cleaned.lower())
    if idx < 0:
        return None
    return source[idx : idx + len(cleaned)]


def _grounded_label(label: str, source: str) -> str | None:
    """Keep a short tag only when a content word from it is in the notes."""
    cleaned = _collapse(label)
    if not cleaned or len(cleaned) > 80:
        return None
    if _verbatim_span(cleaned, source):
        return cleaned
    source_words = set(_WORD_RE.findall(source.lower()))
    words = [
        word
        for word in _WORD_RE.findall(cleaned.lower())
        if word not in _STOPWORDS
    ]
    if words and all(word in source_words for word in words):
        return cleaned
    return None


def _dedupe(items: list[str], limit: int) -> list[str]:
    seen: set[str] = set()
    kept: list[str] = []
    for item in items:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
        if len(kept) >= limit:
            break
    return kept


def _api_key_configured() -> bool:
    return bool((getattr(settings, "OPENAI_API_KEY", "") or "").strip())


def _snippets_by_recap(
    recap_ids, is_custom: bool, *, include_private: bool = False
) -> dict[int, list[str]]:
    """``{recap id: [consumer feedback and notes as typed]}``. Does not include
    demographics. A question about the ambassador or marked internal is left
    out, so it is not quoted and not sent to the model; ``include_private`` is
    for text only Ignite staff read."""
    from django.db.models import Q

    from recaps.models import AccountFeedback, ConsumerFeedback, CustomFieldValue, Recap
    from recaps.tenant_sentiment import _CUSTOM_FEEDBACK_NAME_IREGEX

    ids = [int(pk) for pk in recap_ids]
    texts: dict[int, list[str]] = {}

    def add(recap_id: int, *values) -> None:
        for value in values:
            if not _is_blank(value):
                texts.setdefault(recap_id, []).append(str(value).strip())

    if not ids:
        return texts
    if is_custom:
        for recap_id, name, value in (
            CustomFieldValue.objects.filter(custom_recap_id__in=ids)
            .filter(
                Q(custom_field__name__iregex=_CUSTOM_FEEDBACK_NAME_IREGEX)
                | Q(custom_field__name__iregex=_EXTRA_NOTE_RE.pattern)
            )
            .order_by("id")
            .values_list("custom_recap_id", "custom_field__name", "value")
        ):
            label = name or ""
            if is_private_label(label) and not include_private:
                continue
            if _CUSTOM_FEEDBACK_NAME_RE.search(label) or _EXTRA_NOTE_RE.search(label):
                add(recap_id, value)
        return texts

    for recap_id, *values in (
        ConsumerFeedback.objects.filter(recap_id__in=ids)
        .order_by("id")
        .values_list(
            "recap_id", "quotes", "positive_stories", "feedback", "reasons_to_decline"
        )
    ):
        add(recap_id, *values)
    for recap_id, *values in (
        AccountFeedback.objects.filter(recap_id__in=ids)
        .order_by("id")
        .values_list("recap_id", "feedback", "do_differently_feedback")
    ):
        add(recap_id, *values)
    for recap_id, value in Recap.objects.filter(id__in=ids).values_list(
        "id", "competitive_presence"
    ):
        add(recap_id, value)
    return texts


def _feedback_snippets(
    recap_id: int, is_custom: bool, *, include_private: bool = False
) -> list[str]:
    """One recap's part of :func:`_snippets_by_recap`."""
    return _snippets_by_recap(
        [recap_id], is_custom, include_private=include_private
    ).get(int(recap_id), [])


def _source_hash(snippets: list[str]) -> str:
    blob = "\n".join(_collapse(text) for text in snippets)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def comment_hashes(recap_ids: list[int], is_custom: bool) -> dict[int, str]:
    """The hash of each recap's comments as they are now. A saved read whose
    ``feedback_source_hash`` differs is of comments that were since changed."""
    return {
        recap_id: _source_hash(snippets)
        for recap_id, snippets in _snippets_by_recap(recap_ids, is_custom).items()
    }


def _clean_extract(raw: dict | None, source: str) -> dict | None:
    if not isinstance(raw, dict):
        return None
    themes = _dedupe(
        [
            kept
            for item in raw.get("themes") or []
            if isinstance(item, str)
            for kept in [_grounded_label(item, source)]
            if kept
        ],
        MAX_THEMES,
    )
    competitors = _dedupe(
        [
            span
            for item in raw.get("competitor_products") or []
            if isinstance(item, str)
            for span in [_verbatim_span(item, source)]
            if span
        ],
        MAX_COMPETITORS,
    )
    objections = _dedupe(
        [
            kept
            for item in raw.get("objections") or []
            if isinstance(item, str)
            for kept in [_grounded_label(item, source)]
            if kept
        ],
        MAX_OBJECTIONS,
    )
    quotes = _dedupe(
        [
            span
            for item in raw.get("quotes") or []
            if isinstance(item, str)
            for span in [_verbatim_span(item, source)]
            if span and len(span) >= 8
        ],
        MAX_QUOTES,
    )
    intent = raw.get("purchase_intent")
    if intent not in ("likely", "unlikely", "mixed"):
        intent = None
    elif not _INTENT_CUES.search(source):
        intent = None
    if not themes and not competitors and not objections and not quotes and not intent:
        return None
    return {
        "themes": themes,
        "competitor_products": competitors,
        "objections": objections,
        "purchase_intent": intent,
        "quotes": quotes,
    }


def _said(label: str, sentences: list[set[str]]) -> bool:
    """One sentence has all the words of ``label``. Words from two sentences say
    something nobody wrote."""
    words = {
        word
        for word in re.findall(r"[^\W_]+", label.casefold())
        if len(word) > 2 and word not in _STOPWORDS
    }
    return any(words <= sentence for sentence in sentences)


def client_extracts(
    saved: dict[int, tuple[dict, str]], is_custom: bool
) -> dict[int, dict]:
    """``{recap id: tags}`` a brand may read, from ``{recap id: (feedback_extract,
    feedback_source_hash)}``. The tags were made when the recap was filed. Where
    the comments have changed since, or a question is now private, only what the
    comments still say is kept."""
    said = _snippets_by_recap(saved, is_custom)
    out: dict[int, dict] = {}
    for recap_id, (extract, digest) in saved.items():
        snippets = said.get(int(recap_id), [])
        if digest and digest == _source_hash(snippets):
            out[recap_id] = extract
            continue
        source = _collapse(" ".join(snippets))
        kept = _clean_extract(extract, source)
        if kept is None:
            continue
        sentences = [
            set(re.findall(r"[^\W_]+", sentence.casefold()))
            for snippet in snippets
            for sentence in SENTENCE_END_RE.split(snippet)
        ]
        for key in ("themes", "objections"):
            kept[key] = [label for label in kept[key] if _said(label, sentences)]
        # A single word for the whole comment: no text can show it still holds.
        kept["purchase_intent"] = None
        if any(kept.values()):
            out[recap_id] = kept
    return out


def _save_extract(recap_id: int, is_custom: bool, digest: str, payload: dict | None) -> None:
    from recaps.models import RecapAiReview

    row, _created = RecapAiReview.objects.get_or_create(
        recap_id=recap_id,
        is_custom=is_custom,
    )
    row.feedback_extract = payload
    row.feedback_source_hash = digest
    row.extracted_at = timezone.now()
    row.save(
        update_fields=["feedback_extract", "feedback_source_hash", "extracted_at"]
    )


def drop_outdated_read(recap_id: int, is_custom: bool, digest: str) -> None:
    """Forget what was read from comments that were since removed or changed.
    ``digest`` is the current comments' hash, ``""`` when too short to read."""
    row = _load_summary_row(recap_id, is_custom)
    if row is None or row.feedback_extract is None:
        return
    if not digest or row.feedback_source_hash != digest:
        _save_extract(recap_id, is_custom, "", None)


def feedback_state(recap_id: int, is_custom: bool) -> tuple[str, str, str]:
    """``(state, notes, hash)`` for one recap's comments. No model call.

    * ``thin`` — too little text to read
    * ``unchanged`` — these exact notes were read and tags were saved
    * ``empty`` — these exact notes were read and nothing was saved from them
    * ``waiting`` — never read, or changed since they were
    """
    from recaps.models import RecapAiReview

    snippets = _feedback_snippets(int(recap_id), bool(is_custom))
    source = _collapse(" ".join(snippets))
    if len(source) < MIN_FEEDBACK_CHARS:
        return "thin", source, ""
    digest = _source_hash(snippets)
    row = RecapAiReview.objects.filter(recap_id=recap_id, is_custom=is_custom).first()
    if row is None or not row.extracted_at or row.feedback_source_hash != digest:
        return "waiting", source, digest
    return ("empty" if row.feedback_extract is None else "unchanged"), source, digest


def extract_recap_feedback(
    recap_id: int, is_custom: bool, *, retry_empty: bool = False
) -> str:
    """Extract tags for one submitted recap. Never raises. Never edits metrics.

    Returns what happened: ``saved``, ``changed`` (someone edited the notes
    during the call, so the new ones are read next time), ``unavailable`` (the
    AI service gave no answer, so nothing is stored and the notes are read next
    time), or why nothing was sent (``thin``, ``unchanged``, ``empty``, ``off``, ``held``,
    ``failed``). ``retry_empty`` reads notes again that gave nothing before.
    """
    try:
        state, source, digest = feedback_state(recap_id, is_custom)
        if state in ("thin", "waiting"):
            drop_outdated_read(int(recap_id), bool(is_custom), digest)
    except Exception:
        logger.warning("recap feedback extract failed to load recap=%s", recap_id)
        return "failed"
    if state != "waiting" and not (retry_empty and state == "empty"):
        return state
    if not _api_key_configured():
        return "off"

    try:
        mod = moderate_content(text=source[:4000])
        if mod.get("flagged"):
            logger.info(
                "recap feedback extract skipped due to moderation recap=%s cats=%s",
                recap_id,
                mod.get("categories"),
            )
            return "held"
    except Exception:  # noqa: BLE001 — fail open
        pass

    try:
        raw = generate_json(
            _EXTRACT_SYSTEM,
            "NOTES:\n" + source[:4000],
            schema=_EXTRACT_SCHEMA,
            max_tokens=600,
            service_tier="flex",
        )
    except AiUnavailable:
        return "unavailable"
    except Exception:
        logger.warning("recap feedback extract model failed recap=%s", recap_id)
        return "unavailable"
    if raw is None:
        # generate_json answers None when the call itself failed (no credit,
        # timeout). Saving that as "read, nothing found" would skip these
        # notes for good.
        return "unavailable"
    payload = _clean_extract(raw, source)
    try:
        now, _notes, now_digest = feedback_state(int(recap_id), bool(is_custom))
        if now_digest != digest:
            # The edit starts a reading of its own, which can finish first.
            if now not in ("unchanged", "empty"):
                tags_wait(int(recap_id), bool(is_custom))
            return "changed"
        _save_extract(int(recap_id), bool(is_custom), digest, payload)
    except Exception:
        logger.warning("recap feedback extract save failed recap=%s", recap_id)
        return "failed"
    return "saved"


def schedule_recap_feedback_extract(recap_id: int, is_custom: bool) -> None:
    """Queue extraction. Inline when Redis is unset (Cloud Run). Never raises."""
    from utils.queues import Queues

    try:
        Queues().default.add(extract_recap_feedback, int(recap_id), bool(is_custom))
    except Exception:
        logger.warning("recap feedback extract enqueue failed recap=%s", recap_id)
        try:
            extract_recap_feedback(int(recap_id), bool(is_custom))
        except Exception:
            logger.warning("recap feedback extract inline failed recap=%s", recap_id)


def kick_recap_feedback_extract(recap_id: int, is_custom: bool) -> None:
    """Submit hook. Failures never fail the recap save."""
    try:
        schedule_recap_feedback_extract(recap_id, is_custom)
    except Exception:
        logger.warning("recap feedback extract kick failed recap=%s", recap_id)
    start_recap_ai(recap_id, is_custom)


def prepare_recap_ai(recap_id: int, is_custom: bool) -> None:
    """Read the comments, then have the review note ready. Never raises.

    Background work. The note is written only for a recap still waiting on
    review. Comments and a note that still match the recap are left alone, so
    running this again costs nothing.
    """
    extract_recap_feedback(recap_id, is_custom)
    try:
        if _api_key_configured() and _needs_review(int(recap_id), bool(is_custom)):
            reviewer_summary(recap_id, is_custom, generate=True, background=True)
    except Exception:
        logger.warning("recap review note prepare failed recap=%s", recap_id)


def start_recap_ai(recap_id: int, is_custom: bool, *, comments_only: bool = False) -> None:
    """:func:`prepare_recap_ai` on a thread nobody waits for. Never raises.
    ``comments_only`` skips the review note, for an edit by staff."""
    job = extract_recap_feedback if comments_only else prepare_recap_ai

    def _go() -> None:
        from utils.db import fresh_db_connection

        threading.Thread(
            target=fresh_db_connection(job),
            args=(int(recap_id), bool(is_custom)),
            daemon=True,
        ).start()

    try:
        if _api_key_configured():
            transaction.on_commit(_go)
    except Exception:
        logger.warning("recap review note start failed recap=%s", recap_id)


def _redo_note_soon(recap_id: int, is_custom: bool) -> None:
    """Staff opened a waiting recap whose saved note is out of date. At most
    one try every ten minutes, so an AI outage is not hit on every open."""
    if cache.add(f"recap-note-redo:{int(is_custom)}:{recap_id}", 1, REDO_WAIT_SECONDS):
        start_recap_ai(recap_id, is_custom)


def _image_ids(files, attr: str) -> list[int]:
    return [
        row.id
        for row in files
        if _IMAGE_EXT_RE.search(str(getattr(row, attr, "") or ""))
    ]


def _person_name(user) -> str:
    if user is None:
        return ""
    name = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
    return name or (getattr(user, "email", "") or "")


def _when_label(value) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if value is None:
        return ""
    return str(value)[:10]


class _ReviewFacts:
    def __init__(self) -> None:
        self.exists = False
        self.approved = False
        self.archived = False
        self.name = ""
        self.venue = ""
        self.when = ""
        self.ba = ""
        self.metrics: list[tuple[str, str]] = []
        self.photo_count = 0
        # For the page staff read, and the same without private questions for
        # the model. ``field_lines`` only go to the model.
        self.notes_preview = ""
        self.model_notes = ""
        self.field_lines: list[str] = []
        self.extra_flags: list[dict] = []
        # Changes when what was filed changes: numbers, answers, comments,
        # store, date, ambassador, photos. Not on approval or a new flag.
        self.source_hash = ""


def _filed_hash(facts: _ReviewFacts, notes: list[str], photo_ids: list[int]) -> str:
    # Sorted, because the rows come back in no fixed order.
    filed = [
        facts.name,
        facts.venue,
        facts.when,
        facts.ba,
        sorted(facts.metrics),
        sorted(facts.field_lines),
        sorted(notes),
        sorted(photo_ids),
    ]
    return hashlib.sha256(json.dumps(filed).encode("utf-8")).hexdigest()


def _add_metric(facts: _ReviewFacts, label: str, value) -> None:
    if value is None or value == "":
        return
    facts.metrics.append((label, str(value)))


def _load_review_facts(recap_id: int, is_custom: bool) -> _ReviewFacts:
    from recaps.models import CustomRecap, Recap

    facts = _ReviewFacts()
    if is_custom:
        recap = (
            CustomRecap.objects.filter(id=recap_id)
            .select_related(
                "event",
                "event__retailer",
                "retailer",
                "ambassador__user",
                "location",
            )
            .first()
        )
        if recap is None:
            return facts
        facts.exists = True
        facts.approved = bool(recap.approved)
        facts.archived = recap.archived_at is not None
        facts.name = _collapse(recap.name)
        retailer = recap.retailer or getattr(recap.event, "retailer", None)
        facts.venue = _collapse(getattr(retailer, "name", "") or "")
        facts.when = _when_label(getattr(recap.event, "date", None))
        facts.ba = _collapse(recap.external_ba_name or "") or _person_name(
            getattr(recap.ambassador, "user", None) if recap.ambassador_id else None
        )
        _add_metric(facts, "Engagements", recap.total_engagements)
        from recaps.models import CustomFieldValue, CustomRecapFile, CustomRecapProductSample

        photo_ids = _image_ids(CustomRecapFile.objects.filter(custom_recap=recap), "url")

        for name, value in CustomFieldValue.objects.filter(
            custom_recap=recap
        ).values_list("custom_field__name", "value"):
            text = _collapse(value)
            if not text or text.lower().startswith("http") or len(text) > 500:
                continue
            if is_private_label(name):
                continue
            facts.field_lines.append(f"{_collapse(name) or 'Field'}: {text[:MAX_NOTE_CHARS]}")
        for sample in CustomRecapProductSample.objects.filter(
            custom_recap=recap
        ).select_related("product"):
            product = getattr(sample.product, "name", "") or "Product"
            facts.field_lines.append(f"Sampled {product}: {sample.quantity}")
        flags = _collapse(getattr(recap, "data_quality_flags", "") or "")
        if flags:
            facts.extra_flags.append(
                {
                    "code": "data_quality",
                    "label": flags[:240],
                    "severity": "high",
                }
            )
    else:
        recap = (
            Recap.objects.filter(id=recap_id)
            .select_related("event", "event__retailer", "retailer", "ambassador__user")
            .first()
        )
        if recap is None:
            return facts
        facts.exists = True
        facts.approved = bool(recap.approved)
        facts.archived = recap.archived_at is not None
        facts.name = _collapse(recap.name)
        retailer = recap.retailer or getattr(recap.event, "retailer", None)
        facts.venue = _collapse(getattr(retailer, "name", "") or "")
        facts.when = _when_label(getattr(recap.event, "date", None))
        facts.ba = _collapse(recap.external_ba_name or "") or _person_name(
            getattr(recap.ambassador, "user", None) if recap.ambassador_id else None
        )
        _add_metric(facts, "Engagements", recap.total_engagements)
        _add_metric(facts, "Products sold", recap.products_sold)
        _add_metric(facts, "Cans sold", recap.total_cans_sold)
        _add_metric(facts, "Packs sold", recap.total_packs_sold)
        if recap.account_spend_amount is not None:
            _add_metric(facts, "Account spend", recap.account_spend_amount)
        from recaps.models import ConsumerEngagements, ProductSamples, RecapFile

        photo_ids = _image_ids(RecapFile.objects.filter(recap=recap), "file")
        for row in ConsumerEngagements.objects.filter(recap=recap):
            _add_metric(facts, "Consumers reached", row.total_consumer)
            _add_metric(facts, "Willing to purchase", row.willing_to_purchase_consumers)
        for sample in ProductSamples.objects.filter(recap=recap).select_related("product"):
            product = getattr(sample.product, "name", "") or "Product"
            facts.field_lines.append(f"Sampled {product}: {sample.quantity}")
        if not _is_blank(recap.traffic_description):
            facts.field_lines.append(f"Traffic: {_collapse(recap.traffic_description)}")
        if not _is_blank(recap.competitive_presence):
            facts.field_lines.append(
                f"Competitive presence: {_collapse(recap.competitive_presence)}"
            )

    facts.photo_count = len(photo_ids)
    snippets = _feedback_snippets(recap_id, is_custom, include_private=True)
    facts.notes_preview = _collapse(" ".join(snippets))[:MAX_NOTE_CHARS]
    facts.model_notes = (
        _collapse(" ".join(_feedback_snippets(recap_id, is_custom)))[:MAX_NOTE_CHARS]
        if is_custom
        else facts.notes_preview
    )
    facts.source_hash = _filed_hash(facts, snippets, photo_ids)
    return facts


def _fact_sheet(facts: _ReviewFacts, flags: list[dict]) -> str:
    lines = [f"Title: {facts.name or 'Recap'}"]
    if facts.venue:
        lines.append(f"Venue: {facts.venue}")
    if facts.when:
        lines.append(f"Date: {facts.when}")
    if facts.ba:
        lines.append(f"BA: {facts.ba}")
    for label, value in facts.metrics:
        lines.append(f"{label}: {value}")
    lines.append(f"Photos on file: {facts.photo_count}")
    for line in facts.field_lines[:24]:
        lines.append(line)
    if facts.model_notes:
        lines.append(f"BA notes verbatim: {facts.model_notes}")
    if flags:
        lines.append("Rule checks:")
        for flag in flags:
            lines.append(f"- {flag.get('label') or ''}")
    else:
        lines.append("Rule checks: none")
    return "\n".join(lines)


def _rules_what_happened(facts: _ReviewFacts) -> str:
    bits = []
    where = " · ".join(part for part in (facts.venue, facts.when) if part)
    title = facts.name or "This recap"
    bits.append(f"{title} — {where}." if where else f"{title}.")
    if facts.ba:
        bits.append(f"Filed by {facts.ba}.")
    for label, value in facts.metrics:
        bits.append(f"{label}: {value}.")
    bits.append(f"Photos on file: {facts.photo_count}.")
    if facts.notes_preview:
        bits.append(f"BA notes (verbatim): {facts.notes_preview}")
    return " ".join(bits)[:MAX_SUMMARY_CHARS]


def _rules_question(flags: list[dict]) -> str:
    if flags:
        label = _collapse(flags[0].get("label") or "")
        if label:
            return f"Can you clarify this for the recap: {label}"[:MAX_QUESTION_CHARS]
    return "Anything else from this stop the client should know?"


def _live_flags(recap_id: int, is_custom: bool, facts: _ReviewFacts) -> list[dict]:
    flags = []
    for flag in deterministic_quality_flags(recap_id, is_custom=is_custom):
        if not isinstance(flag, dict):
            continue
        label = _collapse(flag.get("label") or "")
        if not label:
            continue
        severity = flag.get("severity")
        if severity not in ("high", "medium", "low"):
            severity = "low"
        flags.append(
            {
                "code": str(flag.get("code") or "rule"),
                "label": label,
                "severity": severity,
            }
        )
    flags.extend(facts.extra_flags)
    rank = {"high": 0, "medium": 1, "low": 2}
    flags.sort(key=lambda item: rank.get(item["severity"], 9))
    return flags


def _load_extract(recap_id: int, is_custom: bool) -> dict | None:
    from recaps.models import RecapAiReview

    row = RecapAiReview.objects.filter(recap_id=recap_id, is_custom=is_custom).first()
    if row is None or not isinstance(row.feedback_extract, dict):
        return None
    return row.feedback_extract


def _load_summary_row(recap_id: int, is_custom: bool):
    from recaps.models import RecapAiReview

    return RecapAiReview.objects.filter(recap_id=recap_id, is_custom=is_custom).first()


def _save_summary(recap_id: int, is_custom: bool, payload: dict) -> None:
    from recaps.models import RecapAiReview

    row, _created = RecapAiReview.objects.get_or_create(
        recap_id=recap_id,
        is_custom=is_custom,
    )
    row.summary = payload
    row.summarized_at = timezone.now()
    row.save(update_fields=["summary", "summarized_at"])


_VISUAL_QA_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["visual_qa_notes", "duplicate_photo_suspected"],
    "properties": {
        "visual_qa_notes": {
            "type": "array",
            "items": {"type": "string"},
        },
        "duplicate_photo_suspected": {"type": "boolean"},
    },
}

_VISUAL_QA_SYSTEM = (
    "You review up to 4 field-marketing recap photos together for an ops reviewer. "
    "Do NOT describe or identify any people. Focus only on: table setup visibility, "
    "product/branding visibility, shelf stock alignment with the filed summary, "
    "photo sharpness/lighting, and whether any two photos look duplicated or recycled. "
    "Return 1-3 short, factual bullet notes in visual_qa_notes (each <= 110 chars)."
)


def _prefetch_visual_qa_urls(recap_id: int, is_custom: bool) -> list[str]:
    """Load candidate photo URLs on the caller thread before spawning worker threads."""
    if not (getattr(settings, "GS_BUCKET_NAME", "") or "").strip():
        return []
    try:
        from recaps.models import CustomRecapFile, RecapFile

        if is_custom:
            return list(
                CustomRecapFile.objects.filter(custom_recap_id=recap_id)
                .order_by("id")
                .values_list("url", flat=True)[:8]
            )
        return list(
            RecapFile.objects.filter(recap_id=recap_id)
            .order_by("id")
            .values_list("file", flat=True)[:8]
        )
    except Exception:  # noqa: BLE001
        return []


def _run_holistic_visual_qa_and_moderation(
    recap_id: int,
    is_custom: bool,
    sheet: str,
    *,
    photo_urls: list[str] | None = None,
) -> tuple[list[str], list[str], str]:
    """Optional multi-image visual QA + free moderation check on recap photos & text."""
    from concurrent.futures import ThreadPoolExecutor

    visual_notes: list[str] = []
    mod_flags: list[str] = []
    safety_warning = ""

    # 1. Free text moderation on the filed recap sheet
    try:
        t_mod = moderate_content(text=sheet[:4000])
        if t_mod.get("flagged"):
            mod_flags.extend(t_mod.get("categories") or ["text_flagged"])
    except Exception:  # noqa: BLE001
        pass

    # 2. Fetch up to 4 downscaled recap photos in parallel when GCS is configured
    images: list[tuple[bytes, str]] = []
    if (getattr(settings, "GS_BUCKET_NAME", "") or "").strip():
        try:
            from recaps.pdf import downscale_image_bytes
            from utils.gcs import download_blob_bytes
            from utils.stored_links import recap_file_key

            urls = (
                photo_urls
                if photo_urls is not None
                else _prefetch_visual_qa_urls(recap_id, is_custom)
            )
            blobs: list[str] = []
            for u in urls:
                if len(blobs) >= 4:
                    break
                if not u or not _IMAGE_EXT_RE.search(str(u)):
                    continue
                blob = recap_file_key(str(u))
                if blob:
                    blobs.append(blob)

            def _fetch_photo(blob_name: str) -> tuple[bytes, str] | None:
                try:
                    raw_b = download_blob_bytes(blob_name)
                    if not raw_b:
                        return None
                    small = downscale_image_bytes(raw_b, max_dim=768, quality=72) or raw_b
                    return (small, "image/jpeg")
                except Exception:  # noqa: BLE001
                    return None

            if len(blobs) == 1:
                one = _fetch_photo(blobs[0])
                if one is not None:
                    images.append(one)
            elif blobs:
                with ThreadPoolExecutor(max_workers=min(4, len(blobs))) as pool:
                    for item in pool.map(_fetch_photo, blobs):
                        if item is not None:
                            images.append(item)
        except Exception:  # noqa: BLE001
            logger.debug("holistic visual qa photo fetch skipped recap=%s", recap_id)

    # 3. Free image moderation on sampled photos (in parallel when >= 2)
    sample_imgs = images[:2]
    if len(sample_imgs) == 1:
        try:
            i_mod = moderate_content(
                image_bytes=sample_imgs[0][0], content_type=sample_imgs[0][1]
            )
            if i_mod.get("flagged"):
                for c in i_mod.get("categories") or ["image_flagged"]:
                    if c not in mod_flags:
                        mod_flags.append(c)
        except Exception:  # noqa: BLE001
            pass
    elif sample_imgs:
        def _mod_img(pair: tuple[bytes, str]) -> dict | None:
            try:
                return moderate_content(image_bytes=pair[0], content_type=pair[1])
            except Exception:  # noqa: BLE001
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            for i_mod in pool.map(_mod_img, sample_imgs):
                if isinstance(i_mod, dict) and i_mod.get("flagged"):
                    for c in i_mod.get("categories") or ["image_flagged"]:
                        if c not in mod_flags:
                            mod_flags.append(c)

    if mod_flags:
        safety_warning = (
            "Safety screening flagged content ("
            + ", ".join(mod_flags[:4])
            + ") — review photos and notes before approving for client view."
        )

    # 4. Multi-image holistic visual QA (single Responses API call)
    if images:
        try:
            v_res = generate_multi_vision_json(
                _VISUAL_QA_SYSTEM,
                "RECAP CONTEXT:\n" + sheet[:1500],
                images=images,
                schema=_VISUAL_QA_SCHEMA,
                max_tokens=320,
                small=True,
                detail="low",
                service_tier="flex",
                timeout=18.0,
            )
            if isinstance(v_res, dict):
                for note in v_res.get("visual_qa_notes") or []:
                    clean = _collapse(str(note))[:140]
                    if clean and clean not in visual_notes:
                        visual_notes.append(clean)
                if v_res.get("duplicate_photo_suspected"):
                    dup = "Possible duplicate or repeated photos detected across the set."
                    if dup not in visual_notes:
                        visual_notes.insert(0, dup)
        except Exception:  # noqa: BLE001
            logger.debug("holistic visual qa skipped recap=%s", recap_id)

    return visual_notes[:4], mod_flags[:6], safety_warning


def _note_state(saved: dict | None, source_hash: str, waiting: bool) -> str:
    """``none``, ``current`` or ``stale`` for a saved note.

    Notes saved before the hash existed can't be compared. While the recap is
    ``waiting`` for review the model's own prose counts as stale, so it is
    written again once; after review it stays. The plain facts saved after a
    failed call count as no note, so it can be written now.
    """
    if not saved or not _collapse(str(saved.get("what_happened") or "")):
        return "none"
    saved_hash = saved.get("source_hash")
    if not saved_hash:
        if saved.get("source") != "model":
            return "none"
        return "stale" if waiting else "current"
    return "current" if saved_hash == source_hash else "stale"


def _photo_notes(recap_id: int, is_custom: bool) -> list[dict]:
    """"Not seen in photos", for the reviewer only. Read live, because photos
    are tagged after the note is written. Never sent to the model."""
    from recaps.recap_review_checks import not_seen_in_photos

    note = not_seen_in_photos(recap_id) if is_custom else None
    return [note] if note else []


def _compose_summary(
    recap_id: int, is_custom: bool, *, generate: bool, background: bool = False
) -> dict | None:
    """Build the reviewer payload. ``generate`` may call the model once.

    A note that no longer matches the recap is never shown: the filed facts
    are, until a new note is written.
    """
    facts = _load_review_facts(recap_id, is_custom)
    if not facts.exists:
        return None
    flags = _live_flags(recap_id, is_custom, facts)
    extract = _load_extract(recap_id, is_custom)
    row = _load_summary_row(recap_id, is_custom)
    cached = row.summary if row is not None and isinstance(row.summary, dict) else None
    source_hash = getattr(facts, "source_hash", "")
    waiting = not facts.approved and not facts.archived
    state = _note_state(cached, source_hash, waiting)
    rules_q = _rules_question(flags)
    sheet_flags = flags
    flags = flags + _photo_notes(recap_id, is_custom)
    if cached and state == "current":
        return _payload(
            what_happened=str(cached.get("what_happened") or ""),
            follow_up=str(cached.get("follow_up_question") or "") or rules_q,
            flags=flags,
            extract=extract,
            cached=True,
            source=str(cached.get("source") or "rules"),
            visual_qa_notes=list(cached.get("visual_qa_notes") or []),
            moderation_flags=list(cached.get("moderation_flags") or []),
            safety_warning=str(cached.get("safety_warning") or ""),
        )

    rules_what = _rules_what_happened(facts)
    # A safety warning stays up until a new note replaces it.
    old_flags = list((cached or {}).get("moderation_flags") or [])
    old_warning = str((cached or {}).get("safety_warning") or "")
    if not generate or not _api_key_configured():
        return _payload(
            what_happened=rules_what,
            follow_up=rules_q,
            flags=flags,
            extract=extract,
            cached=False,
            source="rules",
            moderation_flags=old_flags,
            safety_warning=old_warning,
            stale=state == "stale",
        )

    sheet = _fact_sheet(facts, sheet_flags)
    allowed = _numbers_in(sheet)
    what = rules_what
    question = rules_q
    source = "rules"
    # Pre-fetch photo URLs on the caller thread, then overlap holistic visual
    # QA + moderation in a background thread while the caller runs the main
    # summary model call (keeping mock call counts identical and avoiding DB
    # access on the worker thread).
    from concurrent.futures import ThreadPoolExecutor

    prefetched_urls = _prefetch_visual_qa_urls(recap_id, is_custom)
    with ThreadPoolExecutor(max_workers=1) as qa_pool:
        qa_future = qa_pool.submit(
            _run_holistic_visual_qa_and_moderation,
            recap_id,
            is_custom,
            sheet,
            photo_urls=prefetched_urls,
        )
        try:
            raw = generate_json(
                _SUMMARY_SYSTEM,
                "FILED FACTS:\n" + sheet,
                schema=_SUMMARY_SCHEMA,
                max_tokens=500,
                service_tier="flex" if background else None,
            )
        except AiUnavailable:
            raw = None
        except Exception:
            logger.warning("recap reviewer summary model failed recap=%s", recap_id)
            raw = None
        try:
            visual_qa_notes, moderation_flags, safety_warning = qa_future.result()
        except Exception:  # noqa: BLE001
            visual_qa_notes, moderation_flags, safety_warning = [], [], ""
    if isinstance(raw, dict):
        candidate = _collapse(raw.get("what_happened") if isinstance(raw.get("what_happened"), str) else "")
        follow = _collapse(
            raw.get("follow_up_question")
            if isinstance(raw.get("follow_up_question"), str)
            else ""
        )
        if candidate and _numbers_allowed(candidate, allowed):
            what = candidate[:MAX_SUMMARY_CHARS]
            source = "model"
        if follow and _numbers_allowed(follow, allowed):
            question = follow[:MAX_QUESTION_CHARS]
            source = "model" if source == "model" else source
        if source == "model":
            try:
                _save_summary(
                    recap_id,
                    is_custom,
                    {
                        "what_happened": what,
                        "follow_up_question": question,
                        "source": "model",
                        "source_hash": source_hash,
                        "visual_qa_notes": visual_qa_notes,
                        "moderation_flags": moderation_flags,
                        "safety_warning": safety_warning,
                    },
                )
            except Exception:
                logger.warning("recap reviewer summary save failed recap=%s", recap_id)
            return _payload(
                what_happened=what,
                follow_up=question,
                flags=flags,
                extract=extract,
                cached=True,
                source="model",
                visual_qa_notes=visual_qa_notes,
                moderation_flags=moderation_flags,
                safety_warning=safety_warning,
            )
    if not isinstance(raw, dict):
        # No answer (no credit, timeout, daily cap). Nothing is saved as the
        # note, so the button and the next background run can still write it.
        # Only a safety warning is kept.
        if safety_warning:
            try:
                _save_summary(
                    recap_id,
                    is_custom,
                    {
                        **(cached or {}),
                        "moderation_flags": moderation_flags,
                        "safety_warning": safety_warning,
                    },
                )
            except Exception:
                logger.warning("recap safety warning save failed recap=%s", recap_id)
        return _payload(
            what_happened=rules_what,
            follow_up=rules_q,
            flags=flags,
            extract=extract,
            cached=False,
            source="rules",
            visual_qa_notes=visual_qa_notes,
            moderation_flags=moderation_flags if safety_warning else old_flags,
            safety_warning=safety_warning or old_warning,
            stale=state == "stale",
        )
    # The model invented numbers. Remember the safe rules text so the next
    # open does not call the model again.
    try:
        _save_summary(
            recap_id,
            is_custom,
            {
                "what_happened": rules_what,
                "follow_up_question": rules_q,
                "source": "rules",
                "source_hash": source_hash,
                "visual_qa_notes": visual_qa_notes,
                "moderation_flags": moderation_flags,
                "safety_warning": safety_warning,
            },
        )
    except Exception:
        logger.warning("recap reviewer summary rules save failed recap=%s", recap_id)
        return _payload(
            what_happened=rules_what,
            follow_up=rules_q,
            flags=flags,
            extract=extract,
            cached=False,
            source="rules",
            visual_qa_notes=visual_qa_notes,
            moderation_flags=moderation_flags,
            safety_warning=safety_warning,
        )
    return _payload(
        what_happened=rules_what,
        follow_up=rules_q,
        flags=flags,
        extract=extract,
        cached=True,
        source="rules",
        visual_qa_notes=visual_qa_notes,
        moderation_flags=moderation_flags,
        safety_warning=safety_warning,
    )


def _payload(
    *,
    what_happened: str,
    follow_up: str,
    flags: list[dict],
    extract: dict | None,
    cached: bool,
    source: str,
    visual_qa_notes: list[str] | None = None,
    moderation_flags: list[str] | None = None,
    safety_warning: str = "",
    stale: bool = False,
) -> dict:
    return {
        "what_happened": what_happened,
        "looks_off": flags,
        "follow_up_question": follow_up,
        "cached": cached,
        "source": source,
        "feedback": extract,
        "visual_qa_notes": list(visual_qa_notes or []),
        "moderation_flags": list(moderation_flags or []),
        "safety_warning": safety_warning or "",
        # The recap changed after its note was saved. Not sent to the page.
        "stale": stale,
    }


def reviewer_summary(
    recap_id: int, is_custom: bool, *, generate: bool, background: bool = False
) -> dict | None:
    """Ops summary for one recap. Never raises. Never writes approval state.

    ``background`` uses the half-price, slower tier: nobody is waiting."""
    try:
        return _compose_summary(
            int(recap_id), bool(is_custom), generate=generate, background=background
        )
    except Exception:
        logger.warning("recap reviewer summary failed recap=%s", recap_id)
        return None


def _needs_review(recap_id: int, is_custom: bool) -> bool:
    from recaps.models import CustomRecap, Recap

    model = CustomRecap if is_custom else Recap
    row = model.objects.filter(id=recap_id).values_list("approved", "archived_at").first()
    if row is None:
        return False
    approved, archived_at = row
    return not approved and archived_at is None


# ---------------------------------------------------------------------------
# GraphQL — admin recap detail only. Not on the recap list.
# ---------------------------------------------------------------------------


@strawberry.type(name="RecapFeedbackExtract")
class RecapFeedbackExtractType:
    themes: list[str]
    competitor_products: list[str]
    objections: list[str]
    purchase_intent: str | None
    quotes: list[str]


@strawberry.type(name="RecapReviewFlag")
class RecapReviewFlagType:
    code: str
    label: str
    severity: str


@strawberry.type(name="RecapReviewerSummary")
class RecapReviewerSummaryType:
    what_happened: str
    looks_off: list[RecapReviewFlagType]
    follow_up_question: str
    cached: bool
    source: str
    feedback: RecapFeedbackExtractType | None
    visual_qa_notes: list[str] = strawberry.field(default_factory=list)
    moderation_flags: list[str] = strawberry.field(default_factory=list)
    safety_warning: str = ""


def _extract_type(payload: dict | None) -> RecapFeedbackExtractType | None:
    if not isinstance(payload, dict):
        return None
    intent = payload.get("purchase_intent")
    if intent not in ("likely", "unlikely", "mixed"):
        intent = None
    return RecapFeedbackExtractType(
        themes=[str(item) for item in payload.get("themes") or [] if item],
        competitor_products=[
            str(item) for item in payload.get("competitor_products") or [] if item
        ],
        objections=[str(item) for item in payload.get("objections") or [] if item],
        purchase_intent=intent,
        quotes=[str(item) for item in payload.get("quotes") or [] if item],
    )


def _summary_type(payload: dict) -> RecapReviewerSummaryType:
    flags = []
    for item in payload.get("looks_off") or []:
        if not isinstance(item, dict):
            continue
        flags.append(
            RecapReviewFlagType(
                code=str(item.get("code") or "rule"),
                label=str(item.get("label") or ""),
                severity=str(item.get("severity") or "low"),
            )
        )
    return RecapReviewerSummaryType(
        what_happened=str(payload.get("what_happened") or ""),
        looks_off=flags,
        follow_up_question=str(payload.get("follow_up_question") or ""),
        cached=bool(payload.get("cached")),
        source=str(payload.get("source") or "rules"),
        feedback=_extract_type(payload.get("feedback")),
        visual_qa_notes=[str(n) for n in (payload.get("visual_qa_notes") or []) if n],
        moderation_flags=[str(m) for m in (payload.get("moderation_flags") or []) if m],
        safety_warning=str(payload.get("safety_warning") or ""),
    )


async def _ops_caller(info: strawberry.Info) -> bool:
    from utils.graphql.mixins import SparkGraphQLMixin

    user = await SparkGraphQLMixin().get_user(info)
    role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
    return _is_admin_access(role_slug, is_staff, is_super, email)


def _parse_recap_id(recap_id) -> int | None:
    try:
        return resolve_id_to_int(str(recap_id).strip())
    except Exception:
        return None


@strawberry.type
class RecapAiQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_reviewer_summary(
        self,
        info: strawberry.Info,
        recap_id: strawberry.ID,
        is_custom: bool = False,
        generate_if_missing: bool = False,
    ) -> RecapReviewerSummaryType | None:
        """Ops reviewer note for ONE recap detail page.

        Clients receive null. ``generateIfMissing`` calls the model only when
        the recap is Needs review (approved false, not archived) and no
        current summary is cached. When a saved note is out of date on such a
        recap, the filed facts are returned and a new note is written in the
        background. The recap list must not query this field.
        """
        if not await _ops_caller(info):
            return None
        rid = _parse_recap_id(recap_id)
        if rid is None:
            return None

        def _build(rid: int = rid):
            waiting = _needs_review(rid, is_custom)
            payload = reviewer_summary(
                rid, is_custom, generate=bool(generate_if_missing) and waiting
            )
            if payload and payload["stale"] and waiting:
                _redo_note_soon(rid, is_custom)
            return payload

        from utils.db import run_offthread

        try:
            payload = await run_offthread(_build)
        except Exception:
            return None
        if payload is None:
            return None
        return _summary_type(payload)


@strawberry.type
class RecapAiMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def summarize_recap(
        self,
        info: strawberry.Info,
        recap_id: strawberry.ID,
        is_custom: bool = False,
    ) -> RecapReviewerSummaryType | None:
        """Explicit Summarize. Returns the cache when it still matches the recap.

        Does not approve, reject, archive, or edit the recap.
        """
        if not await _ops_caller(info):
            return None
        rid = _parse_recap_id(recap_id)
        if rid is None:
            return None

        def _build():
            return reviewer_summary(rid, is_custom, generate=True)

        from utils.db import run_offthread

        try:
            payload = await run_offthread(_build)
        except Exception:
            return None
        if payload is None:
            return None
        return _summary_type(payload)
