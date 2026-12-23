"""Text copied out of a recap's answers and kept next to it.

Two copies are made when a recap is filed: ``CustomRecap.store_signals`` (what
the notes say about stock, reorders, the manager and competitors) and
``RecapAiReview.feedback_extract`` (tags and quotes from the comments). Answers
change afterwards: staff correct them before approving, and a question can be
marked internal later. This module keeps the copies in step.

* :func:`refresh_saved_text` runs after an answer is edited and on approval. A
  copy whose answers changed is cleared, then the signals are worked out again
  by rule. The tags need a model call, so they are marked as waiting, and the
  background worker or the job that builds the comment themes every few hours
  (:func:`make_waiting_tags`) makes them.
* :func:`read_signals` is how a page reads saved signals. Ignite staff get them
  as saved. Everybody else gets the text the answers still contain, and the
  signals worked out from the answers for the rest, so a copy that nobody
  refreshed is safe too. :func:`recaps.recap_ai.client_extracts` does the same
  for the tags.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from recaps.shared_answers import is_private_label
from recaps.store_signals import heuristic_extract_store_signals, normalize_store_signals

logger = logging.getLogger(__name__)

# Saved inside ``store_signals``: which answers the signals were made from.
MARK_KEY = "answers"
# Saved as ``feedback_source_hash`` while the tags wait to be made again, with a
# "+" for every try that saved nothing. The job runs every three hours, so this
# is a day of tries.
WAITING = "waiting"
# In its place once the tries are used up, until the next edit or approval.
STOPPED = "stopped"
_TRIES = 8

_BUCKETS = ("stockout_risk", "reorder_opportunity", "manager_contact", "competitor_promo")
# The kinds of signal that hold a name, and where.
_NAME_IN = {"manager_contact": "contact", "competitor_promo": "competitor"}
SENTENCE_END_RE = re.compile(r"\n+|(?<=[.!?;])\s+")
_BARE_NUMBER_RE = re.compile(r"[\d.,$\s%-]*")
# What the cleaners put in place of a name or a number.
_BLANKED_RE = re.compile(
    r"\[(?:(?:phone|email|number)(?: removed)?|removed)\]|\ba brand ambassador\b", re.I
)
# Saved text is cut at 60, 140 or 160 characters, often inside a word.
_CUT_FROM = 56

Rows = list[tuple[str, str]]


def answer_rows(recap_ids: Iterable[int]) -> dict[int, Rows]:
    """``{recap id: [(question, answer)]}`` of custom recaps, in one query and in
    the order they were filed. Questions about the ambassador and questions
    marked internal are left out."""
    from recaps.models import CustomFieldValue

    ids = list(recap_ids)
    out: dict[int, Rows] = {}
    if not ids:
        return out
    for recap_id, name, value in (
        CustomFieldValue.objects.filter(custom_recap_id__in=ids)
        .exclude(value__startswith="data:image/")
        .order_by("id")
        .values_list("custom_recap_id", "custom_field__name", "value")
        .iterator()
    ):
        text = (value or "").strip()
        if text and not is_private_label(name):
            out.setdefault(int(recap_id), []).append(((name or "").strip(), text))
    return out


def _lines(rows: Rows, min_chars: int = 0) -> str:
    return "\n".join(
        f"{name}: {text}" if name else text for name, text in rows if len(text) >= min_chars
    )


def answers_mark(rows: Rows) -> str:
    """Changes when an answer the signals could come from changes. A bare number
    never holds one."""
    said = [row for row in rows if not _BARE_NUMBER_RE.fullmatch(row[1])]
    return hashlib.sha256(_lines(said).encode("utf-8")).hexdigest()


def _plain(text: str) -> str:
    return f" {' '.join(re.findall(r'[^\W_]+', text.casefold()))} "


def _still_said(saved: str, said: str) -> bool:
    """``saved`` is in ``said`` (:func:`_plain` answers), word for word, apart
    from the places where a cleaner took something out."""
    pieces = [p for p in map(_plain, _BLANKED_RE.split(saved)) if p.strip()]
    at = 0
    for number, piece in enumerate(pieces, start=1):
        found = said.find(piece, at)
        if found < 0 and number == len(pieces) and len(saved) >= _CUT_FROM:
            found = said.find(piece.rstrip(), at)
        if found < 0:
            return False
        at = found + len(piece) - 1
    return bool(pieces)


def client_signals(
    saved: Any,
    rows: Rows,
    *,
    clean: Callable[[str], str] = str,
    min_chars: int = 8,
) -> dict:
    """Signals a brand may read: the saved ones while the answers still say so,
    otherwise what the answers say now. ``clean`` takes names out of the text."""

    def text() -> str:
        return clean(_lines(rows, min_chars))

    if not isinstance(saved, dict):
        return heuristic_extract_store_signals(text())
    out = normalize_store_signals(saved)
    if saved.get(MARK_KEY) == answers_mark(rows):
        return out
    said = _plain(_lines(rows))
    gone = []
    for key in _BUCKETS:
        bucket = out[key]
        if not bucket["flagged"]:
            continue
        part = _NAME_IN.get(key)
        if part and bucket[part] and not _still_said(bucket[part], said):
            bucket[part] = ""
        if bucket["detail"]:
            held = _still_said(bucket["detail"], said)
        else:
            held = bool(bucket.get("contact"))
        if not held:
            gone.append(key)
    if gone:
        notes = text()
        current = heuristic_extract_store_signals(notes)
        for key in gone:
            out[key] = _with_saved_name(key, current[key], out[key], notes)
        out["has_signal"] = any(out[key]["flagged"] for key in _BUCKETS)
    return out


def _with_saved_name(key: str, bucket: dict, saved: dict, notes: str) -> dict:
    """``bucket``, what the notes say now, with the name in ``saved`` that they
    still contain. A sentence with the name goes before one without it."""
    part = _NAME_IN.get(key)
    name = saved[part] if part else ""
    if not name or not bucket["flagged"]:
        return bucket
    about = " ".join(s for s in SENTENCE_END_RE.split(notes) if _still_said(name, _plain(s)))
    named = heuristic_extract_store_signals(about)[key]
    if named["flagged"]:
        bucket = named
    return bucket if _still_said(name, _plain(bucket[part])) else {**bucket, part: name}


def read_signals(
    saved: Mapping[int, Any],
    *,
    tenant_id: int,
    staff: bool,
    min_chars: int = 8,
    scrub_names: bool = True,
    kinds: Sequence[str] = _BUCKETS,
) -> dict[int, dict]:
    """``{recap id: signals}`` for one brand's ``{recap id: store_signals}``.

    One query for the answers, and only when a recap needs them: it has no saved
    signals yet, or it has some and the reader is not Ignite staff. A caller that
    uses only some ``kinds`` of signal names them: the rest reads as not saved, so
    a recap with nothing else needs no answers.

    ``scrub_names=False`` is for a caller that leaves out every line naming a
    person: it has to see the name to do that."""
    from spark_mcp.privacy import Scrubber

    saved = {
        recap_id: (
            {key: raw[key] for key in (MARK_KEY, *kinds) if key in raw}
            if isinstance(raw, dict)
            else raw
        )
        for recap_id, raw in saved.items()
    }
    out = {
        recap_id: normalize_store_signals(raw)
        for recap_id, raw in saved.items()
        if isinstance(raw, dict)
    }
    check = [
        recap_id
        for recap_id in saved
        if recap_id not in out or (not staff and out[recap_id]["has_signal"])
    ]
    rows = answer_rows(check)
    if staff:
        for recap_id in check:
            out[recap_id] = heuristic_extract_store_signals(
                _lines(rows.get(recap_id, []), min_chars)
            )
        return out
    if check:
        scrubber = Scrubber(tenant_id) if scrub_names else None
        for recap_id in check:
            signals = client_signals(
                saved[recap_id],
                rows.get(recap_id, []),
                clean=scrubber.text if scrubber else str,
                min_chars=min_chars,
            )
            out[recap_id] = scrubber.deep(signals) if scrubber else signals
    return out


def _is_custom(recap) -> bool:
    from recaps.models import CustomRecap

    return isinstance(recap, CustomRecap)


def _clear_signals(recap) -> None:
    from recaps.models import CustomRecap

    CustomRecap.objects.filter(pk=recap.pk).update(store_signals=None)
    # A later save of this object must not write the old copy back.
    recap.store_signals = None


def _clear_tags(recap, is_custom: bool) -> None:
    from django.db.models import Q

    from recaps.models import RecapAiReview

    RecapAiReview.objects.filter(
        Q(extracted_at__isnull=False)
        | Q(feedback_extract__isnull=False)
        | Q(feedback_source_hash=STOPPED),
        recap_id=recap.pk,
        is_custom=is_custom,
    ).update(feedback_extract=None, feedback_source_hash=WAITING, extracted_at=None)


def tags_wait(recap_id: int, is_custom: bool) -> None:
    """The comments changed while a model was reading them: read them later."""
    from recaps.models import RecapAiReview

    RecapAiReview.objects.update_or_create(
        recap_id=recap_id,
        is_custom=is_custom,
        defaults={
            "feedback_extract": None,
            "feedback_source_hash": WAITING,
            "extracted_at": None,
        },
    )


def clear_saved_text(recap) -> None:
    """Drop both copies, for a caller about to write all the answers again."""
    is_custom = _is_custom(recap)
    if is_custom:
        _clear_signals(recap)
    _clear_tags(recap, is_custom)


def _signals_changed(recap) -> bool:
    from recaps.models import CustomRecap

    saved = (
        CustomRecap.objects.filter(pk=recap.pk)
        .values_list("store_signals", flat=True)
        .first()
    )
    recap.store_signals = saved
    if not isinstance(saved, dict):
        return True
    if MARK_KEY not in saved:
        # Saved before the mark existed, so nothing says which answers these
        # came from. Staff keep them, and a brand only gets what the answers
        # still say (:func:`client_signals`). Working them out again by rule
        # would lose what a model had read.
        return False
    return saved[MARK_KEY] != answers_mark(answer_rows([recap.pk]).get(recap.pk, []))


def _tags_changed(recap, is_custom: bool) -> bool:
    from recaps.models import RecapAiReview
    from recaps.recap_ai import _feedback_snippets, _source_hash

    digest, made_at = (
        RecapAiReview.objects.filter(recap_id=recap.pk, is_custom=is_custom)
        .values_list("feedback_source_hash", "extracted_at")
        .first()
    ) or (None, None)
    if made_at is None:
        return digest == STOPPED
    return digest != _source_hash(_feedback_snippets(recap.pk, is_custom))


def _or_changed(check, *args) -> bool:
    """A copy that cannot be compared is treated as an old one."""
    try:
        return check(*args)
    except Exception:  # noqa: BLE001
        logger.warning("saved text compare failed", exc_info=True)
        return True


def _queue_tags(recap, is_custom: bool) -> None:
    """Only with a background worker: without one the queue would make the
    model call while the person saving waits. The scheduled job makes them then."""
    from recaps.recap_ai import extract_recap_feedback
    from utils.queues import Queue, rq_is_enabled

    if rq_is_enabled():
        Queue("default").add(extract_recap_feedback, int(recap.pk), is_custom)


def waiting_tags(tenant_id: int | None = None):
    """Rows of approved recaps whose tags wait to be made again. Nobody reads the
    tags of a recap before it is approved."""
    from django.db.models import Q

    from recaps.models import CustomRecap, Recap, RecapAiReview

    custom = CustomRecap.objects.filter(approved=True)
    standard = Recap.objects.filter(approved=True)
    if tenant_id is not None:
        custom = custom.filter(tenant_id=tenant_id)
        standard = standard.filter(event__tenant_id=tenant_id)
    return RecapAiReview.objects.filter(
        Q(is_custom=True, recap_id__in=custom.values("pk"))
        | Q(is_custom=False, recap_id__in=standard.values("pk")),
        feedback_source_hash__startswith=WAITING,
    ).order_by("feedback_source_hash", "id")


def make_waiting_tags(*, tenant_id: int | None = None, until: float) -> int:
    """Make the waiting tags, for a scheduled job: one model call for each recap,
    none started after ``until`` (``time.monotonic``). A recap that gives nothing
    is left alone after a few tries, until someone edits or approves it again.
    How many recaps got an answer."""
    from recaps.models import RecapAiReview
    from recaps.recap_ai import _api_key_configured, extract_recap_feedback

    if not _api_key_configured():
        return 0
    made = 0
    for pk, recap_id, is_custom, mark in list(
        waiting_tags(tenant_id).values_list("pk", "recap_id", "is_custom", "feedback_source_hash")
    ):
        if time.monotonic() >= until:
            break
        extract_recap_feedback(recap_id, is_custom)
        tried = mark.count("+") + 1
        # Still marked: too little text, or no answer from the model.
        left = RecapAiReview.objects.filter(pk=pk, feedback_source_hash=mark).update(
            feedback_source_hash=f"{mark}+" if tried < _TRIES else STOPPED
        )
        made += not left
    return made


def _refresh(recap) -> None:
    from recaps.report_cache import bump_tenant_report_cache
    from recaps.store_signals import save_rule_signals

    is_custom = _is_custom(recap)
    tags = _or_changed(_tags_changed, recap, is_custom)
    signals = is_custom and _or_changed(_signals_changed, recap)
    if tags:
        _clear_tags(recap, is_custom)
    if signals:
        _clear_signals(recap)
        try:
            recap.store_signals = save_rule_signals(recap)
        except Exception:  # noqa: BLE001
            logger.warning("store signals rebuild failed recap=%s", recap.pk, exc_info=True)
    if tags or signals:
        # These writes skip the save signals that expire the stored reports.
        bump_tenant_report_cache(
            recap.tenant_id if is_custom else getattr(recap.event, "tenant_id", None)
        )
    if tags:
        try:
            _queue_tags(recap, is_custom)
        except Exception:  # noqa: BLE001
            logger.warning("feedback tags not queued recap=%s", recap.pk)


def refresh_saved_text(*recaps) -> None:
    """After an edit of an answer, and on approval. Never raises and never calls
    a model."""
    for recap in recaps:
        try:
            _refresh(recap)
        except Exception:  # noqa: BLE001
            logger.warning(
                "saved text refresh failed recap=%s", getattr(recap, "pk", None), exc_info=True
            )
