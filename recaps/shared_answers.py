"""What a recap answer shows outside Ignite staff.

Every copy of a recap reads this one rule: the recap page, the PDFs, the Excel
files, the share page, the data feed, the client's Google Sheet, the field
report and the decks. It goes by the question's label:

* the ambassador's name is shown as "First L.";
* the ambassador's phone, email or address is left out;
* a question marked internal ("Internal notes") is left out.

Every other answer is shown as typed. A label has to be about the ambassador
from end to end, so "Store Associate Spoken To", "First name" (the store clerk
on the sign-off), "Event Name" or "Brand Ambassador feedback" never match.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from utils.graphql.ba_privacy import short_ba_name

NAME = "name"
LAST_NAME = "last_name"
CONTACT = "contact"
INTERNAL = "internal"

_INTERNAL_RE = re.compile(
    r"\binternal\b(?!\s+temp)|\bops\s+(?:notes?|feedback)\b|"
    r"\b(?:ignite|staff|office)\s+(?:use\s+)?only\b",
    re.IGNORECASE,
)
# A label that opens with the ambassador's name, whatever follows it.
_NAME_FIRST_RE = re.compile(
    r"^\s*(?:ba|brand\s+ambassador|ambassador)(?:['\u2019]s)?\s+(?:full\s+)?name\b",
    re.IGNORECASE,
)
# The ambassador's contact details inside a longer label.
_CONTACT_RE = re.compile(
    r"\b(?:bas?|ambassadors?)(?:['\u2019]s?)?\s+(?:\w+\s+)?"
    r"(?:e-?mail|phone|cell|mobile|contact\s+(?:info|number|details)|"
    r"(?:home|street|mailing)\s+address|address)\b",
    re.IGNORECASE,
)
_COUNT_RE = re.compile(r"^\W*(?:total\s+)?(?:number|no\.?|#)\s+of\b|^\W*how\s+many\b", re.I)

# The words of a short label, by what they say.
_PERSON = frozenset("ba bas ambassador ambassadors rep reps promoter promoters".split())
_NAMES = frozenset("name names surname surnames".split())
_REACH = frozenset(
    "email emails mail phone phones telephone tel cell cellphone mobile address "
    "number info information details".split()
)
_OTHER = frozenset(
    "your first last full initial contact the of for a and or is are was were who what "
    "please enter type print provide assigned required optional e home street mailing "
    "personal work best primary text".split()
)
_KNOWN = _PERSON | _NAMES | _REACH | _OTHER


def _label_words(label: str) -> frozenset[str]:
    text = re.sub(r"['\u2019]s?\b", "", label.lower())
    text = re.sub(r"\bbrand[\s_-]+(?=ambassador)|\bfield[\s_-]+(?=reps?\b)", "", text)
    text = re.sub(r"\d+(?:st|nd|rd|th)?", " ", text)
    return frozenset(re.findall(r"[^\W_]+", text))


@lru_cache(maxsize=4096)
def answer_kind(label: str | None) -> str | None:
    """NAME, LAST_NAME, CONTACT or INTERNAL; None for every other question."""
    text = (label or "").strip()
    if not text:
        return None
    if _INTERNAL_RE.search(text):
        return INTERNAL
    words = _label_words(text)
    if words and words <= _KNOWN and not _COUNT_RE.search(text):
        person = bool(words & _PERSON)
        mine = "your" in words
        if words & _NAMES:
            # "Your contact name" is somebody at the store.
            both = {"first", "last"} <= words or "full" in words
            if person or (mine or both) and "contact" not in words:
                last_only = "first" not in words and (
                    "last" in words or bool(words & {"surname", "surnames"})
                )
                return LAST_NAME if last_only else NAME
        elif words & _REACH and (person or mine):
            return CONTACT
        elif person:
            return NAME
    if _NAME_FIRST_RE.match(text):
        return NAME
    if _CONTACT_RE.search(text):
        return CONTACT
    return None


def is_ba_name_label(label: str | None) -> bool:
    """The question asks who the ambassador is."""
    return answer_kind(label) in (NAME, LAST_NAME)


def is_left_out_label(label: str | None) -> bool:
    """The question is left out: ambassador contact details, or internal."""
    return answer_kind(label) in (CONTACT, INTERNAL)


def is_private_label(label: str | None) -> bool:
    """The answer is never shown as typed, so it is no comment to quote."""
    return answer_kind(label) is not None


def shared_answer(label: str | None, value: Any, *, include_internal: bool = False) -> Any:
    """``value`` as a non-staff reader may see it; None when it is left out.

    ``include_internal`` is for a file Ignite staff asked to hold internal
    notes. Names and contact details follow the rule in every file."""
    kind = answer_kind(label)
    if not value or kind is None or (kind == INTERNAL and include_internal):
        return value
    if kind == NAME:
        return short_ba_name(value) or None
    if kind == LAST_NAME:
        text = str(value).strip()
        return f"{text[0].upper()}." if text else None
    return None
