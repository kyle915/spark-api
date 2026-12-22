"""Brand ambassador privacy for everything the MCP returns.

Rule (Kyle): brands must not be able to pull BA information out of Spark
through an AI app. No tool returns an ambassador's name, phone, email,
address, payment or document data, or GPS; there is no ambassador listing or
search tool; recaps and events say "Brand ambassador" or give a count.

The tools are written so they never select those columns in the first place.
This module is the second line of defence, run over every string a tool
returns before it leaves the server:

* any e-mail address, phone number or social security number is replaced;
* the full name (and stand-in name) of every ambassador who has worked for
  the brand is replaced with "a brand ambassador" — this catches a name
  that slipped into free text such as a store label or a reviewed weekly
  summary someone edited by hand.
"""

from __future__ import annotations

import re
import unicodedata

from django.core.cache import cache

BA_LABEL = "a brand ambassador"
REDACTED_EMAIL = "[email removed]"
REDACTED_PHONE = "[phone removed]"
REDACTED_NUMBER = "[number removed]"

# An address with a space round the "@", or "(at)" for it, ends in one of
# these, so "met us @ store.We had" is not read as an address.
_ENDINGS = (
    r"(?:com|net|org|edu|gov|mil|info|biz|app|co|io|ai|us|ca|uk|me|tv|test|example)"
)
_EMAIL_RE = re.compile(
    r"[\w.%+\-]{1,64}(?:"
    r"@(?:[\w\-]+\.)+[^\W\d_]{2,}"
    r"|\s{0,2}(?:@|[(\[{]\s?at\s?[)\]}])\s{0,2}"
    r"(?:[\w\-]+(?:\.|\s?[(\[{]\s?dot\s?[)\]}]\s?|\s+dot\s+))+" + _ENDINGS + r"\b"
    r"|\s+at\s+[\w\-]+\s+dot\s+(?:com|net|org|edu|co)\b"
    r")",
    re.IGNORECASE,
)

_DASH = r"\-\u2010-\u2015\u2212"
# What people put between the groups of a phone number: nothing, a space, or a
# point, dash ("--" too) or slash with or without spaces round it.
_GROUP_GAP = rf"(?:\s{{0,2}}[.{_DASH}/]{{1,2}}\s{{0,2}}|\s{{0,2}})"
# North American numbers in the usual written forms: (415) 555-0134,
# 415-555-0134, 415.555.0134, 415 - 555 - 0134, 415/555/0134, 4155550134,
# with +1 before or "x12" after. Store numbers ("#725"), prices and dates do
# not match: ten digits in phone grouping are required.
_PHONE_RE = re.compile(
    rf"(?<!\w)(?:\+?1{_GROUP_GAP})?(?:\(\s?\d{{3}}\s?\)|\d{{3}}){_GROUP_GAP}"
    rf"\d{{3}}{_GROUP_GAP}\d{{4}}(?:\s?(?:x|ext\.?)\s?\d{{1,5}})?(?!\w)",
    re.IGNORECASE,
)
# The same ten digits one at a time, and a number that starts with a country code.
_SPELLED_PHONE_RE = re.compile(
    rf"(?<!\w)(?:\+?1[\s.{_DASH}])?[2-9](?:[\s.{_DASH}]\d){{2}}[\s.{_DASH}][2-9]"
    rf"(?:[\s.{_DASH}]\d){{6}}(?!\w)"
)
_ABROAD_PHONE_RE = re.compile(rf"(?<!\w)(?:\+|011[\s.\-])\d(?:[\s.(){_DASH}/]{{0,2}}\d){{7,14}}(?!\w)")
# "+45 12/22/2026" is a change and a date.
_DATE_IN_RE = re.compile(r"(?<!\d)(?:\d{1,2}([/.\-])\d{1,2}\1(?:19|20)\d\d|20\d\d-\d\d-\d\d)(?!\d)")

# 123-45-6789, the way a social security number is written.
_ID_NUMBER_RE = re.compile(
    rf"(?<![\w$#.,/{_DASH}])\d{{3}}(?:\s?[.{_DASH}]\s?\d{{2}}\s?[.{_DASH}]\s?|\s\d{{2}}\s)"
    rf"\d{{4}}(?![\w/{_DASH}]|[.,]\d)"
)
_ID_NUMBER_NAMED_RE = re.compile(
    rf"\b((?:ssn|ss\s?\#|social\s+security(?:\s+(?:number|no\.?))?)\s?[:#]{{0,2}}\s?(?:is\s+)?\#?)"
    rf"\d{{3}}[\s.{_DASH}/]{{0,3}}\d{{2}}[\s.{_DASH}/]{{0,3}}\d{{4}}(?!\d)",
    re.IGNORECASE,
)

_CACHE_SECONDS = 300


# A ten-digit product code ("UPC 0123456789") is written like a bare phone
# number. After the word "item" or "plus" it is a code only when no phone
# number could have those digits.
_CODE_BEFORE_RE = re.compile(
    r"\b(?:upcs?|skus?|gtins?|eans?|plu|barcodes?|product\s+code"
    r"|item\s+(?:code|number|no\.?|\#))"
    r"(?:\s+(?:code|number|no\.?))?\s*[:#]?\s*$",
    re.IGNORECASE,
)
_MAYBE_CODE_BEFORE_RE = re.compile(r"\b(?:plus|items?)\s*[:#]?\s*$", re.IGNORECASE)
_PHONE_SHAPED_RE = re.compile(r"\+?1?[2-9]\d{2}[2-9]\d{6}")
# "355 / 473 / 1000 ml" is a list of sizes, "$250/300/1000" one of prices and
# "250 / 300 / 1000" one of counts.
_SIZE_AFTER_RE = re.compile(
    r"\s?(?:ml|cl|l|oz|ounces?|g|mg|kg|lbs?|ct|pk|packs?|cans?|bottles?|cases?|units?|"
    r"samples?|people|shoppers|consumers|%|percent)(?!\w)",
    re.IGNORECASE,
)
_PLAIN_GAPS_RE = re.compile(r"\+?1?[\s.\-]?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}")


def _before(match: re.Match) -> str:
    return match.string[max(0, match.start() - 40) : match.start()]


def _follows_code(match: re.Match) -> bool:
    return bool(_CODE_BEFORE_RE.search(_before(match)))


def _is_phone(match: re.Match) -> bool:
    found = re.split(r"\s?[xXeE]", match.group())[0]
    digits = re.sub(r"\D", "", found)
    if found.isdigit():
        if _follows_code(match):
            return False
        maybe_code = _MAYBE_CODE_BEFORE_RE.search(_before(match))
        return not maybe_code or bool(_PHONE_SHAPED_RE.fullmatch(digits))
    if _PLAIN_GAPS_RE.fullmatch(found):
        return True
    # A slash, a long dash or a gap of more than one character.
    if not _PHONE_SHAPED_RE.fullmatch(digits):
        return False
    if "/" in found and all(part.endswith("0") for part in re.findall(r"\d+", found)):
        return False
    return not (
        _before(match).rstrip().endswith("$")
        or _SIZE_AFTER_RE.match(match.string, match.end())
    )


def has_phone(text: str) -> bool:
    return (
        any(_is_phone(m) for m in _PHONE_RE.finditer(text))
        or bool(_SPELLED_PHONE_RE.search(text))
        or any(not _DATE_IN_RE.search(m.group()) for m in _ABROAD_PHONE_RE.finditer(text))
    )


def remove_phones(text: str, label: str = REDACTED_PHONE) -> str:
    text = _PHONE_RE.sub(lambda m: label if _is_phone(m) else m.group(), text)
    text = _SPELLED_PHONE_RE.sub(label, text)
    return _ABROAD_PHONE_RE.sub(
        lambda m: m.group() if _DATE_IN_RE.search(m.group()) else label, text
    )


def remove_contact_details(
    text: str,
    *,
    email: str = REDACTED_EMAIL,
    phone: str = REDACTED_PHONE,
    number: str = REDACTED_NUMBER,
) -> str:
    """``text`` without email addresses, phone numbers and numbers written like
    a social security number. The one cleaner for comments, store signals and
    everything the connector returns; each caller says what to put there."""
    text = remove_phones(_EMAIL_RE.sub(email, text), phone)
    text = _ID_NUMBER_NAMED_RE.sub(lambda m: m.group(1) + number, text)
    return _ID_NUMBER_RE.sub(
        lambda m: m.group()
        if _follows_code(m) or _SIZE_AFTER_RE.match(m.string, m.end())
        else number,
        text,
    )


_WORD_RE = re.compile(r"(?:[^\W_]|[\u0300-\u036f])+(?:['’‘ʼ`´](?:[^\W_]|[\u0300-\u036f])+)*")
_POSSESSIVE_RE = re.compile(r"['’‘ʼ`´]s$", re.IGNORECASE)
_APOSTROPHES_RE = re.compile(r"['’‘ʼ`´]")
# What may stand between two words of one name: a space (a double, fixed or
# line-break one too), a hyphen, or the point after an initial. Never a comma
# or the end of a sentence.
_GAP_RE = re.compile(r"\.?(?:[^\S\n]*\n?[^\S\n]*|[-‐‑_])")
_COMMA_GAP_RE = re.compile(r",[^\S\n]*")
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
# "In Austin May was the strongest month" is not about someone named Austin May.
_CALENDAR = frozenset(
    "january february march april may june july august september october november "
    "december monday tuesday wednesday thursday friday saturday sunday spring "
    "summer fall autumn winter".split()
)
_PLACE_WORDS = frozenset({"in", "around", "near", "outside", "across", "throughout"})
_FOLD = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "ð": "d", "ı": "i", "æ": "ae", "œ": "oe"})


def fold_name(word: str) -> str:
    """``word`` without case, accents or apostrophes."""
    plain = unicodedata.normalize("NFKD", word).casefold().translate(_FOLD)
    return _APOSTROPHES_RE.sub(
        "", "".join(c for c in plain if not unicodedata.combining(c))
    )


class NameMatcher:
    """Finds people's names in free text however they were typed: with another
    apostrophe, accent or spacing, with or without a middle name or "Jr.", or
    as "Last, First". Used like a compiled pattern (``search``, ``sub``)."""

    def __init__(self, names: list[list[str]]):
        self._by_first: dict[str, list[list[str]]] = {}
        self._by_last: dict[str, list[list[str]]] = {}
        for words in names:
            self._by_first.setdefault(words[0], []).append(words)
            if len(words) > 1 and words[-1] not in _CALENDAR:
                self._by_last.setdefault(words[-1], []).append(words)

    @staticmethod
    def _words(text: str) -> list[tuple[str, int, int]]:
        out = []
        for m in _WORD_RE.finditer(text):
            end = m.end()
            owner = _POSSESSIVE_RE.search(m.group())
            if owner:
                end -= len(owner.group())
            out.append((fold_name(text[m.start() : end]), m.start(), end))
        return out

    def _spans(self, text: str):
        words = self._words(text)
        at = 0
        while at < len(words):
            found = self._match_at(text, words, at)
            if found is None:
                at += 1
                continue
            first, last = found
            yield words[first][1], words[last][2]
            at = last + 1

    def _match_at(self, text, words, at) -> tuple[int, int] | None:
        word = words[at][0]
        best: tuple[int, int] | None = None
        for name in self._by_first.get(word, ()):
            last = self._forward(text, words, at, name)
            if last is not None and (best is None or last > best[1]):
                best = (at, last)
        if best is None:
            for name in self._by_last.get(word, ()):
                best = self._last_name_first(text, words, at, name)
                if best is not None:
                    break
        return best

    @staticmethod
    def _joined(text, words, left: int) -> bool:
        gap = text[words[left][2] : words[left + 1][1]]
        if gap.startswith(".") and len(words[left][0]) > 1:
            return False
        return bool(_GAP_RE.fullmatch(gap))

    @staticmethod
    def _capital(text, words, i: int) -> bool:
        return text[words[i][1]].isupper()

    def _forward(self, text, words, at: int, name: list[str]) -> int | None:
        if len(name) == 1:
            return at
        middles = set(name[1:-1])
        extra = 0
        for i in range(at + 1, min(at + len(name) + 2, len(words))):
            if not self._joined(text, words, i - 1):
                return None
            word = words[i][0]
            if word == name[-1]:
                if word in _CALENDAR and self._is_a_date(text, words, at, i):
                    return None
                return self._with_suffix(text, words, i)
            if word in middles or len(word) == 1:
                continue
            # One middle name the profile does not have.
            if extra or not (
                self._capital(text, words, i) and self._capital(text, words, at)
            ):
                return None
            extra += 1
        return None

    @staticmethod
    def _is_a_date(text, words, at: int, i: int) -> bool:
        after = text[words[i][2] :]
        if _POSSESSIVE_RE.match(after[:2]):
            return False
        return bool(re.match(r"\s+\d", after)) or (
            at > 0 and words[at - 1][0] in _PLACE_WORDS
        )

    def _with_suffix(self, text, words, i: int) -> int:
        if i + 1 < len(words) and words[i + 1][0] in _NAME_SUFFIXES:
            gap = text[words[i][2] : words[i + 1][1]]
            if re.fullmatch(r",?[^\S\n]*", gap):
                return i + 1
        return i

    def _last_name_first(self, text, words, at: int, name) -> tuple[int, int] | None:
        if at + 1 >= len(words) or words[at + 1][0] != name[0]:
            return None
        if not _COMMA_GAP_RE.fullmatch(text[words[at][2] : words[at + 1][1]]):
            return None
        if not (self._capital(text, words, at) and self._capital(text, words, at + 1)):
            return None
        middles = set(name[1:-1])
        first, last = at, at + 1
        while first and words[first - 1][0] in middles and self._joined(text, words, first - 1):
            first -= 1
        while (
            last + 1 < len(words)
            and self._joined(text, words, last)
            and (words[last + 1][0] in middles or len(words[last + 1][0]) == 1)
            and self._capital(text, words, last + 1)
            and words[last + 1][0] not in {"i", "a"}
        ):
            last += 1
        return first, last

    def search(self, text: str) -> bool:
        return next(iter(self._spans(text)), None) is not None

    def sub(self, label: str, text: str) -> str:
        out: list[str] = []
        done = 0
        for start, end in self._spans(text):
            out += [text[done:start], label]
            done = end
        return "".join(out) + text[done:]


def _name_words(name: str) -> list[str]:
    return [w for w, _s, _e in NameMatcher._words(name) if w not in _NAME_SUFFIXES]


def _split_names(name: str) -> list[str]:
    """The people in one typed name: "Dana Reyes / Pat Kelly" is two, and
    "Reyes, Dana" is one."""
    turned = re.fullmatch(r"\s*([^\s,]+)\s*,\s*([^\s,]+)\s*", name)
    if turned and turned.group(2).strip(".").casefold() not in _NAME_SUFFIXES:
        return [f"{turned.group(2)} {turned.group(1)}"]
    parts = [p for p in re.split(r"[/&,;+()|]|\band\b", name) if len(_name_words(p)) > 1]
    return parts or [name]


def _name_pattern(names: list[str]) -> NameMatcher | None:
    found: set[tuple[str, ...]] = set()
    for name in names:
        for part in _split_names(name):
            words = _name_words(part)
            if words and len(" ".join(part.split())) >= 5:
                found.add(tuple(words))
    return NameMatcher([list(words) for words in sorted(found)]) if found else None


# Typed where a stand-in's name belongs, but not anyone's name.
_NOT_A_NAME = frozenset(
    "brand ambassador ambassadors ba bas the team field staff store manager demo "
    "rep reps ignite test unknown none na tbd".split()
)
# What a chain's full name may add to the name people use for it.
_STORE_ENDINGS = frozenset(
    "and more market markets store stores supermarket supermarkets grocery the".split()
)


def _store_words(tenant_id: int) -> set[tuple[str, ...]]:
    from events.models import Request, Retailer

    out: set[tuple[str, ...]] = set()
    for names in (
        Retailer.objects.filter(tenant_id=tenant_id).values_list("name", flat=True),
        Request.objects.filter(tenant_id=tenant_id)
        .exclude(retailer_name__isnull=True)
        .exclude(retailer_name="")
        .values_list("retailer_name", flat=True),
    ):
        for name in names.distinct():
            words = [w for w in _name_words(name) if not w.isdigit()]
            while words:
                out.add(tuple(words))
                if words[-1] not in _STORE_ENDINGS:
                    break
                words = words[:-1]
    return out


def ambassador_names(tenant_id: int) -> list[str]:
    """Full names of everyone who has worked a shift or filed a recap for the
    brand, plus stand-in names typed on recaps. Cached briefly per tenant."""
    key = f"spark_mcp:ba_names:{tenant_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    from ambassadors.models import AmbassadorEvent
    from recaps.models import CustomRecap, Recap

    pairs: set[tuple[str, str]] = set()
    for qs, prefix in (
        (AmbassadorEvent.objects.filter(tenant_id=tenant_id), "ambassador__user__"),
        (CustomRecap.objects.filter(tenant_id=tenant_id), "ambassador__user__"),
        (Recap.objects.filter(event__tenant_id=tenant_id), "ambassador__user__"),
    ):
        pairs.update(
            qs.exclude(**{f"{prefix}first_name": ""})
            .values_list(f"{prefix}first_name", f"{prefix}last_name")
            .distinct()
        )
    names: set[str] = set()
    typed: set[str] = set()
    for first, last in pairs:
        full = " ".join(f"{first or ''} {last or ''}".split())
        if " " in full:
            names.add(full)
    for qs in (
        CustomRecap.objects.filter(tenant_id=tenant_id),
        Recap.objects.filter(event__tenant_id=tenant_id),
    ):
        for raw in qs.exclude(external_ba_name__isnull=True).exclude(
            external_ba_name=""
        ).values_list("external_ba_name", flat=True).distinct():
            cleaned = " ".join(str(raw).split())
            if cleaned:
                typed.add(cleaned)
    if typed:
        # A stand-in's name is typed by hand, and some recaps hold the store or
        # a job title there. Hiding "Total Wine" would hide the store.
        stores = _store_words(tenant_id)
        names |= {
            name
            for name in typed
            if tuple(words := _name_words(name)) not in stores
            and not set(words) <= _NOT_A_NAME
        }
    result = sorted(names)
    cache.set(key, result, _CACHE_SECONDS)
    return result


class Scrubber:
    def __init__(self, tenant_id: int):
        self._names = _name_pattern(ambassador_names(tenant_id))

    def text(self, value: str) -> str:
        value = remove_contact_details(value)
        if self._names is not None:
            value = self._names.sub(BA_LABEL, value)
        return value

    scrub = text

    def deep(self, payload):
        """Scrub every string in a JSON-shaped payload (keys left alone)."""
        if isinstance(payload, str):
            return self.text(payload)
        if isinstance(payload, list):
            return [self.deep(v) for v in payload]
        if isinstance(payload, dict):
            # Spark permalinks are built here from uuids, never from data.
            return {
                k: (v if k == "url" else self.deep(v)) for k, v in payload.items()
            }
        return payload
