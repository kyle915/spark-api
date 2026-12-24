"""Consumer comments grouped into themes: what people liked, why they
passed, what they asked.

The model does two jobs here, and neither of them is a number. It reads
numbered comments and says which comments belong together and what to call
the group. It may also name one sentence per section, and that sentence is
kept only when it is one whole sentence copied from a quote in that
section. Everything a reader sees as a number is counted in Python, and
every quote is the stored text of one of the numbered comments.

What reaches the model, for staff and brand users alike:

* comments on approved recaps only, not archived, whose request was not
  soft-deleted, windowed on the EVENT date (the dashboard's basis,
  :func:`recaps.tenant_overview._filter_event_window`);
* no ambassador name: a known ambassador's full name written into a comment
  is replaced, and "BA name"-style form fields are never read;
* no email address or phone number.

The result is kept in :class:`tenants.models.TenantFeedbackThemes`, keyed
by a digest of the comments, so a page load is a read. The model is called
again only when the approved comments in the window have changed, or when
staff ask for a refresh.
"""

from __future__ import annotations

from utils.text_clip import clip_words
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date

import strawberry

from recaps.models import ConsumerFeedback, CustomFieldValue
from recaps.scoped_ai import _BA_NAME_FIELD_RE, _hide_names
from recaps.shared_answers import is_private_label
from recaps.tenant_overview import (
    _approved_only,
    _event_date_expr,
    _filter_event_window,
    _inclusive_dates_to_window,
)
from recaps.tenant_sentiment import _CUSTOM_FEEDBACK_NAME_IREGEX
from utils.ai_text import AiUnavailable, generate_json
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

SECTION_LIKED = "liked"
SECTION_PASSED = "passed"
SECTION_ASKED = "asked"
SECTIONS = (SECTION_LIKED, SECTION_PASSED, SECTION_ASKED)

KIND_GENERAL = "general"
KIND_DECLINE = "decline"
KIND_QUESTION = "question"

# Where a comment may be filed. A reason to decline is never something
# people liked, and a question is never a reason to decline.
_ALLOWED_SECTIONS = {
    KIND_GENERAL: frozenset(SECTIONS),
    KIND_DECLINE: frozenset({SECTION_PASSED}),
    KIND_QUESTION: frozenset({SECTION_ASKED}),
}

STATUS_READY = "ready"
STATUS_TOO_FEW = "too_few"
STATUS_UNAVAILABLE = "unavailable"

MIN_COMMENTS = 3
MIN_THEMES = 3
MAX_THEMES = 6
MAX_COMMENTS = 150
MAX_PROMPT_CHARS = 14_000
MAX_COMMENT_CHARS = 240
MAX_QUOTE_CHARS = 160
MAX_LABEL_CHARS = 60

# Bump when the prompt changes, so stored themes are rebuilt. A change to the
# cleaning needs no bump: the cleaned comments are part of the hash.
_VERSION = "2"

# How long one attempt may take. The page shows "not available right now"
# after this rather than leaving the section loading.
_MODEL_TIMEOUT_SECONDS = 15.0

# Custom-recap fields are matched by NAME. The decline and question patterns
# come in two spellings, like the feedback pattern they sit beside: ``\b`` for
# Python and ``\y`` for Postgres (see recaps.tenant_sentiment).
_DECLINE = (
    r"declin|objection|hesitat|barrier|"
    r"did\s*n.?t\s+(?:\w+\s+)?(?:buy|purchas)|"
    r"not\s+(?:\w+\s+)?(?:buy|purchas)|no\s+purchase|why\s+not"
)
_QUESTION_PY = r"question|\bfaqs?\b|\basked\b"
_QUESTION_PG = r"question|\yfaqs?\y|\yasked\y"
_DECLINE_RE = re.compile(_DECLINE, re.IGNORECASE)
_QUESTION_RE = re.compile(_QUESTION_PY, re.IGNORECASE)
# A field named "Notes" / "Additional notes" is left out: it usually holds
# the ambassador's own notes about the shift, which must not reach a brand
# as something a consumer said. A notes field that also names feedback
# ("Notes on consumer feedback") still matches on that word.
_NOTES_PG = r"\ynotes?\y|"
assert _NOTES_PG in _CUSTOM_FEEDBACK_NAME_IREGEX
_COMMENT_FIELD_IREGEX = (
    f"{_CUSTOM_FEEDBACK_NAME_IREGEX.replace(_NOTES_PG, '')}|{_DECLINE}|{_QUESTION_PG}"
)
_COMMENT_FIELD_RE = re.compile(_COMMENT_FIELD_IREGEX.replace(r"\y", r"\b"), re.IGNORECASE)


def is_comment_field(name: str | None) -> bool:
    """Whether a custom-recap field holds consumer comments, by its name."""
    return bool(_COMMENT_FIELD_RE.search(name or "")) and not is_private_label(name)

_REMOVED = "[removed]"
_HAS_LETTERS_RE = re.compile(r"[A-Za-z]{2}")
_EMPTY_ANSWERS = frozenset(
    {"n/a", "na", "none", "no", "nope", "nothing", "no comment", "no comments", "tbd"}
)

THEMES_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["themes", "sentences"],
    "properties": {
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["section", "label", "comments", "quote"],
                "properties": {
                    "section": {"type": "string", "enum": list(SECTIONS)},
                    "label": {"type": "string"},
                    "comments": {"type": "array", "items": {"type": "integer"}},
                    "quote": {"type": "integer"},
                },
            },
        },
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["section", "text"],
                "properties": {
                    "section": {"type": "string", "enum": list(SECTIONS)},
                    "text": {"type": "string"},
                },
            },
        },
    },
}

_SYSTEM_PROMPT = (
    "You sort comments that shoppers made at in-store product sampling events "
    "into themes for the brand. Use only the numbered comments in the user "
    f"message. Make between {MIN_THEMES} and {MAX_THEMES} themes in total, "
    "fewer only when the comments do not support that many. Each theme has a "
    "section: 'liked' for what people liked, 'passed' for why people did not "
    "buy, 'asked' for questions people asked. A comment marked [decline] may "
    "only go in a 'passed' theme and a comment marked [question] only in an "
    "'asked' theme. Give each theme a plain name of two to five words in "
    "sentence case, with no brand ambassador's or shopper's name. In "
    "'comments' list the number of every comment that belongs to the theme. "
    "A comment belongs to at most one theme; leave out a comment that fits "
    "none. In 'quote' give the number of one short comment from that theme "
    "that represents it and holds no person's name or other personal detail. "
    "In 'sentences' give one item for each section you used. 'text' is one "
    "whole sentence copied from a single comment in that section. Do not "
    "join comments together and do not write a number. Do not count anything "
    "and do not write any totals: only assign comments."
)


@dataclass(frozen=True)
class Comment:
    """One consumer comment from one approved recap."""

    recap: str
    kind: str
    text: str


def _parse_date(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _field_kind(name: str | None) -> str:
    text = name or ""
    if _DECLINE_RE.search(text):
        return KIND_DECLINE
    if _QUESTION_RE.search(text):
        return KIND_QUESTION
    return KIND_GENERAL


def _full_name(first: str | None, last: str | None) -> str:
    return " ".join(part for part in ((first or "").strip(), (last or "").strip()) if part)


def _flatten(raw) -> str:
    """A stored value as one line. A multi-select value is a JSON list."""
    text = str(raw or "").strip()
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            text = "; ".join(str(item).strip() for item in parsed if str(item).strip())
    return " ".join(text.split())


def without_contact_details(text: str) -> str:
    from spark_mcp.privacy import remove_contact_details

    return remove_contact_details(text, email=_REMOVED, phone=_REMOVED, number=_REMOVED)


def clean_comment(raw, names: list[str]) -> str | None:
    """Text fit to show a brand, or None when there is nothing to say.

    Ambassador names, then email addresses, phone numbers and numbers written
    like a social security number, are taken out before the text is clipped.
    """
    text = _flatten(raw)
    if not text or not _HAS_LETTERS_RE.search(text):
        return None
    if text.casefold().strip(" .!-") in _EMPTY_ANSWERS:
        return None
    text = without_contact_details(_hide_names(text, names))
    if len(text) > MAX_COMMENT_CHARS:
        text = clip_words(text, MAX_COMMENT_CHARS)
    return text


def _client_visible(
    queryset,
    event_prefix: str,
    recap_prefix: str,
    window,
    *,
    include_non_aggregate: bool = False,
    include_waiting: bool = False,
):
    """Rows of recaps a brand may be shown, in the window by event date.

    ``_filter_event_window`` drops soft-deleted requests, events kept off
    the dashboard and filings kept out of aggregates; this adds approved
    and not archived. ``include_non_aggregate`` keeps the filings that a brand
    may open but that stay out of the totals. ``include_waiting`` keeps the
    recaps not approved yet, for a brand that approves its own.
    """
    rows = _filter_event_window(
        queryset,
        event_prefix,
        window,
        include_non_aggregate=include_non_aggregate,
    )
    if not include_waiting:
        rows = _approved_only(rows, recap_prefix)
    return rows.filter(**{f"{recap_prefix}archived_at__isnull": True})


def _legacy_rows(tenant_id: int, window):
    recap = "recap__"
    return (
        _client_visible(
            ConsumerFeedback.objects.filter(recap__event__tenant_id=tenant_id),
            "recap__event__",
            recap,
            window,
        )
        .annotate(_day=_event_date_expr("recap__event__"))
        .order_by("-_day", "-id")
        .values_list(
            "recap_id",
            "quotes",
            "positive_stories",
            "feedback",
            "reasons_to_decline",
            "recap__ambassador__user__first_name",
            "recap__ambassador__user__last_name",
            "recap__external_ba_name",
        )
    )


def _comment_field_names(tenant_id: int) -> dict[int, str]:
    """Map ``{custom_field_id: name}`` for comment fields on this tenant's templates."""
    from django.db.models import Q
    from recaps.models import CustomField, CustomRecap

    tpl_ids = list(
        CustomRecap.objects.filter(tenant_id=tenant_id)
        .values_list("custom_recap_template_id", flat=True)
        .distinct()
    )
    q = Q(custom_recap_template__tenant_id=tenant_id)
    if tpl_ids:
        q |= Q(custom_recap_template_id__in=tpl_ids)
    return {
        int(fid): (fname or "")
        for fid, fname in CustomField.objects.filter(
            q, name__iregex=_COMMENT_FIELD_IREGEX
        ).values_list("id", "name")
        if not _BA_NAME_FIELD_RE.search(fname or "") and not is_private_label(fname)
    }


def _custom_rows(tenant_id: int, window, *, field_ids: list[int] | None = None):
    fids = field_ids if field_ids is not None else list(_comment_field_names(tenant_id))
    if not fids:
        return CustomFieldValue.objects.none()
    recap = "custom_recap__"
    return (
        _client_visible(
            CustomFieldValue.objects.filter(
                custom_recap__tenant_id=tenant_id,
                custom_field_id__in=fids,
            ),
            "custom_recap__event__",
            recap,
            window,
        )
        .annotate(_day=_event_date_expr("custom_recap__event__"))
        .order_by("-_day", "-id")
        .values_list(
            "custom_recap_id",
            "custom_field_id",
            "value",
            "custom_recap__ambassador__user__first_name",
            "custom_recap__ambassador__user__last_name",
            "custom_recap__external_ba_name",
        )
    )


def gather_comments(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    legacy_ids=None,
    custom_ids=None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> tuple[list[Comment], bool]:
    """Consumer comments on approved recaps in the window, newest event first.

    Returns the comments and whether the list was cut at the size cap. Both
    recap shapes are read: the legacy feedback columns, and custom-recap
    fields whose name reads like feedback, a reason to decline or a question.
    Plain notes fields are not read.

    ``legacy_ids`` / ``custom_ids`` narrow the read to those recaps (one
    store's, for the store profile). Give both or neither.
    """
    window = _inclusive_dates_to_window(start, end)
    fname_by_fid = _comment_field_names(tenant_id)
    legacy_rows = _legacy_rows(tenant_id, window)
    custom_rows = _custom_rows(tenant_id, window, field_ids=list(fname_by_fid))
    if states or chains or distributor_ids:
        from events.distributor_scope import recap_distributor_q
        from utils.graphql.territory import recap_chains_q, recap_states_q

        l_st = recap_states_q(states, recap_prefix="recap__", event_prefix="recap__event__")
        if l_st is not None:
            legacy_rows = legacy_rows.filter(l_st)
        l_ch = recap_chains_q(
            chains, is_custom=False, recap_prefix="recap__", event_prefix="recap__event__"
        )
        if l_ch is not None:
            legacy_rows = legacy_rows.filter(l_ch)
        c_st = recap_states_q(
            states, recap_prefix="custom_recap__", event_prefix="custom_recap__event__"
        )
        if c_st is not None:
            custom_rows = custom_rows.filter(c_st)
        c_ch = recap_chains_q(
            chains,
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
        )
        if c_ch is not None:
            custom_rows = custom_rows.filter(c_ch)
        if distributor_ids:
            legacy_rows = legacy_rows.filter(
                recap_distributor_q(distributor_ids, event_prefix="recap__event__")
            )
            custom_rows = custom_rows.filter(
                recap_distributor_q(distributor_ids, event_prefix="custom_recap__event__")
            )
    if legacy_ids is not None or custom_ids is not None:
        legacy_rows = legacy_rows.filter(recap_id__in=list(legacy_ids or ()))
        custom_rows = custom_rows.filter(custom_recap_id__in=list(custom_ids or ()))
    raw: list[tuple[str, str, object]] = []
    names: set[str] = set()

    def _note_names(first, last, external) -> None:
        for name in (_full_name(first, last), (external or "").strip()):
            if name:
                names.add(name)

    for (
        recap_id,
        quotes,
        stories,
        feedback,
        decline,
        first,
        last,
        external,
    ) in legacy_rows.iterator():
        _note_names(first, last, external)
        key = f"L{recap_id}"
        for value in (quotes, stories, feedback):
            raw.append((key, KIND_GENERAL, value))
        raw.append((key, KIND_DECLINE, decline))

    kind_by_fid = {fid: _field_kind(fname) for fid, fname in fname_by_fid.items()}
    for recap_id, field_id, value, first, last, external in custom_rows.iterator():
        _note_names(first, last, external)
        raw.append((f"C{recap_id}", kind_by_fid.get(int(field_id), KIND_GENERAL), value))

    # Longest first, so "Jordan Rivera Jr" is replaced before "Jordan Rivera".
    ordered_names = sorted(names, key=len, reverse=True)
    comments: list[Comment] = []
    seen: set[tuple[str, str]] = set()
    chars = 0
    for recap, kind, value in raw:
        text = clean_comment(value, ordered_names)
        if not text:
            continue
        dedupe = (recap, text.casefold())
        if dedupe in seen:
            continue
        if len(comments) >= MAX_COMMENTS or chars + len(text) > MAX_PROMPT_CHARS:
            return comments, True
        seen.add(dedupe)
        comments.append(Comment(recap=recap, kind=kind, text=text))
        chars += len(text)
    return comments, False


def source_hash(comments: list[Comment]) -> str:
    blob = json.dumps(
        [_VERSION, [(c.recap, c.kind, c.text) for c in comments]], ensure_ascii=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def compose_prompt(comments: list[Comment]) -> str:
    lines = ["Comments from approved event recaps:"]
    for number, comment in enumerate(comments, start=1):
        mark = "" if comment.kind == KIND_GENERAL else f" [{comment.kind}]"
        lines.append(f"{number}.{mark} {comment.text}")
    return "\n".join(lines)


def _clean_label(raw) -> str:
    label = " ".join(str(raw or "").split()).strip(" .:-")
    if len(label) > MAX_LABEL_CHARS:
        label = label[: MAX_LABEL_CHARS - 1].rstrip() + "…"
    return label


def _short_quote(text: str) -> str:
    if len(text) <= MAX_QUOTE_CHARS:
        return text
    return clip_words(text, MAX_QUOTE_CHARS)


def count_themes(raw: dict | None, comments: list[Comment]) -> list[dict]:
    """Turn the model's assignment into counted themes.

    A number that is not a comment, a comment already used by an earlier
    theme, and a comment filed under a section its kind does not allow are
    all ignored. ``recap_count`` is the number of distinct recaps among the
    comments that are left; a theme left with none is dropped. The quote is
    the stored text of the comment the model pointed at when that comment is
    in the theme, otherwise the theme's first comment.
    """
    themes_raw = (raw or {}).get("themes")
    if not isinstance(themes_raw, list):
        return []
    used: set[int] = set()
    themes: list[dict] = []
    for item in themes_raw:
        if not isinstance(item, dict):
            continue
        section = item.get("section")
        label = _clean_label(item.get("label"))
        if section not in SECTIONS or not label:
            continue
        kept: list[int] = []
        for number in item.get("comments") or []:
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            index = number - 1
            if index < 0 or index >= len(comments) or index in used or index in kept:
                continue
            if section not in _ALLOWED_SECTIONS[comments[index].kind]:
                continue
            kept.append(index)
        if not kept:
            continue
        used.update(kept)
        quote_number = item.get("quote")
        quote_index = (
            quote_number - 1
            if isinstance(quote_number, int) and not isinstance(quote_number, bool)
            else -1
        )
        if quote_index not in kept:
            quote_index = kept[0]
        themes.append(
            {
                "section": section,
                "label": label,
                "recap_count": len({comments[i].recap for i in kept}),
                "comment_count": len(kept),
                "quote": _short_quote(comments[quote_index].text),
            }
        )
    themes.sort(key=lambda t: (-t["recap_count"], -t["comment_count"], t["label"].casefold()))
    return themes[:MAX_THEMES]


def _sentences_of(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", str(text or "")) if part.strip()]


def keep_section_sentences(raw: dict | None, themes: list[dict]) -> list[dict]:
    """One sentence per section. The model's sentence is kept only when it
    is one whole sentence of a quote in that section. Otherwise the first
    quote's first sentence is used. Counts are not part of the sentence."""
    quotes: dict[str, list[str]] = {}
    for theme in themes:
        quote = str(theme.get("quote") or "").strip()
        if quote:
            quotes.setdefault(str(theme.get("section")), []).append(quote)
    offered: dict[str, str] = {}
    for item in (raw or {}).get("sentences") or []:
        if isinstance(item, dict) and item.get("section") in SECTIONS:
            offered[str(item["section"])] = str(item.get("text") or "")
    out: list[dict] = []
    for section, section_quotes in quotes.items():
        cleaned = " ".join(offered.get(section, "").split())
        chosen = ""
        if cleaned:
            for quote in section_quotes:
                if cleaned == " ".join(quote.split()):
                    chosen = quote
                    break
                for sentence in _sentences_of(quote):
                    if " ".join(sentence.split()) == cleaned:
                        chosen = sentence
                        break
                if chosen:
                    break
        if not chosen:
            chosen = _sentences_of(section_quotes[0])[0]
        if chosen:
            out.append({"section": section, "text": chosen})
    return out


def build_themes(comments: list[Comment]) -> tuple[list[dict], list[dict]] | None:
    """Ask the model to group ``comments``. None when it is not available."""
    try:
        # Sorting comments into groups is a short classification job: the
        # small model does it in a fraction of the time the writing model
        # takes, and this call runs while someone is waiting on the page.
        raw = generate_json(
            _SYSTEM_PROMPT,
            compose_prompt(comments),
            schema=THEMES_JSON_SCHEMA,
            small=True,
            timeout=_MODEL_TIMEOUT_SECONDS,
        )
    except AiUnavailable:
        return None
    except Exception:  # noqa: BLE001
        logger.exception("feedback themes: model call failed")
        return None
    themes = count_themes(raw, comments)
    if not themes:
        return None
    return themes, keep_section_sentences(raw, themes)


def _result(status: str, comments: list[Comment], *, row=None, truncated=False) -> dict:
    payload = (row.payload or {}) if row else {}
    themes = list(payload.get("themes") or []) if row else []
    sentences = list(payload.get("sentences") or []) if row else []
    if themes and not sentences:
        sentences = keep_section_sentences(None, themes)
    return {
        "status": status,
        "themes": themes,
        "sentences": sentences,
        "recap_count": len({c.recap for c in comments}),
        "comment_count": len(comments),
        "truncated": truncated,
        "generated_at": row.generated_at.isoformat() if row else None,
    }


def get_feedback_themes(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    refresh: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Themes for a tenant and window: stored when the comments have not
    changed, otherwise built once and stored.

    ``status`` is ``ready``, ``too_few`` (under :data:`MIN_COMMENTS`
    comments, the model is not called) or ``unavailable`` (the model could
    not be reached or returned nothing usable, and nothing is stored for
    these comments). ``refresh`` builds again even when a stored row exists;
    if that fails the stored row is still served.
    """
    from django.utils import timezone

    from recaps.report_cache import cached_tenant_report
    from tenants.models import TenantFeedbackThemes
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in (distributor_ids or [])})
    is_scoped = bool(norm_states or norm_chains or norm_dist)

    comments, truncated = gather_comments(
        tenant_id,
        start,
        end,
        states=norm_states or None,
        chains=norm_chains or None,
        distributor_ids=norm_dist or None,
    )
    if len(comments) < MIN_COMMENTS:
        return _result(STATUS_TOO_FEW, comments, truncated=truncated)

    digest = source_hash(comments)
    if is_scoped:
        def _compute_scoped() -> dict:
            built_scoped = build_themes(comments)
            if built_scoped is None:
                return _result(STATUS_UNAVAILABLE, comments, truncated=truncated)
            themes_s, sentences_s = built_scoped
            return {
                "status": STATUS_READY,
                "themes": themes_s,
                "sentences": sentences_s,
                "recap_count": len({c.recap for c in comments}),
                "comment_count": len(comments),
                "truncated": truncated,
                "generated_at": timezone.now().isoformat(),
            }

        if refresh:
            return _compute_scoped()
        return cached_tenant_report(
            "tenant_feedback_themes",
            tenant_id,
            {
                "s": start.isoformat() if start else None,
                "e": end.isoformat() if end else None,
                "st": norm_states,
                "ch": norm_chains,
                "d": norm_dist,
                "h": digest,
            },
            _compute_scoped,
            should_cache=lambda d: isinstance(d, dict) and d.get("status") != STATUS_UNAVAILABLE,
            domain="core_recaps",
            share=False,
        )

    row = TenantFeedbackThemes.objects.filter(
        tenant_id=tenant_id, source_hash=digest
    ).first()
    if row is not None and not refresh:
        return _result(STATUS_READY, comments, row=row, truncated=truncated)

    built = build_themes(comments)
    if built is None:
        if row is not None:
            return _result(STATUS_READY, comments, row=row, truncated=truncated)
        return _result(STATUS_UNAVAILABLE, comments, truncated=truncated)
    themes, sentences = built

    row, _created = TenantFeedbackThemes.objects.update_or_create(
        tenant_id=tenant_id,
        source_hash=digest,
        defaults={
            "start_date": start,
            "end_date": end,
            "payload": {"themes": themes, "sentences": sentences},
            "recap_count": len({c.recap for c in comments}),
            "comment_count": len(comments),
        },
    )
    return _result(STATUS_READY, comments, row=row, truncated=truncated)


# ─── GraphQL ────────────────────────────────────────────────────────


@strawberry.type
class FeedbackTheme:
    """One named group of consumer comments."""

    section: str
    label: str
    recap_count: int
    quote: str


@strawberry.type
class ThemeSentence:
    """One sentence for a theme section, copied from a quote in that section."""

    section: str
    text: str


@strawberry.type
class TenantFeedbackThemes:
    """What consumers said, grouped. ``status`` is ``ready``, ``too_few``
    or ``unavailable``; ``themes`` is empty unless it is ``ready``."""

    status: str
    themes: list[FeedbackTheme]
    sentences: list[ThemeSentence]
    recap_count: int
    comment_count: int
    truncated: bool
    generated_at: str | None
    start_date: str | None
    end_date: str | None


def _to_type(data: dict, start: date | None, end: date | None) -> TenantFeedbackThemes:
    return TenantFeedbackThemes(
        status=data["status"],
        themes=[
            FeedbackTheme(
                section=str(t.get("section") or ""),
                label=str(t.get("label") or ""),
                recap_count=int(t.get("recap_count") or 0),
                quote=str(t.get("quote") or ""),
            )
            for t in data["themes"]
            if isinstance(t, dict)
        ],
        recap_count=data["recap_count"],
        comment_count=data["comment_count"],
        truncated=data["truncated"],
        generated_at=data["generated_at"],
        sentences=[
            ThemeSentence(section=str(s.get("section") or ""), text=str(s.get("text") or ""))
            for s in data.get("sentences") or []
            if isinstance(s, dict) and s.get("text")
        ],
        start_date=start.isoformat() if start else None,
        end_date=end.isoformat() if end else None,
    )


def _unavailable(start: date | None, end: date | None) -> TenantFeedbackThemes:
    return TenantFeedbackThemes(
        status=STATUS_UNAVAILABLE,
        themes=[],
        sentences=[],
        recap_count=0,
        comment_count=0,
        truncated=False,
        generated_at=None,
        start_date=start.isoformat() if start else None,
        end_date=end.isoformat() if end else None,
    )


async def _load(
    target_tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    refresh: bool,
    user=None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> TenantFeedbackThemes:
    from utils.db import run_offthread

    def _build():
        from events.distributor_scope import user_distributor_ids
        from tenants.models import Tenant

        if not Tenant.objects.filter(id=target_tenant_id).exists():
            return None
        dist_ids = user_distributor_ids(user, target_tenant_id) if user is not None else None
        return get_feedback_themes(
            target_tenant_id,
            start,
            end,
            refresh=refresh,
            states=states,
            chains=chains,
            distributor_ids=dist_ids,
        )

    try:
        data = await run_offthread(_build)
    except Exception:  # noqa: BLE001
        logger.exception("tenantFeedbackThemes failed tenant=%s", target_tenant_id)
        return _unavailable(start, end)
    if data is None:
        return _unavailable(start, end)
    return _to_type(data, start, end)


@strawberry.type
class FeedbackThemeQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_feedback_themes(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantFeedbackThemes:
        """Consumer comments from approved recaps, grouped into themes.

        A brand user reads their own tenant whatever id is passed; Ignite
        staff may pass any tenant. Dates are inclusive and compared with the
        event date. Never raises: anything that goes wrong is
        ``status: "unavailable"``.
        """
        from recaps.report_types import _CampaignReportService

        start, end = _parse_date(start_date), _parse_date(end_date)
        try:
            target = await _CampaignReportService().resolve_target_tenant_id(
                info, tenant_id
            )
        except Exception:  # noqa: BLE001
            return _unavailable(start, end)
        if target is None:
            return _unavailable(start, end)
        req = getattr(info.context, "request", None)
        return await _load(
            target,
            start,
            end,
            refresh=False,
            user=getattr(req, "user", None),
            states=states,
            chains=chains,
        )


@strawberry.type
class FeedbackThemeMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def refresh_tenant_feedback_themes(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantFeedbackThemes | None:
        """Build the themes again for a window. Ignite staff only; anyone
        else gets null and nothing is built."""
        from recaps.report_types import _CampaignReportService

        service = _CampaignReportService()
        if not await service.is_staff_caller(info):
            return None
        start, end = _parse_date(start_date), _parse_date(end_date)
        target = await service.resolve_target_tenant_id(info, tenant_id)
        if target is None:
            return _unavailable(start, end)
        req = getattr(info.context, "request", None)
        return await _load(
            target,
            start,
            end,
            refresh=True,
            user=getattr(req, "user", None),
            states=states,
            chains=chains,
        )


# ─── Overnight OpenAI Batch API (/v1/batches) helpers ────────────────


def build_feedback_themes_batch_requests(
    items: list[dict],
    *,
    model: str | None = None,
    max_tokens: int = 2000,
) -> list[dict]:
    """Build ``/v1/chat/completions`` Batch API envelopes for feedback themes.

    Each item must supply ``tenant_id``, ``digest``, and ``comments``.
    Compatible with :func:`utils.batch_jobs.submit_overnight_json_batch`
    (job ``"feedback_themes"``).
    """
    from utils.ai_text import (
        _completion_cap,
        _resolve_model_effort,
        _small_model,
        _supports_reasoning_effort,
    )

    chosen_model = (model or _small_model()).strip()
    effort = _resolve_model_effort(chosen_model, explicit_effort=None, small=True)
    requests_list: list[dict] = []
    for item in items or ():
        comments = list(item.get("comments") or ())
        if not comments:
            continue
        tenant_id = int(item["tenant_id"])
        digest = str(item.get("digest") or source_hash(comments))
        body: dict = {
            "model": chosen_model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": compose_prompt(comments)},
            ],
            "max_completion_tokens": _completion_cap(max_tokens, effort=effort),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "feedback_themes",
                    "strict": True,
                    "schema": THEMES_JSON_SCHEMA,
                },
            },
            "store": False,
        }
        if effort and _supports_reasoning_effort(chosen_model):
            body["reasoning_effort"] = effort
        custom_id = str(item.get("custom_id") or f"ft:{tenant_id}:{digest[:16]}")
        requests_list.append(
            {
                "custom_id": custom_id,
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": body,
            }
        )
    return requests_list


def apply_feedback_themes_batch_results(
    records: list[dict],
    *,
    context_by_custom_id: dict[str, dict],
    apply: bool = False,
) -> dict:
    """Validate (and optionally persist) completed ``feedback_themes`` Batch outputs."""
    from tenants.models import TenantFeedbackThemes as TenantFeedbackThemesModel

    stored = 0
    failed = 0
    skipped = 0
    results: dict[str, dict] = {}

    for rec in records or ():
        custom_id = str(rec.get("custom_id") or "")
        ctx = context_by_custom_id.get(custom_id)
        if ctx is None:
            skipped += 1
            continue
        raw = rec.get("parsed")
        if not rec.get("ok") or not isinstance(raw, dict):
            failed += 1
            continue
        comments = list(ctx.get("comments") or ())
        themes = count_themes(raw, comments)
        if not themes:
            failed += 1
            continue
        sentences = keep_section_sentences(raw, themes)
        results[custom_id] = {"themes": themes, "sentences": sentences}
        if apply:
            digest = str(ctx.get("digest") or source_hash(comments))
            TenantFeedbackThemesModel.objects.update_or_create(
                tenant_id=int(ctx["tenant_id"]),
                source_hash=digest,
                defaults={
                    "start_date": ctx.get("start_date"),
                    "end_date": ctx.get("end_date"),
                    "payload": {"themes": themes, "sentences": sentences},
                    "recap_count": len({c.recap for c in comments}),
                    "comment_count": len(comments),
                },
            )
            stored += 1

    return {
        "dry_run": not apply,
        "stored": stored,
        "failed": failed,
        "skipped": skipped,
        "results": results,
    }
