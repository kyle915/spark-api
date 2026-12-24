"""Keeps private details out of the ordinary log lines.

The console formatter runs every finished line, traceback included, through
:func:`clean`: email addresses, phone numbers, passwords, codes, signed links,
the keys in web addresses and the values the database repeats in its errors are
replaced before anything is written. Lines should still be written without them;
this is for the ones that carry somebody else's text, such as an error from the
mail provider or the database.

A long text is cut before any pattern sees it. Every pattern still has to take
time in proportion to the length of the text, whatever the text is: a match may
only start where a word starts, and a value that has no end runs to the end of
its line or of the text.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time

# A line longer than this keeps its beginning and its end. One request can write
# a hundred lines that repeat what was sent, so this decides what they cost. The
# error monitor keeps a longer copy of a traceback.
MAX_TEXT = 10_000
# How much text is cleaned for one request. One request can write thousands of
# lines. After this a line keeps only the words that come from our own code.
MAX_REQUEST_TEXT = 200_000
# A thread that a request started does not know its request: a photo that is
# converted, for example. Those lines share the same amount for this many seconds.
BACKGROUND_SECONDS = 10
_background: dict = {"since": 0.0}
# Scheduled jobs write a line for each record they handle. Only our own timers
# get as far as writing any.
_JOB_PATHS = ("/internal/", "/api/tasks/")

_EMAIL = re.compile(r"(?<![\w.+%\-])[\w.+%\-]+(?:@|%40)[\w\-]+(?:\.[\w\-]+)+")
_URL_VALUE = re.compile(
    r"([?&](?:key|token|t|h|q|sig|signature|access_token|id_token|code|address|"
    r"x-goog-signature|x-goog-credential|googleaccessid)=)[^&\s\"'<>)]+",
    re.I,
)
# What django.core.signing makes, and JSON web tokens.
_SIGNED = re.compile(
    r"(?<![\w\-.])[\w\-.]{8,}:[\w\-]{4,8}:[\w\-]{27,}"
    r"|(?<![\w\-])(?:eyJ[\w\-]{8,}\.[\w\-]{8,}|[\w\-]{10,}\.eyJ[\w\-]{8,})\.[\w\-]{8,}"
)
_LONG_PART = re.compile(r"(?<=/)(?=[^/\s]*\d)[\w\-:.=~%]{20,}")

# The short code in a check-in or training link. The activity log names it the
# same way, in capitals or not.
_LINK_CODE = re.compile(r"\bcode=([A-Za-z0-9]{1,8}-[A-Za-z0-9]{4,12})\b")
_LINK_PAGES = ("events.checkin_views", "academy.training_views", "ambassadors.checkin_web")
_ANY_CODE = re.compile(r"\bcode=[ \t]{0,5}([^\s:,]+)")

# ``name=``, ``name:``, ``'name':`` and ``"name":``. What follows is only read
# when the name is one of those below.
_NAMED = re.compile(r"(?<![\w\-])([\w\-]{1,200})((?:\\{0,3}['\"])?[ \t]{0,3}(?:=|:)[ \t]{0,3})")
_SECRET = re.compile(
    r"passw(?:or)?d|passcode|passphrase|secret|token|api[_\-]?key|private[_\-]?key|"
    r"authorization|signature|credential|cookie|session[_\-]?(?:id|key)|(?:^|_)otp|(?:^|_)jwt",
    re.I,
)
_ALWAYS_SECRET = re.compile(r"passw|passcode|passphrase|secret|otp|private|authorization", re.I)
_CODE = re.compile(
    r"^(?:(?:reset|login|log[_\-]?in|sign[_\-]?in|verification|verify|auth|security|access|"
    r"confirmation|one[_\-]?time|sms|email|phone|mfa)[_\-]?)?code[12]?$|^pin$",
    re.I,
)
_PERSON = re.compile(
    r"^(?:(?:first|last|middle|full|given|family|legal|preferred|maiden)[_\-]?name|user[_\-]?name|"
    r"(?:[a-z]+[_\-]?)?(?:phone|mobile)(?:[_\-]?number)?|ssn|dob|birth[_\-]?(?:day|date)|"
    r"date[_\-]?of[_\-]?birth|(?:home|mailing)[_\-]?address)$",
    re.I,
)
_QUOTED = re.compile(r"[bru]?(?:'(?:[^'\\\n]|\\.)*(?:'|(?=\n)|\Z)|\"(?:[^\"\\\n]|\\.)*(?:\"|(?=\n)|\Z))")
# JSON inside JSON: \\"password\\": \\"...\\".
_ESCAPED = re.compile(r"\\{1,3}(['\"])[^\n]*?(?:\\{1,3}\1|(?=\n)|\Z)")
_QUOTES = re.compile(r"\A(?:[bru]?|\\{0,3})['\"]|\\{0,3}['\"]\Z")
_DIGIT = re.compile(r"\d")
_BARE = re.compile(r"(?:(?:Bearer|JWT|Basic|Token)[ \t]{1,3})?[^\s'\",;&(){}\[\]<>]+", re.I)
_MORE_WORDS = re.compile(r"(?: [A-Z][\w'\-]{0,40}){1,3}")
_NOTHING = {"none", "null", "true", "false", "", "undefined", "missing", "[hidden]", "[email]"}
_BEARER = re.compile(
    r"\b(Bearer|JWT)[ \t]{1,3}(?=[\w~+/=\-]{0,400}(?:\d|[._]\w))[\w.~+/=\-]{6,}", re.I
)

_PHONE = re.compile(
    r"(?<![\w+])\+\d{8,15}(?!\d)"
    r"|(?<![\w.\-/])(?:\+?1[ .\-]?)?(?:\(\d{3}\) ?|\d{3}[ .\-])\d{3}[ .\-]\d{4}(?![\w\-])"
)
_SSN = re.compile(r"(?<![\w.\-])\d{3}-\d{2}-\d{4}(?![\w\-])")

# What the database repeats back. A value can hold anything, brackets and new
# lines included, so it ends only at words that Postgres or Python writes.
_PART_ENDS = r"\n\n(?:The above exception|During handling)|\nTraceback \(most recent|\Z"
_ROW = re.compile(rf"(Failing row contains \().*?(?={_PART_ENDS})", re.S)
_KEY = re.compile(
    r"(Key \()((?:[^K]|K(?!ey \()){1,300}?)(\)=\()(.*?)"
    rf"(?:(\)) ?(?=already exists|is not present|is still referenced|conflicts with)|(?={_PART_ENDS}))",
    re.S,
)
_VALUE_STARTS = ("Key (", "Failing row contains (")
_ID_COLUMNS = re.compile(r"(?:\w*_)?(?:id|uuid)(?:, ?(?:\w*_)?(?:id|uuid))*")
_ID_VALUES = re.compile(r"[0-9a-fA-F\-, ]{1,200}")
_SQL_LINE = re.compile(r"(\bLINE \d{1,6}: )[^\n]+")
_BAD_VALUE = re.compile(
    r"((?:invalid input (?:syntax|value) for [\w ]{1,40}|invalid literal for \w{1,10}\(\) with base \d{1,3}"
    r"|could not convert string to \w{1,12}|Invalid isoformat string|value out of range): ?)"
    r"(?:'[^\n]*'|\"[^\n]*\")",
    re.I,
)
# Django's words for a value that does not fit its field.
_NOT_A_NUMBER = re.compile(r"(\bexpected a number but got )[^\n]+")
_NOT_VALID = re.compile(r"(?m)^([^“\n]*)“.*”(?= (?:is not a|value (?:has|must)))")


def link_ref(code) -> str | None:
    """The code for a typed link code. Links open in capitals or not."""
    from utils.security_log import ref

    return ref(str(code or "").strip().upper())


def _link_code(match: re.Match) -> str:
    code = match[1]
    if code != code.upper() and not any(c.isdigit() for c in code):
        return match[0]  # words, such as code=not-found
    return f"link_ref={link_ref(code)}"


def _keeps(name: str, sign: str, value: str) -> bool:
    """Whether the value of a named setting can stay as it is."""
    quoted = value[-1] in "'\"" or value[0] in "'\"\\"
    plain = _QUOTES.sub("", value).lower()
    digits = plain.isdigit()
    if plain in _NOTHING:
        return True
    if _SECRET.search(name):
        if _ALWAYS_SECRET.search(name):
            return False
        if digits and len(plain) < 6:
            return True  # a count, such as max_tokens=800
        # "token: expired" is a sentence, "token: a1b2" is not.
        return sign == ":" and not quoted and len(plain) < 20 and not _DIGIT.search(plain)
    if _PERSON.match(name):
        return sign == ":" and not quoted and not _DIGIT.search(plain)
    return not (digits and (4 if quoted else 6) <= len(plain) <= 8)


def _in_source(text: str, at: int) -> bool:
    """Whether this is a line of our own code in a traceback, not a value."""
    end = at
    for _ in range(6):
        start = text.rfind("\n", max(0, end - 400), end) + 1
        if not start or not text.startswith("    ", start):
            return False
        end = start - 1
        above = text.rfind("\n", max(0, end - 400), end) + 1
        if text.startswith('  File "', above):
            return True
    return False


def _named_values(text: str) -> str:
    kept, at, found = [], 0, _NAMED.search(text)
    while found is not None:
        name, sign, start = found[1], found[2].strip("\\'\" \t"), found.end()
        if _SECRET.search(name) or _PERSON.match(name) or _CODE.search(name):
            value = _QUOTED.match(text, start) or _ESCAPED.match(text, start)
            # The start of a bare value is enough to decide.
            seen = value or _BARE.match(text, start, start + 64)
            if (
                seen is not None
                and not _keeps(name, sign, seen[0])
                and not _in_source(text, found.start())
            ):
                value = value or _BARE.match(text, start) or seen
                end = value.end()
                if value[0][:1] not in "'\"\\" and name.lower().endswith("name"):
                    more = _MORE_WORDS.match(text, end)
                    end = more.end() if more else end
                kept += [text[at:start], "[hidden]"]
                at = start = end
        found = _NAMED.search(text, start)
    if not kept:
        return text
    kept.append(text[at:])
    return "".join(kept)


def _key(match: re.Match) -> str:
    ids = _ID_COLUMNS.fullmatch(match[2]) and _ID_VALUES.fullmatch(match[4])
    value = match[4] if ids else "[hidden]"
    return f"{match[1]}{match[2]}{match[3]}{value}{') ' if match[5] else ')'}"


def _database_values(text: str) -> str:
    if "Failing row" in text:
        text = _ROW.sub(r"\1[hidden])", text)
    if "Key (" in text:
        text = _KEY.sub(_key, text)
    if "LINE " in text:
        text = _SQL_LINE.sub(r"\1[hidden]", text)
    text = _NOT_A_NUMBER.sub(r"\1[hidden]", text)
    text = _NOT_VALID.sub(r"\1[hidden]", text)
    return _BAD_VALUE.sub(r"\1[hidden]", text)


def shorter(text: str, most: int = MAX_TEXT) -> str:
    """The beginning and the end, both cut between words."""
    if len(text) <= most:
        return text
    head = text[: most * 2 // 3]
    tail = text[-most // 3 :]
    head = head[: max(head.rfind(" "), head.rfind("\n"), 0)]
    line = tail.find("\n")
    tail = tail[line + 1 :] if line >= 0 else ""
    # A database value that starts in the part that is left out, or right before
    # it, can still be going on after it. Then the end is part of that value.
    start, end = max(len(head) - 400, 0), len(text) - len(tail)
    if tail and any(text.find(words, start, end) >= 0 for words in _VALUE_STARTS):
        tail = f"Failing row contains (\n{tail}"
    return f"{head} [cut] {tail}"


def clean(text: str) -> str:
    text = _database_values(shorter(text))
    if "@" in text or "%40" in text:
        text = _EMAIL.sub("[email]", text)
    if "=" in text:
        text = _URL_VALUE.sub(r"\1[hidden]", text)
        text = _LINK_CODE.sub(_link_code, text)
    text = _SIGNED.sub("[hidden]", text)
    if "=" in text or ":" in text:
        text = _named_values(text)
    text = _BEARER.sub(r"\1 [hidden]", text)
    return _SSN.sub("[hidden]", _PHONE.sub("[phone]", text))


def _route_only(record: logging.LogRecord, text: str) -> str:
    """Django names the address it refused ("Not Found: /api/public/report/...").
    For a shared link that address is the link, so name the route instead."""
    request = getattr(record, "request", None)
    path = getattr(request, "path", None)
    if not path or path not in text:
        return text
    route = getattr(getattr(request, "resolver_match", None), "route", None)
    return text.replace(path, f"/{route}" if route else _LONG_PART.sub("[hidden]", path))


def _over_the_limit(length: int = 0) -> bool:
    """Count what was written. True when it is too much already."""
    from utils.security_log import current

    context = current()
    if context is None:
        if threading.current_thread() is threading.main_thread():
            return False  # a command somebody runs, or the server starting
        context = _background
        now = time.monotonic()
        if now - context["since"] > BACKGROUND_SECONDS:
            context.update(since=now, cleaned=0)
    spent = context.get("cleaned", 0)
    if spent < MAX_REQUEST_TEXT:
        context["cleaned"] = spent + length
        return False
    path = getattr(context.get("request"), "path_info", "") or ""
    return not path.startswith(_JOB_PATHS)


class CleanFormatter(logging.Formatter):
    def _our_words(self, record: logging.LogRecord) -> str:
        """The line without its values. Costs the same whatever was sent."""
        line = copy.copy(record)
        # Without values to fill in, the text can hold somebody's own words.
        words = record.msg if record.args and isinstance(record.msg, str) else "a line"
        line.msg = f"{words[:300]} [values left out: too many lines at once]"
        line.args = line.exc_info = line.exc_text = line.stack_info = None
        return super().format(line)

    def format(self, record: logging.LogRecord) -> str:
        if _over_the_limit():
            return self._our_words(record)
        # Cut before anything searches it.
        text = shorter(super().format(record))
        try:
            _over_the_limit(len(text))
            if record.name.startswith("django."):
                text = _route_only(record, text)
            elif record.name in _LINK_PAGES:
                text = _ANY_CODE.sub(lambda m: f"link_ref={link_ref(m[1])}", text)
            return clean(text)
        except Exception:  # noqa: BLE001 - a line is better than none
            return text
