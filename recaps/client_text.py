"""What a brand may read of a stored client summary.

A weekly or monthly summary (``tenants.TenantWeeklySummary``) is one block of
text. A remark meant for Ignite staff ("Internal note: check the Omaha count
before sending.") sits in the same block as the text for the brand, so every
path that shows the summary to a brand reads it through
:func:`client_summary_text`. Nothing here changes a stored row.

A sentence is held back when it is a note to staff:

* it opens with a staff label ("Internal:", "Note to the team:", "TODO:").
  The rest of that paragraph belongs to the note and goes with it, and so
  does the next one when the label's own paragraph ends in a colon;
* or it both points at staff or at the draft itself ("Ignite staff",
  "account manager", "this summary", "to the client") and tells the reader to
  do something ("please verify", "do not send"). One of the two alone is not
  enough: shoppers say "please check the price" too, and that is a comment
  the brand must see;
* or it uses words only the people who prepare the text use ("internal
  only", "not in FACTS", "do not tell the brand", "[Kyle to confirm]", a
  recap "not approved yet").

A sentence that holds the full name of one of the brand's ambassadors, an
email address or a phone number is held back as well; an Ignite email address
stays. The limits: an ambassador's first name on its own is NOT recognised,
because "Austin" or "May" would take real sentences with it, and a new
paragraph after a note is read on its own. Staff see what is held back before
they send (``WeeklyClientSummary.heldBack``).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_OPEN = r"^[\s\-*•_(\[>#]*"
_STAFF = r"(?:ignite|staff|team|internal|ops|reviewers?|account|editors?|admins?)"

_READERS = (
    r"(?:the|all|every|brands?|clients?|retailers?|stores?|shoppers?|consumers?|"
    r"customers?|guests?|buyers?|distributors?|partners?|everyone|next|week|month)"
)
_VERB = (
    r"(?:verify|double[\s\-]?check|re[\s\-]?check|check|confirm|review|correct|fix|"
    r"update|remove|delete|edit|add|replace|rewrite|approve|hold|flag|reconcile|"
    r"validate|investigate|look\s+into|follow\s+up|make\s+sure|ensure)"
)

_LABEL_RE = re.compile(
    _OPEN + r"(?:"
    r"internal\s+(?:notes?|comments?|reminder)\b"
    r"|internal(?:ly)?[*_]*\s*(?:[:)\]]|[\-–—]\s)"
    r"|(?:ignite|staff|team|admin|ops|reviewer|editor)(?:'s|’s)?\s+"
    r"(?:notes?|comments?|reminder)[*_]*\s*(?:[:\-–—]|$)"
    r"|(?:for\s+)?ignite(?:\s+(?:staff|team))?\s*:"
    r"|(?:notes?|reminder|message|memo|fyi|heads[\s\-]up|question)\s+(?:to|for)\s+"
    r"(?:the\s+|our\s+)?" + _STAFF + r"\b[\w\s]{0,30}[:,\-–—]"
    r"|(?:notes?|reminder)\s+(?:to|for)\s+(?:self|myself|me|us)\b"
    # "Note to Kyle:" is for a colleague; "Note to retailers:" is not.
    r"|(?:notes?|reminder)\s+(?:to|for)\s+(?!" + _READERS + r"\b)"
    r"(?-i:[A-Z][a-z]+)(?:\s+(?-i:[A-Z][a-z]*)\.?)?\s*[:\-–—]"
    r"|fyi,?\s+(?:the\s+)?(?:ignite|staff|team)\b"
    r"|(?:todo|reviewers?)\s*:"
    # "To do: more sampling" is a plan, "Editor: ..." may be who said it.
    r"|(?:to[\s\-]do|editors?)\s*:\s*(?:please\s+)?(?:" + _VERB + r"|is|are|does|can)\b"
    r")",
    re.IGNORECASE,
)

# "Note:" on its own labels a sentence the brand should read ("Note: Conversion
# counts retail and on-premise events only."). The label goes, the sentence
# stays, unless what follows is an order to whoever holds the draft.
_BARE_NOTE_RE = re.compile(r"^(\s*(?:[\-*•]\s+)?)note\s*:\s*(\w?)", re.IGNORECASE)

_NOTE_ORDER_RE = re.compile(
    _OPEN + r"note\s*:[\s*_]*(?:please\s+)?" + _VERB + r"\b", re.IGNORECASE
)
_ORDER_RE = re.compile(
    r"(?:"
    # An order: the verb opens the sentence or follows a break in it.
    r"(?:^|[;:,–—]\s*)[\s\-*•_(\[]*(?:and\s+|then\s+|also\s+)?" + _VERB + r"\b"
    r"|\b(?:please|pls|kindly|must|should|needs?\s+to|have\s+to|has\s+to|"
    r"(?:may|will)\s+want\s+to|remember\s+to|be\s+sure\s+to)\s+"
    r"(?:be\s+|also\s+|first\s+)*" + _VERB + r"(?:e?d)?\b"
    r"|\b(?:do\s+not|don['’]t|never)\s+"
    r"(?:send|share|publish|forward|pass|mention|show|include)\b"
    r"|\b(?:needs?|requires?)\s+(?:a\s+|staff\s+|your\s+)*"
    r"(?:review|verification|verifying|checking|confirmation|confirming|second\s+look)\b"
    r"|\bworth\s+(?:a\s+)?(?:double[\s\-]?check|check|review|verify|confirm)\w*"
    r"|\bignite\s+to\s+" + _VERB + r"\b"
    r")",
    re.IGNORECASE,
)

_CUE_RE = re.compile(
    r"(?:"
    r"\bignite(?:'s|’s)?\s+(?:staff|team|ops|reviewers?|account|should|must|needs?|to)\b"
    r"|\binternal(?:ly)?\b"
    # Ignite's own, not "your account manager" or "the account team at Kroger".
    r"|(?<!\byour )\baccount\s+(?:managers?|team|leads?|reps?)\b(?!\s+(?:at|from|for)\b)"
    r"|\breviewers?\b"
    # The brand, spoken about as someone the text is passed on to.
    r"|\b(?:send|sending|share|sharing|pass|passing|forward|forwarding|show|showing|"
    r"publish|publishing|goes|going)\b[^.!?]{0,40}\b(?:to|with)\s+(?:the\s+)?"
    r"(?:client|brand)\b"
    r"|\b(?:to|with)\s+(?:the\s+)?client\b"
    r"|\b(?:provided|supplied)\s+(?:data|facts|information|numbers|figures)\b"
    r"|\b(?:data|information|numbers|figures)\s+(?:provided|supplied)\b"
    # Only whoever holds the draft can send or publish it.
    r"|\bbefore\s+(?:you\s+)?(?:send|sending|publish|publishing)\b"
    r"|\bbefore\s+(?:this|it)\s+(?:is\s+(?:sent|shared|published|passed\s+on|forwarded)"
    r"|goes\s+(?:live|out(?!\s+of)))\b"
    r")",
    re.IGNORECASE,
)

# The draft itself. "Please review this summary and let us know" is a line to
# the brand, so words that ask the brand for an answer keep the sentence.
_DRAFT_CUE_RE = re.compile(
    r"\b(?:this|the|these)\s+(?:weekly\s+|monthly\s+|client\s+)?"
    r"(?:summary|draft|recaps?|note|email|write[\s\-]?up|report|preview)\b",
    re.IGNORECASE,
)
_TO_BRAND_RE = re.compile(
    r"\b(?:let\s+(?:us|me)\s+know|reach\s+out|reply|questions|happy\s+to"
    r"|(?:our|your)\s+(?:next\s+)?(?:call|meeting)"
    r"|check\s+(?:out\s+)?(?:the|our|your)\s+(?:photos?|gallery|pictures?|dashboard|portal|link))\b",
    re.IGNORECASE,
)

# "The team" is also who ran the events, so on its own it needs a plain
# request ("please confirm with the team"), not "the team should check stock".
# "Please confirm the new price with the team" is for the brand.
_TEAM_REQUEST_RE = re.compile(
    r"\b(?:please|pls|kindly)\s+(?:also\s+|first\s+)?(?:"
    + _VERB
    + r"\s+(?:(?:this|that|it|again|back)\s+)?with\s+(?:the|our|your)\s+team\b"
    r"|(?:have|ask)\s+(?:the|our|your)\s+team\s+(?:to\s+)?" + _VERB + r"\b"
    r"|(?=[^.!?]*\b(?:counts?|numbers?|figures?|totals?|recaps?)\b)"
    + _VERB
    + r"\b[^.!?]*\bwith\s+(?:the|our|your)\s+team\b)",
    re.IGNORECASE,
)

_PREPARER_RE = re.compile(
    r"(?:\binternal\s+(?:(?:use\s+)?only|note)\b|\bfor\s+internal\s+use\b"
    r"|\bnote\s+(?:to|for)\s+(?:the\s+)?(?:ignite|reviewers?)\b"
    r"|\bnot\s+for\s+the\s+(?:client|brand)(?=\s*[.,;:)\]!]|\s+to\s+see\b|$)"
    r"|\bbefore\s+live\s+launch\b|\bthe\s+facts\s+(?:provided|given|supplied)\b"
    r"|\bdraft\b[^.!?]{0,20}\b(?:not|don['’]t)\s+(?:to\s+be\s+|for\s+|ready\s+to\s+)?"
    r"(?:sen[dt]|shared?|sending|sharing|final|publish(?:ed)?)\b"
    r"|(?:^|[;:,\-–—]\s*|\bplease\s+)(?:do\s+not|don['’]t|never)\s+(?:"
    r"(?:tell|let|show|remind|copy|cc)\s+(?:the\s+)?(?:brand|client)\b"
    r"|(?:mention|bring\s+up|raise)\b[^.!?]{0,60}\b(?:to|with)\s+(?:the\s+)?(?:brand|client)\b)"
    # "[Kyle to confirm Omaha numbers]"
    r"|\[\s*(?-i:[A-Z])[\w'’]*(?:\s+[\w'’]+)?\s+to\s+" + _VERB + r"\b"
    r"|\(\s*(?-i:[A-Z])[\w'’]*(?:\s+[\w'’]+)?\s+to\s+"
    r"(?:confirm|verify|(?:double[\s\-]?)?check)\s*"
    r"(?:\)|[^)]*\b(?:counts?|numbers?|figures?|totals?|recaps?)\b)"
    # What the brand has not been shown yet.
    r"|\brecaps?\b[^.!?;]{0,40}(?:\bnot|n['’]t)\s+(?:been\s+|yet\s+)*(?:approved|reviewed)\b"
    r"|\brecaps?\b[^.!?;]{0,30}\b(?:pending|awaiting|waiting\s+(?:for|on))\s+"
    r"(?:\w+\s+)?(?:approval|review)\b"
    r"|\b(?:unapproved|unreviewed)\s+(?:recaps?|counts?|numbers?|results?)\b"
    r"|(?-i:\bFACTS\b))",
    re.IGNORECASE,
)

# Words a shopper said, or a sentence that is itself a quote.
_SAID = (
    r"(?:said|says|asked|told|mentioned|wanted|wondered|suggested|noted|"
    r"commented|reported|requested|recommended)\b"
)
_REPORTED_RE = re.compile(
    r"^\s*[\"“‘']"
    r"|\b(?:shoppers?|consumers?|customers?|guests?|buyers?|people|visitors?)\b"
    r"[^.!?;]{0,40}\b"
    + _SAID
    + r"|\b(?:one|some|many|most|several|few|others?|someone)\s+"
    r"(?:also\s+|of\s+them\s+)?" + _SAID,
    re.IGNORECASE,
)

_ABBREVIATION_RE = re.compile(
    r"(?:\b(?:St|Mt|Ft|Dr|Mr|Mrs|Ms|No|vs|Inc|Co|Ave|Blvd|Rd|approx)|\b[A-Z])\.$"
)
_BREAK_RE = re.compile(
    r"(?<=[.!?])[\"”’')\]]*\s+"
    r"(?=[\"“‘'(\[]?(?:[A-Z0-9]|(?:please|pls|note|internal|staff\s+note|fyi|todo)\b))"
)


def sentences(line: str) -> list[str]:
    """``line`` in sentences, each keeping the space that follows it, so the
    pieces join back to exactly ``line``."""
    out: list[str] = []
    start = 0
    for gap in _BREAK_RE.finditer(line):
        if _ABBREVIATION_RE.search(line[start : gap.start()]):
            continue
        out.append(line[start : gap.end()])
        start = gap.end()
    out.append(line[start:])
    return [piece for piece in out if piece]


def _is_staff_note(sentence: str) -> bool:
    if _PREPARER_RE.search(sentence):
        return True
    if _REPORTED_RE.search(sentence):
        # What a shopper said is a comment. A second clause can still be a note.
        _said, *rest = re.split(r"[;–—]", sentence)
        return any(_is_staff_note(clause) for clause in rest)
    if _NOTE_ORDER_RE.match(sentence) or _TEAM_REQUEST_RE.search(sentence):
        return True
    if not _ORDER_RE.search(sentence):
        return False
    if _CUE_RE.search(sentence):
        return True
    return bool(_DRAFT_CUE_RE.search(sentence) and not _TO_BRAND_RE.search(sentence))


def _without_note_label(sentence: str) -> str:
    return _BARE_NOTE_RE.sub(lambda m: m.group(1) + m.group(2).upper(), sentence)


def _hold_back(
    text: str, also: Callable[[str], bool] | None = None
) -> tuple[str, list[str]]:
    """``(what the brand reads, what was held back)``. ``also`` marks more
    sentences to hold back. Paragraph and line breaks stay where they were."""
    held: list[str] = []
    blocks: list[str] = []
    heading_only = False
    for block in re.split(r"\n[ \t]*\n", (text or "").replace("\r\n", "\n").strip()):
        lines: list[str] = []
        # "Internal notes:" on a line of its own labels the paragraph below it.
        in_note = heading_only
        label = _LABEL_RE.match(block)
        for line in block.split("\n"):
            kept: list[str] = []
            for sentence in sentences(line):
                in_note = in_note or _LABEL_RE.match(sentence) is not None
                if in_note or _is_staff_note(sentence) or (also and also(sentence)):
                    held.append(sentence.strip())
                else:
                    kept.append(_without_note_label(sentence))
            shown = "".join(kept).rstrip()
            if shown or not line.strip():
                lines.append(shown)
        # So does "Internal note: check these stores:".
        heading_only = (label is not None or in_note) and (
            block.rstrip(" \t*_").endswith(":")
            or (label is not None and not re.search(r"\w", block[label.end() :]))
        )
        shown = "\n".join(lines).strip()
        if shown:
            blocks.append(shown)
    return "\n\n".join(blocks), [note for note in held if note]


def split_staff_notes(text: str) -> tuple[str, list[str]]:
    """``(text for the brand, notes to staff)``. See the module docstring for
    what counts as a note. Text with no note keeps its wording and breaks."""
    return _hold_back(text)


_IGNITE_EMAIL_RE = re.compile(r"@(?:[a-z0-9-]+\.)*igniteproductions\.co$", re.IGNORECASE)


def person_check(tenant_id: int) -> Callable[[str], bool]:
    """A test for text a brand may not be given: the full name of one of its
    ambassadors, an email address or a phone number. Build it once per read."""
    from spark_mcp.privacy import _EMAIL_RE, _name_pattern, ambassador_names, has_phone

    # One-word stand-in names ("Austin") also hit places and ordinary words.
    names = _name_pattern([n for n in ambassador_names(tenant_id) if " " in n])

    def check(text: str) -> bool:
        return bool(
            any(not _IGNITE_EMAIL_RE.search(m) for m in _EMAIL_RE.findall(text))
            or has_phone(text)
            or (names is not None and names.search(text))
        )

    return check


def _stored_text(row) -> str:
    """Staff's edited text wins over the generated one."""
    return (row.edited_body or "").strip() or row.body or ""


def usable_summaries(tenant_id: int, rows, limit: int) -> list[tuple[Any, str]]:
    """``(row, client text)`` for the first ``limit`` of one brand's stored
    summaries that have text left for the brand, so a week that was only a
    note gives way to the next one instead of showing a blank."""
    check = person_check(tenant_id)
    out: list[tuple[Any, str]] = []
    for row in rows:
        text, _held = split_summary(row, check)
        if text:
            out.append((row, text))
            if len(out) >= limit:
                break
    return out


def split_client_text(text: str, check: Callable[[str], bool]) -> tuple[str, list[str]]:
    """``(what the brand reads, the sentences held back)`` for any text a brand
    is given. ``check`` is the brand's :func:`person_check`."""
    return _hold_back(text or "", check)


def split_summary(row, check: Callable[[str], bool] | None = None) -> tuple[str, list[str]]:
    """The same for one stored weekly or monthly summary."""
    return split_client_text(_stored_text(row), check or person_check(row.tenant_id))


def client_summary_text(row) -> str:
    """The text of one stored summary as its brand may read it, or "" when
    nothing is left."""
    return split_summary(row)[0]
