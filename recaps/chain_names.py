"""Which chain a written store name belongs to.

One rule with two readers: reports that add a chain up
(``recaps.consumer_breakdown`` ``by_retailer``, the chain mode of
``recaps.catalog_hygiene.clean_store_display_name``) and the chain filter
(``utils.graphql.territory``). Both use the same patterns, so choosing a chain
returns the stores its row counted.

* The known chains and their spellings are ``recaps.recap_location.CHAINS``.
* A name joins a chain only when what is left without its store number and its
  location is one of that chain's spellings. "H-E-B #614", "Heb 725", "Total
  Wine & More (Sarasota)" and "Walmart - Austin" join; "Target Liquor",
  "Total Wine Bar" and "Kroger Field" do not.
* Words typed after the name with nothing between ("Whole Foods Lamar",
  "Target Express", "Target T-1045", "ShopRite Supermarket") are a place, a
  format or a store code, unless they name another business ("Bar", "Liquor").
* The names in ``_COMMON_NAMES`` start other shops' names too ("Giant"), so
  after those only the store's own town counts: "Giant York" in York.
* A name that is not a known chain is its own row, without its store number
  and bracketed location.
* A store a brand writes two ways is in one chain: with "LOL Liquors (Foster)"
  on record, "LOL Liquors - Foster" is that store.

The patterns run in Python (``re``) and in Postgres (``~*``), so they only use
what both read the same way: no ``\\b``, no named groups.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    ExpressionWrapper,
    F,
    Func,
    OuterRef,
    Q,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Lower
from django.db.models.lookups import In

from events.retailer_aliases import (
    _GENERIC_WORDS,
    _MAX_NAME,
    _NON_ANSWERS,
    _words,
    StoreNames,
    alias_key,
    chain_key,
    is_junk_name,
    resolve_store_name,
    split_store_number,
)
from events.us_states import US_STATE_CODES, US_STATE_NAME_TO_CODE
from recaps.recap_location import CHAINS

TOTAL_WINE = "Total Wine & More"

# ─── Patterns ───────────────────────────────────────────────────────

_SEP = "[^a-z0-9]*"
# Inside a word only these are ignored: "Joe's" = "Joes", "St." = "St".
_IN_WORD = "['’`.]*"
_MARK = "(?:store|str|unit|number|num|no)"

# Words that make text after a name another business, not a place: "Target
# (Liquor)", "Total Wine - Bar".
_TRADE_WORDS = _GENERIC_WORDS | {
    "bar",
    "bars",
    "bistro",
    "cafe",
    "deli",
    "field",
    "fuel",
    "gas",
    "grill",
    "kitchen",
    "lounge",
    "pub",
    "restaurant",
    "stadium",
    "tavern",
    "arena",
}
_TRADE = "(?:" + "|".join(sorted(_TRADE_WORDS, key=lambda w: (-len(w), w))) + ")"

_PAREN = rf"\s*\((?!{_SEP}(?:{_TRADE}[^a-z0-9)]*)+\))[^()]+\)"
_REST = rf"(?!{_SEP}(?:{_TRADE}[^a-z0-9]*)+$)[^()]*[a-z0-9][^()]*"
_DASH = rf"(?:\s+[-–—]\s*|\s*[-–—]\s+|\s*[,|/·•@]\s*){_REST}"
# Not the end of a word: "Plano #12" is not "Pla" and "No #12".
_MARKED = rf"{_SEP}(?:#|(?<![a-z0-9]){_MARK}{_SEP})\s*\d{{1,6}}(?!\d)"
_NUMBER = rf"{_SEP}(?:{_MARK}{_SEP})?\d{{1,6}}(?!\d)"
# "#903 Palm Beach Gardens": after a marked store number the rest is a place.
_MARKED_PLACE = rf"{_MARKED}[^a-z0-9()]+(?=[a-z]){_REST}"

_KNOWN_TAIL = (
    rf"[!.]?(?:(?:{_PAREN})?(?:{_NUMBER})?(?:{_PAREN}|{_DASH}(?:{_PAREN})?)?"
    rf"|{_MARKED_PLACE}(?:{_PAREN})?)"
)
# How most names are written: nothing after the chain, or its store number. Both
# full tails below allow it too, and asking for it first is about 5x faster.
_KNOWN_SHORT = rf"[!.]?(?:{_NUMBER})?"
# Chains whose name is a word other shops start with too.
_COMMON_NAMES = {
    "BJ's Wholesale Club",
    "Cardenas Markets",
    "Central Market",
    "Giant",
    "Ingles",
    "Jewel-Osco",
    "Northgate Market",
    "Pavilions",
    "Ralphs",
    "The Fresh Market",
}
# One of these among the words after a chain's name makes it another business.
_BUSINESS = (
    "(?:amp|amphitheat(?:er|re)|arena|bars?|beers?|beverages?|bistro|brewery|"
    "brewing|cafe|deli|field|fuel|gas|grill|jewelers|kitchen|liquors?|lounge|"
    "optical|package|pharmacy|pub|restaurant|smoke|spirits|stadium|tavern|"
    "tobacco|vapes?|wines?)"
)
# What may follow the name of any other known chain: "Lamar", "/ Park Lane",
# "T-1045", "Express", "Supermarket". "Target Center" is an arena.
_PLACE = (
    rf"[!.]?(?:{_NUMBER})?[^a-z0-9'’`]+"
    rf"(?!{_SEP}cent(?:er|re){_SEP}$)"
    rf"(?!(?:.*[^a-z0-9])?{_BUSINESS}(?![a-z0-9])).*"
)
# A name that is no known chain: "Bar - Grill" is one name, and "Studio 54"
# keeps its number. The number of "T-1045" does not come off without its "T".
_CODE = r"[^a-z0-9][a-z]-\d{3,6}$"
_BARE_NUMBER = r"(?:[\s,][\s,-]*|(?<![^a-z0-9][a-z])-[\s,-]*)\d{3,6}"
_OTHER_TAIL = (
    rf"(?:(?:{_PAREN})?(?:{_MARKED}|{_BARE_NUMBER})?(?:{_PAREN})?"
    rf"|{_MARKED_PLACE}(?:{_PAREN})?)"
)
_OTHER_SHORT = rf"(?:{_MARKED}|{_BARE_NUMBER})?"
_SHORT = {_KNOWN_TAIL: _KNOWN_SHORT, _OTHER_TAIL: _OTHER_SHORT}

_STATES = "|".join(
    sorted((*US_STATE_CODES, *US_STATE_NAME_TO_CODE), key=lambda s: (-len(s), s))
).lower()
_TOWN = r"^[a-z][a-z .'’-]*$"
_AFTER_TOWN = rf"[\s,.]+(?:{_STATES})(?![a-z])"

# Names :func:`events.retailer_aliases.is_junk_name` refuses, for SQL, but for
# the ones over _MAX_NAME characters: counting to 81 in the pattern makes it 5x slower.
_JUNK = (
    r"^(?:.?|[^a-z]*|"
    + _SEP
    + "(?:"
    + "|".join(
        "[^a-z0-9]+".join(_IN_WORD.join(w) for w in n.split())
        for n in sorted(_NON_ANSWERS)
    )
    + ")"
    + _SEP
    + rf"|{_SEP}(?:(?:&|{_IN_WORD.join('and')}|"
    + "|".join(
        _IN_WORD.join(w) for w in sorted(_GENERIC_WORDS, key=lambda w: (-len(w), w))
    )
    + rf")(?:[^a-z0-9]+|$))+(?:{_SEP}(?:#|{_MARK}{_SEP})\s*\d{{1,6}})?)$"
)


def _key_pattern(key: str) -> str:
    """A ``chain_key`` with anything but letters and digits allowed between
    its characters, and "&" for "and"."""
    parts = [
        "(?:and|&)" if part == "and" else _SEP.join(part)
        for part in re.split("(and)", key)
        if part
    ]
    return _SEP.join(parts)


def _spellings(chain: str) -> list[str]:
    keys = {chain_key(chain), *CHAINS[chain]}
    return sorted(keys, key=lambda k: (-len(k), k))


def _known_head(chain: str) -> str:
    keys = _spellings(chain)
    # "Giant - Eagle" is Giant Eagle, never a Giant in a town called Eagle.
    longer = [
        other
        for name in CHAINS
        if name != chain
        for other in _spellings(name)
        if other.startswith(tuple(keys))
    ]
    guard = (
        f"(?!(?:{'|'.join(_key_pattern(k) for k in longer)})(?![a-z0-9]))"
        if longer
        else ""
    )
    return f"{guard}(?:{'|'.join(_key_pattern(k) for k in keys)})"


def _other_head(name: str) -> str:
    gap = "[^a-z0-9]+"
    words = ["(?:and|&)" if w == "and" else _IN_WORD.join(w) for w in _words(name).split()]
    # "Café (Tampa)": the last letter of "Café" is not one of a-z.
    end = "[^ -~]*" if words and not name[-1:].isascii() else ""
    # "J&H" needs no spaces around the sign, "J and H" does around the word.
    return (gap.join(words) + end).replace(
        f"{gap}(?:and|&){gap}", f"(?:{gap}and{gap}|{_SEP}&{_SEP})"
    )


def _whole(heads: list[str], tail: str, placed: Iterable[str] = ()) -> str:
    """A name that is one of ``heads`` and ``tail``. After those in ``placed``
    any place may follow."""
    names = f"(?:{'|'.join(heads)}){tail}"
    if placed:
        names = f"(?:{names}|(?:{'|'.join(placed)}){_PLACE})"
    return rf"^{_SEP}{names}{_SEP}$"


def _placed_heads(chains: Iterable[str]) -> list[str]:
    return [_known_head(chain) for chain in chains if chain not in _COMMON_NAMES]


@lru_cache(maxsize=1)
def _any_known_chain() -> str:
    return _whole(
        [_known_head(chain) for chain in CHAINS], _KNOWN_TAIL, _placed_heads(CHAINS)
    )


def _before_town(heads: list[str]) -> str:
    return rf"^{_SEP}(?:{'|'.join(heads)})(?:{_NUMBER})?[^a-z0-9()]+"


# ─── In Python ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ChainMatch:
    """A known chain, the spelling a name used for it, and what the name
    carried after that ("#903", "(Sarasota)", "")."""

    chain: str
    spelling: str
    tail: str


@lru_cache(maxsize=1)
def _compiled() -> list[tuple[str, re.Pattern, re.Pattern, re.Pattern]]:
    out = []
    for chain in CHAINS:
        head = _known_head(chain)
        out.append(
            (
                chain,
                re.compile(_whole([head], _KNOWN_TAIL, _placed_heads([chain])), re.I),
                re.compile(_before_town([head]), re.I),
                re.compile(rf"^{_SEP}{head}(?![a-z0-9]*[a-z])", re.I),
            )
        )
    return out


def prepare() -> None:
    """Build the patterns of the known chains, about half a second of work. A
    new copy of the server does it before its first visitor."""
    _compiled()
    _any_known_chain()


def _is_own_town(tail: str, address: str | None) -> bool:
    """Is ``tail`` the town in ``address``, i.e. the words before its state?"""
    town = re.sub(r"[^a-z0-9]+$", "", tail, flags=re.I)
    if not address or not re.match(_TOWN, town, re.I):
        return False
    return bool(re.search(rf"(?:^|[^a-z0-9]){town}{_AFTER_TOWN}", address, re.I))


@lru_cache(maxsize=16384)
def _named_chain(name: str) -> ChainMatch | None:
    for chain, whole, _town, head in _compiled():
        if whole.match(name):
            start = head.match(name)
            end = start.end() if start else len(name)
            return ChainMatch(chain, name[:end], name[end:].lstrip("!.").strip())
    return None


def known_chain(name: str | None, address: str | None = "") -> ChainMatch | None:
    """The known chain a written store name belongs to, else None."""
    cleaned = " ".join((name or "").split())
    if not cleaned:
        return None
    hit = _named_chain(cleaned)
    if hit or not address:
        return hit
    for chain, _whole_re, town, _head in _compiled():
        m = town.match(cleaned)
        if m and _is_own_town(cleaned[m.end() :], address):
            head = _head.match(cleaned)
            end = head.end() if head else m.end()
            return ChainMatch(chain, cleaned[:end], cleaned[end:].strip())
    return None


def _unnumbered(name: str) -> str:
    """A name without the store number at its end."""
    head, number, marked = split_store_number(name)
    if number and (marked or (len(number) >= 3 and not re.search(_CODE, name, re.I))):
        return head
    return name


def _chain_base(name: str, names: StoreNames | None, address: str | None) -> str:
    """A name that is no known chain, without its store number and bracketed
    location. Its own town comes off only when the brand also uses the name
    without it: "Hotel Austin" alone is a name, not a hotel chain."""

    def trim(text: str) -> str:
        return re.sub(rf"{_PAREN}\s*$", "", text, flags=re.I).strip()

    base = trim(name)
    m = re.match(rf"^(.*?[a-z].*?)(?<![a-z0-9]){_MARKED_PLACE}$", base, re.I)
    if m:
        base = m.group(1).strip(" ,-#")
    base = trim(_unnumbered(base))
    if is_junk_name(base):
        return name
    if names is not None and address:
        words = base.split(" ")
        for i in range(1, len(words)):
            plain = " ".join(words[:i]).strip(" ,-–—|")
            if names.uses(plain) and _is_own_town(" ".join(words[i:]), address):
                return plain
    return base


def place_key(name: str) -> str:
    """The key of every way to write one store: its words, without a store
    number. "LOL Liquors - Foster" = "LOL Liquors (Foster) #12"."""
    return _words(_unnumbered(" ".join(name.split())))


def placed_spellings(names: Iterable[str]) -> dict[str, str]:
    """``{place key: the spelling that shows which part is the chain}`` for the
    stores among ``names`` that are written both ways: "LOL Liquors (Foster)"
    and "LOL Liquors - Foster", "Giant - York" and "Giant York"."""
    written: dict[str, set[str]] = {}
    for name in names:
        written.setdefault(place_key(name), set()).add(_unnumbered(name))
    out: dict[str, str] = {}
    for key, spellings in written.items():
        found: list[tuple[bool, int, str]] = []
        for name in spellings if len(spellings) > 1 else ():
            known = known_chain(name) is not None
            base = name if known else _chain_base(name, None, "")
            if known or base != name:
                found.append((not known, len(base), name))
        if found:
            out[key] = min(found)[2]
    return out


def staff_chain_name(chain: str, aliases: dict[str, str] | None) -> str:
    """What to call a known chain: the name staff accepted for it, else the
    list's. An accepted name for one format of a chain ("Walmart Supercenter")
    is not a name for the whole chain."""
    if isinstance(aliases, StoreNames):
        memo, accepted = aliases.chain_names, aliases.accepted
        if chain in memo:
            return memo[chain]
    else:
        memo, accepted = {}, aliases or {}
    plain = {chain_key(chain), CHAINS[chain][0]}
    if chain == TOTAL_WINE:
        plain = set(_spellings(chain))
    votes: Counter = Counter()
    for written, canonical in accepted.items():
        kept = known_chain(canonical)
        if kept is None:
            # Any name staff choose labels Total Wine (the owner's rule). For
            # another chain it takes that one spelling out of the chain.
            source = known_chain(written)
            if (
                chain != TOTAL_WINE
                or not source
                or source.chain != chain
                or source.tail
            ):
                continue
        elif kept.chain != chain or kept.tail:
            continue
        if chain_key(written) in plain or chain_key(canonical) in plain:
            votes[" ".join(canonical.split())] += 1
    memo[chain] = min(votes, key=lambda n: (-votes[n], n)) if votes else chain
    return memo[chain]


def total_wine_name(name: str | None, aliases: dict[str, str] | None = None) -> str:
    """The Total Wine rule, the one chain whose spellings merge at store level
    without a person ("" for every other name).

    "Total Wine", "Total Wines & More", "TotalWine" and "Total O'Fallon" are
    one name: "Total Wine & More", or the name staff accepted for any of them.
    A store number or location stays on: "Total Wine #903" is "Total Wine &
    More #903", its own store. The owner's decision, so it holds where staff
    once dismissed the pair as a suggestion.
    """
    hit = known_chain(name)
    if hit is None or hit.chain != TOTAL_WINE:
        return ""
    label = staff_chain_name(TOTAL_WINE, aliases)
    if not hit.tail:
        return label
    number = re.fullmatch(rf"{_NUMBER}", hit.tail, re.I)
    if number:
        return f"{label} #{int(re.sub('[^0-9]', '', hit.tail))}"
    return f"{label}{'' if hit.tail.startswith(',') else ' '}{hit.tail}"


def chain_label(
    name: str | None, aliases: dict[str, str] | None = None, address: str | None = ""
) -> str:
    """The chain row a store name is counted in. ``name`` is a store label as
    ``clean_store_display_name`` gives it; ``aliases`` is the tenant's map."""
    cleaned = " ".join((name or "").split())
    if not cleaned:
        return ""
    names = aliases if isinstance(aliases, StoreNames) else None
    for _ in range(2):
        if names is not None:
            cleaned = names.placed(cleaned)
        hit = known_chain(cleaned, address)
        if hit:
            return staff_chain_name(hit.chain, aliases)
        base = _chain_base(cleaned, names, address)
        shown = resolve_store_name(base, aliases).strip() or base
        if shown == cleaned:
            break
        cleaned = shown
    return cleaned


def in_chains(
    name: str | None,
    chains: list[str] | None,
    aliases: dict[str, str] | None = None,
    address: str | None = "",
) -> bool:
    """Is a store in one of the chosen chains? For lists filtered in Python;
    the same answer as :func:`chains_q`."""
    if not chains:
        return True
    row = chain_key(chain_label(resolve_store_name(name, aliases), aliases, address))
    return bool(row) and any(chain_key(chain_label(c, aliases)) == row for c in chains)


# ─── In SQL ─────────────────────────────────────────────────────────

_TEXT = CharField()
_WALKIN = r"^\d{1,2}/\d{1,2}/\d{4}\s*-\s*"


class _Sql(Func):
    """SQL over a few columns: ``{0}`` is the first of ``parts`` and ``{name}``
    one of ``values``.

    A store's name is read in dozens of places of one filter. Built from
    Django's own functions that is thousands of objects to copy per query.
    """

    def __init__(self, sql: str, *parts, output_field=_TEXT, **values):
        super().__init__(*parts, output_field=output_field)
        self.sql = sql
        self.values = values

    def as_sql(
        self,
        compiler,
        connection,
        function=None,
        template=None,
        arg_joiner=None,
        **extra_context,
    ):
        parts = [compiler.compile(part) for part in self.source_expressions]
        out: list[str] = []
        params: list = []
        for i, piece in enumerate(re.split(r"\{(\w+)\}", self.sql)):
            if i % 2 == 0:
                out.append(piece)
            elif piece.isdigit():
                text, own = parts[int(piece)]
                out.append(text)
                params.extend(own)
            else:
                out.append("%s")
                params.append(self.values[piece])
        return "".join(out), params


def _condition(sql: str, *parts, **values) -> Q:
    return Q(_Sql(sql, *parts, output_field=BooleanField(), **values))


def _sub(text: str, pattern: str, new: str = "''") -> str:
    return f"REGEXP_REPLACE({text}, {pattern}, {new}, 'gi')"


def _replace(expr, pattern: str, new: str = "") -> _Sql:
    return _Sql(_sub("{0}", "{pattern}", "{new}"), expr, pattern=pattern, new=new)


def _store_name(names: list[str], title: str, uncounted: str, typed: str) -> _Sql:
    """The first of these that holds a real name: what a report calls the store."""

    def real(i: int) -> str:
        # NULL when it is blank or no store name.
        return (
            f"CASE WHEN LENGTH({{{i}}}) > {_MAX_NAME} OR {{{i}}} ~* {{junk}}"
            f" THEN NULL ELSE TRIM({{{i}}}) END"
        )

    parts, found = list(names), [real(i) for i in range(len(names))]
    if title:
        # The place a walk-in event's title names, as
        # ``consumer_breakdown.place_from_walkin_title`` reads it.
        text = f"{{{len(parts)}}}"
        place = _sub(text, "{walkin}")
        place = _sub(place, r"'\s+·\s[^()]*$'")
        place = _sub(place, r"'^[^()]*\((.*)\)$'", r"'\1'")
        place = _sub(place, r"'\s+·\s.*$'")
        found.append(f"CASE WHEN {text} ~* {{walkin}} THEN TRIM({place}) END")
        parts.append(title)
    if typed:
        i = len(parts)
        found.append(f"CASE WHEN {{{i}}} THEN {real(i + 1)} END")
        parts += [uncounted, typed]
    return _Sql(f"COALESCE({', '.join(found)})", *parts, junk=_JUNK, walkin=_WALKIN)


def _spelled(expr) -> _Sql:
    """A name with only its words left, so an alias staff accepted for one
    spelling is found for the others ("Joe's" / "JOES")."""
    words = _sub(_sub("{0}", "{marks}"), "'&'", "' and '")
    words = _sub(words, "'[^a-z0-9]+'", "' '")
    return _Sql(f"LOWER(TRIM({words}))", expr, marks="['’`.]")


def _without_number(expr) -> _Sql:
    """A name without its store number and location."""
    # The full tail needs a bracket, or a letter after a digit, to be more than
    # the short one, and most names have neither.
    return _Sql(
        f"CASE WHEN {{0}} ~* {{more}} THEN {_sub('{0}', '{full}')}"
        f" ELSE {_sub('{0}', '{short}')} END",
        expr,
        more=r"\(|\d.*[a-z]",
        full=rf"{_OTHER_TAIL}{_SEP}$",
        short=rf"{_OTHER_SHORT}{_SEP}$",
    )


def _letters_like(words: list[str]) -> list[str]:
    """LIKE patterns for the letters of ``words``, in order. A word that holds
    another's letters needs none of its own."""
    kept: list[str] = []
    for word in sorted({w.upper() for w in words}, key=lambda w: (len(w), w)):
        if not any(re.search(".*".join(k), word) for k in kept):
            kept.append(word)
    return [f"%{'%'.join(w)}%" for w in kept]


def _has_letters(paths: list[str], words: list[str], aliases=None) -> Q:
    """Does the text at one of ``paths`` hold the letters of one of ``words``,
    or the first ten of a name in ``aliases``, in order? Never false for a name
    a pattern built from ``words`` matches or for one written like an alias,
    and far cheaper to ask, so the patterns run on few rows."""
    parts: list = list(paths)
    likes = "{likes}::text[]"
    if aliases is not None:
        letters = "UPPER(LEFT(REPLACE({0}, ' ', ''), 10))"
        like = _Sql(
            f"'%%' || REGEXP_REPLACE({letters}, '(.)', '\\1%%', 'g')",
            _spelled(F("alias_key")),
            output_field=TextField(),
        )
        likes += f" || {{{len(parts)}}}"
        parts.append(
            ArraySubquery(aliases.annotate(_like=like).values("_like").distinct())
        )
    asked = [
        f"REPLACE(UPPER(COALESCE({{{i}}}, '')), '&', 'AND') LIKE ANY({likes})"
        for i in range(len(paths))
    ]
    return _condition(f"({' OR '.join(asked)})", *parts, likes=_letters_like(words))


def _named(
    expr,
    place,
    heads: list[str],
    tail: str,
    placed: Iterable[str] = (),
    alone: Q = Q(),
) -> Q:
    """``expr`` is one of these names, with or without a number and a location;
    ``place`` is the store's address. ``alone`` must hold too for a name that
    is one of them and the store's own town."""
    written = _condition(
        "({0} ~* {short} OR {0} ~* {whole})",
        expr,
        short=_whole(heads, _SHORT[tail]),
        whole=_whole(heads, tail, placed),
    )
    town = _sub(_sub("{1}", "{before_town}"), "'[^a-z0-9]+$'")
    # Only a name that has a town after it is asked for the rest.
    in_town = _condition(
        "({0} ~* {before_town} AND {1} ~* {before_town}"
        f" AND {town} ~* {{town}}"
        f" AND {{2}} ~* ('(?:^|[^a-z0-9])' || {town} || {{after_town}}))",
        expr,
        _without_number(expr),
        place,
        before_town=_before_town(heads),
        town=_TOWN,
        after_town=_AFTER_TOWN,
    )
    return written | (in_town & alone)


def _is(condition: Q) -> ExpressionWrapper:
    return ExpressionWrapper(condition, output_field=BooleanField())


def _both(cheap: Q, costly: Q) -> Q:
    """Both, with the cheap one asked first. The database puts a plain AND in
    its own order, and it takes every pattern to cost the same."""
    return Q(
        Case(
            When(cheap, then=_is(costly)),
            default=Value(False),
            output_field=BooleanField(),
        )
    )


def _of_tenant(tenant, name) -> _Sql:
    """A tenant and a name as one value, so names are looked up in a list read
    once per query instead of once per row."""
    return _Sql("({0}::varchar || ' ' || {1})", tenant, name)


def _used_names(words: list[str], pattern: str):
    """``(tenant_id, _name)`` of the names brands' records carry that
    ``pattern`` matches: the names :func:`events.retailer_aliases._load_spellings`
    reads. ``words`` is what the pattern is built from."""
    from events.models import Event, Request, Retailer

    def matching(rows, path: str, name):
        rule = Q(_name__iregex=pattern)
        return (
            rows.annotate(_name=name)
            .filter(_both(_has_letters([path], words), rule))
            .values("tenant_id", "_name")
        )

    no_row = {"retailer__isnull": True}
    return [
        matching(Retailer.objects.all(), "name", F("name")),
        matching(
            Request.objects.filter(deleted_at__isnull=True, **no_row),
            "retailer_name",
            F("retailer_name"),
        ),
        matching(
            Event.objects.filter(request__isnull=True, **no_row),
            "name",
            _store_name([], "name", "", ""),
        ),
    ]


def chains_q(
    chains: list[str],
    *,
    names: list[str],
    address: str,
    tenant: str,
    title: str = "",
    uncounted: str = "",
    typed: str = "",
) -> Q:
    """Rows whose store is counted in one of ``chains``.

    ``names`` are the paths a report reads a store name from, in its order:
    the first one that holds a real name decides. ``title`` is
    the event's, for a walk-in that has no retailer. ``typed`` is the store
    another agency's recap names; reports leave those recaps out of every
    total (``uncounted``), but lists still show them. Runs no query of its
    own, so it is safe in async code.
    """
    from events.models import RetailerAlias

    store = _store_name(names, title, uncounted, typed)
    # The store's name is one of these.
    texts = [path for path in (*names, title, typed) if path]
    accepted = (
        RetailerAlias.objects.filter(status=RetailerAlias.STATUS_ACCEPTED)
        .exclude(canonical_name="")
        .annotate(_key=_of_tenant(F("tenant_id"), _spelled(F("alias_key"))))
    )

    # Spellings staff said are two stores.
    kept_apart = (
        RetailerAlias.objects.filter(status=RetailerAlias.STATUS_DISMISSED)
        .annotate(_key=_of_tenant(F("tenant_id"), F("alias_key")))
        .filter(In(_spelled(F("alias_key")), [_spelled(F("canonical_name"))]))
        .values("_key")
    )

    def is_apart(tenant, name) -> Q:
        single = Lower(_replace(name, r"\s+", " "))
        return Q(In(_of_tenant(tenant, single), kept_apart))

    def written_as(whole: str, words: list[str]) -> Q:
        """Stores the brand also writes as a name ``whole`` matches: with "LOL
        Liquors (Foster)" on record, "LOL Liquors - Foster" is that store.
        Not for two spellings staff said are two stores."""
        number = rf"{_OTHER_SHORT}{_SEP}$"

        def place(tenant, name):
            return _of_tenant(tenant, _spelled(_replace(name, number)))

        out = Q()
        for used in _used_names(words, whole):
            kept = used.exclude(is_apart(F("tenant_id"), F("_name")))
            placed = kept.values(_key=place(F("tenant_id"), F("_name")))
            out |= Q(In(place(F(tenant), store), placed))
        return out & ~is_apart(F(tenant), store)

    def in_group(
        heads: list[str],
        tail: str,
        words: list[str],
        known: bool,
        same: Q = Q(),
        kept: Q = Q(),
        placed: Iterable[str] = (),
        shared: list[str] | None = None,
    ) -> Q:
        """Rows named like the group or renamed into it. ``same`` rows are in
        it anyway; only ``kept`` rows are in it for their name. ``shared`` are
        the heads whose stores may be written another way too."""
        # What staff call a name decides, before how it is written.
        key = _of_tenant(F(tenant), _spelled(store))
        without_number = _of_tenant(F(tenant), _spelled(_without_number(store)))
        is_whole = Q(canonical_name__iregex=_whole(heads, tail, placed))
        # "Giant York" is in the group only for a store in York.
        is_before_town = Q(canonical_name__iregex=_before_town(heads))
        # "Hotel Austin" is a name, unless the brand uses "Hotel" alone too.
        alone = Q()
        if not known:
            plain = rf"^{_SEP}(?:{'|'.join(heads)}){_SEP}$"
            alone = Q(
                In(
                    F(tenant),
                    accepted.filter(alias_key__iregex=plain).values("tenant_id"),
                )
            )
            for used in _used_names(words, plain):
                alone |= Q(In(F(tenant), used.values("tenant_id")))
        # "HEB #12" is H-E-B whatever staff call plain "HEB"; another name takes
        # its numbered stores along.
        unlisted = ~Q(alias_key__iregex=_any_known_chain())

        def given(rule: Q):
            """Accepted names whose new name has the group's letters and passes ``rule``."""
            return accepted.filter(_both(_has_letters(["canonical_name"], words), rule))

        def renamed_in(written, rule: Q) -> Q:
            # The list by town is read again for each store, so only stores on
            # it ask.
            by_town = given(is_before_town & ~is_whole & rule)
            in_town = by_town.filter(
                _named(F("canonical_name"), OuterRef(address), heads, tail, placed)
            )
            return Q(In(written, given(is_whole & rule).values("_key"))) | (
                Q(In(written, by_town.values("_key")))
                & Q(In(written, in_town.values("_key")))
                & alone
            )

        maybe = is_whole | is_before_town
        # A store with a name of its own follows that one, not its chain's; a
        # spelling kept apart does not follow the name it is spelled like.
        own = Q(In(key, accepted.values("_key"))) & ~is_apart(F(tenant), store)
        plain_ok = ~is_apart(F(tenant), _without_number(store))
        by_key = own & renamed_in(key, Q())
        by_number = (
            Q(In(F(tenant), given(maybe).values("tenant_id")))
            & ~own
            & plain_ok
            & renamed_in(without_number, unlisted)
        )
        renamed = own
        if not known:
            renamed |= Q(In(without_number, accepted.values("_key"))) & plain_ok
        letters = _has_letters(texts, words)
        by_name = _named(store, F(address), heads, tail, placed, alone)
        if shared:
            by_name |= written_as(_whole(shared, tail), words)
        by_name = letters & by_name
        in_it = Case(
            When(
                Q(In(F(tenant), accepted.values("tenant_id"))) & renamed,
                then=_is(by_key | by_number),
            ),
            default=_is(by_name | by_number if known else by_name),
            output_field=BooleanField(),
        )
        # Few brands gave the group a name that is written nothing like it.
        unlike = given(maybe & ~_has_letters(["alias_key"], words))
        return _both(_has_letters(texts, words, unlike), same | (Q(in_it) & kept))

    known: list[str] = []
    out = Q()
    for chosen in chains:
        hit = known_chain(chosen)
        if hit:
            if hit.chain not in known:
                known.append(hit.chain)
            continue
        base = _chain_base(" ".join(chosen.split()), None, "")
        head = _other_head(base)
        if not head:
            # Nothing but symbols or another script: only the very same name.
            out |= Q(In(Lower(store), [alias_key(chosen)]))
            continue
        words = [chain_key(base)]
        # A spelling staff said is a different store keeps its own row.
        whole = _whole([head], _OTHER_TAIL)
        apart = (
            RetailerAlias.objects.filter(
                status=RetailerAlias.STATUS_DISMISSED,
                canonical_name__iregex=whole,
                alias_key__iregex=whole,
            )
            .annotate(_key=_of_tenant(F("tenant_id"), F("alias_key")))
            .values("_key")
        )
        exact = Lower(_replace(store, r"\s+", " "))
        mine = Value(alias_key(chosen), output_field=_TEXT)
        # "Giant York" is this name, but in York it is Giant's own store.
        in_own_town = Q()
        for chain, _, before_town, _ in _compiled():
            if before_town.match(base):
                own = _named(store, F(address), [_known_head(chain)], _KNOWN_TAIL)
                in_own_town |= own
        named = in_group(
            [head],
            _OTHER_TAIL,
            words,
            known=False,
            same=Q(In(exact, [alias_key(chosen)])),
            kept=~Q(In(_of_tenant(F(tenant), exact), apart))
            & ~Q(In(_of_tenant(F(tenant), mine), apart)),
            shared=[head],
        )
        out |= _both(named, ~in_own_town) if in_own_town else named
        # The name staff chose for Total Wine stands for every spelling of it,
        # but not for one store of it, nor for a store staff named themselves.
        head_of_it = [_known_head(TOTAL_WINE)]
        total_wine = _whole(head_of_it, _KNOWN_TAIL, _placed_heads([TOTAL_WINE]))
        named_else = accepted.exclude(canonical_name__iregex=total_wine)
        out |= (
            Q(
                In(
                    F(tenant),
                    accepted.filter(
                        canonical_name__iregex=whole, alias_key__iregex=_whole(head_of_it, "")
                    ).values("tenant_id"),
                )
            )
            & _condition("{0} ~* {pattern}", store, pattern=total_wine)
            & ~Q(In(_of_tenant(F(tenant), _spelled(store)), named_else.values("_key")))
        )
    if known:
        out |= in_group(
            [_known_head(c) for c in known],
            _KNOWN_TAIL,
            [spelling for c in known for spelling in _spellings(c)],
            known=True,
            placed=_placed_heads(known),
            # After any other chain a place joins however it is written.
            shared=[_known_head(c) for c in known if c in _COMMON_NAMES],
        )
    return out
