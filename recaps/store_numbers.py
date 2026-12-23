"""A recap's store number: what may say it, who wins, and what is written.

``CustomRecap.store_number`` is what makes "Walmart" read "Walmart #1234" on
the reports a client opens, so a wrong number is worse than a blank one.

What may say it, in order:

1. a person: the BA on the recap form, or Ignite staff on the recap page.
   Never overwritten by anything below;
2. the request's own store number (import placeholders dropped);
3. a number written next to the chain's name in the store name, the title or
   the address ("H-E-B #614");
4. a receipt on the recap from the same chain, unless what it prints about
   the place says it is another store;
5. the brand's other recaps and requests of the same chain at the same street
   address in the same town;
6. the chain's own website (``recaps.store_number_lookup``), only from the
   normalize-recap-locations endpoint.

Sources 2 to 5 must all agree. When two of them differ the number stays blank
and the difference is reported. Nothing is ever read from another brand.

Where a number came from is kept in ``location_fill["fields"]["store_number"]``.
What the website step found, or did not find, is kept on the store's recaps in
``location_fill["store_lookup"]``. Both are internal: no client field reads
``location_fill``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from events.market import _STREET_SUFFIXES, parse_address_geo
from events.retailer_aliases import (
    _words,
    chain_key,
)
from recaps.recap_location import (
    _CHAIN_BY_KEY,
    _MAX_CHAIN_TOKENS,
    _SEGMENT_SPLIT_RE,
    CONF_HIGH,
    CONF_MEDIUM,
    ChainIndex,
    Snippet,
    StreetKey,
    _clean,
    chain_in_text,
    street_key,
    title_store_text,
)

logger = logging.getLogger(__name__)

# ─── Who said it ────────────────────────────────────────────────────

BA_TYPED = "ba_typed"
# The BA sent the form with the number Spark had filled in for them.
BA_KEPT = "ba_kept"
# The BA emptied a number Spark had filled in.
BA_CLEARED = "ba_cleared"
STAFF = "staff"
STAFF_ACCEPTED = "staff_accepted"
# Copied to the store's other recaps when staff decided one of them.
STAFF_STORE = "staff_store"
REQUEST = "request_store_number"
RECEIPT = "receipt"
SAME_ADDRESS = "same_address"
WEBSITE = "chain_website"

# A person's entry on this recap. Spark never replaces it, blank included.
HAND_SOURCES = frozenset({BA_TYPED, BA_KEPT, BA_CLEARED, STAFF, STAFF_ACCEPTED})
# Repeats a number that is already on another recap, so it proves nothing new.
COPY_SOURCES = frozenset({SAME_ADDRESS, STAFF_STORE, BA_KEPT})

STEP_REQUEST = "request"
STEP_TEXT = "text"
STEP_RECEIPT = "receipt"
STEP_SAME_ADDRESS = "same_address"
STEPS = (STEP_REQUEST, STEP_TEXT, STEP_RECEIPT, STEP_SAME_ADDRESS)

LOOKUP_FOUND = "found"
LOOKUP_SUGGESTED = "suggested"
LOOKUP_NOTHING = "nothing"
LOOKUP_DISMISSED = "dismissed"

_MAX_DIGITS = 6

_SOURCE_LABELS = {
    BA_TYPED: "Typed by the BA",
    BA_KEPT: "Confirmed by the BA",
    BA_CLEARED: "Removed by the BA",
    STAFF: "Entered by staff",
    STAFF_ACCEPTED: "Accepted by staff",
    STAFF_STORE: "From staff, on another visit to this store",
    REQUEST: "From the request",
    RECEIPT: "From a receipt on this recap",
    SAME_ADDRESS: "From another visit at this address",
    WEBSITE: "From the chain's website",
}


def source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source, "From the store name" if source else "")


# ─── Reading a number ───────────────────────────────────────────────

_NUMBER_RE = re.compile(
    r"(?:store|str|shop|location|loc|number|num|nbr|no)?\s*[.:]?\s*"
    r"(?:number|num|nbr|no)?\s*[.:]?\s*#?\s*(?:[A-Za-z]{1,2}[-\s]?)?0*(\d{1,6})",
    re.I,
)


def clean_number(value) -> str:
    """The digits of a store number written on its own ("#0614", "Store 614",
    "T-1234"), else "". Import placeholders (chain-ZIP) and anything that is
    more than a number ("614 Main St", "don't know") are not numbers."""
    from ambassadors.checkin_web import real_store_number

    text = _clean(real_store_number(str(value or "")))
    match = _NUMBER_RE.fullmatch(text)
    digits = match.group(1).lstrip("0") if match else ""
    return digits if len(digits) <= _MAX_DIGITS else ""


# Written before a number that marks it as a store number.
_MARK_WORDS = {"hashmark", "store", "no", "num", "number", "nbr"}
# "#12" after one of these is a shift, a suite or a table, not a store.
_NOT_A_STORE_WORDS = {
    "shift", "demo", "day", "visit", "event", "week", "part", "phase", "booth",
    "table", "aisle", "lane", "register", "suite", "ste", "unit", "apt", "bldg",
    "building", "space", "floor", "ba", "team", "activation", "sampling", "order",
    "invoice", "po", "exit",
}  # fmt: skip
_NOT_A_NAME = _NOT_A_STORE_WORDS | set(_STREET_SUFFIXES)
_MARKED_RE = re.compile(
    rf"(?P<between>(?:[a-z]+ )*?)(?:(?:{'|'.join(sorted(_MARK_WORDS))}) )+0*(?P<number>\d+)\b"
)
# Chains whose name is an everyday word: "Little Giant Deli" is not Giant.
_EVERYDAY_NAMES = {
    "Giant", "Target", "Pavilions", "Central Market", "The Fresh Market",
    "Sprouts Farmers Market", "Market of Choice",
}  # fmt: skip


def _tokens(text: str) -> list[str]:
    return _words((text or "").replace("#", " hashmark ")).split()


def text_number(
    text: str | None,
    chain: str,
    keys: dict[str, str],
    *,
    in_address: bool = False,
    house_number: str = "",
    town: tuple[str, ...] = (),
) -> str:
    """The store number written with ``chain`` in ``text``, else "".

    A marked number counts after the chain, with only words between ("H-E-B
    #614", "Kroger Mueller Store 412", "Total Wine (Sarasota) #903"); in an
    address, only right after it. A bare one counts only right after it with
    nothing but the town behind ("H-E-B 540 Austin"), and never when it could
    be the house number, a ZIP or a year. One digit is too often a second
    visit ("HEB #2"), and up to 12 followed by anything can be a time."""
    segments = [_tokens(part) for part in _SEGMENT_SPLIT_RE.split(text or "")]
    for at, tokens in enumerate(segments):
        end = _chain_end(tokens, chain, keys)
        if end is None:
            continue
        rest = tokens[end:] if end >= 0 else []
        later = [t for part in segments[at + 1 :] for t in part]
        number, tail = "", []
        marked = _MARKED_RE.match(" ".join(rest + later))
        if marked:
            words = marked["between"].split()
            if not words or not (in_address or set(words) & _NOT_A_NAME):
                number = marked["number"]
                tail = (rest + later)[marked.group().count(" ") + 1 :]
        elif (
            rest
            and rest[0].isdigit()
            and tuple(rest[1:]) in ((), town)
            and not in_address
        ):
            number, tail = rest[0].lstrip("0"), rest[1:] + later
            if len(number) > 4 or 2015 <= int(number or 0) <= 2040:
                return ""
        if not 2 <= len(number) <= _MAX_DIGITS or number == house_number:
            return ""
        if int(number) <= 12 and tail:
            return ""
        # "HEB Store 2701 E 7th St" is an address.
        street = next((t for t in tail[:4] if t.isdigit() or t in _STREET_SUFFIXES), "")
        if street in _STREET_SUFFIXES and "#" not in (text or ""):
            return ""
        return number
    return ""


def _chain_end(tokens: list[str], chain: str, keys: dict[str, str]) -> int | None:
    """Where ``chain``'s name ends in ``tokens``; -1 when another chain is
    named first, None when no chain is named."""
    for i in range(len(tokens)):
        for n in range(min(_MAX_CHAIN_TOKENS, len(tokens) - i), 0, -1):
            hit = keys.get("".join(tokens[i : i + n]))
            if hit:
                return i + n if _CHAIN_BY_KEY.get(chain_key(hit), hit) == chain else -1
    return None


def numbered_chain(name: str | None) -> str:
    """The fixed chain a store name starts with ("H-E-B Mueller", "Total Wine
    (Sarasota)"), else "". An everyday word must be the whole name."""
    head = next((t for t in map(_tokens, _SEGMENT_SPLIT_RE.split(name or "")) if t), [])
    for n in range(min(_MAX_CHAIN_TOKENS, len(head)), 0, -1):
        chain = _CHAIN_BY_KEY.get("".join(head[:n]))
        if chain:
            more = [t for t in head[n:] if t not in _MARK_WORDS and not t.isdigit()]
            return "" if more and chain in _EVERYDAY_NAMES else chain
    return ""


# ─── Places ─────────────────────────────────────────────────────────

_TOWN_WORDS = {"saint": "st", "fort": "ft", "mount": "mt"}


def _town(name: str | None) -> tuple[str, ...]:
    return tuple(_TOWN_WORDS.get(t, t) for t in _words(name).split())


@dataclass(frozen=True)
class Spot:
    """A street address with its town, from the address and, where that is
    silent, the row's own city and state."""

    text: str
    key: StreetKey | None = None
    city: tuple[str, ...] = ()
    state: str = ""
    zip: str = ""

    @classmethod
    def of(
        cls, address: str | None, city: str | None = "", state: str | None = ""
    ) -> Spot:
        text = _clean(address)
        # "H-E-B, 2701 E 7th St, Austin": the address starts at the number.
        street = re.search(r",\s*(\d.*)", text)
        if street and street_key(text) is None and street_key(street.group(1)):
            text = street.group(1)
        geo = parse_address_geo(text)
        tail = re.search(
            r"\b(\d{5})(?:-\d{4})?\s*(?:,?\s*(?:usa|united states))?$", text, re.I
        )
        return cls(
            text=text,
            key=street_key(text),
            city=_town(geo.city or city),
            state=(geo.state_code or state or "").strip().upper(),
            zip=geo.zip or (tail.group(1) if tail else ""),
        )

    def differs(self, other: Spot) -> bool:
        """Something both of them state is not the same."""
        if self.key and other.key and not self.key.same_place(other.key):
            return True
        if self.state and other.state and self.state != other.state:
            return True
        if self.zip and other.zip:
            return self.zip != other.zip
        return bool(self.city and other.city and self.city != other.city)

    def same_as(self, other: Spot) -> bool:
        """The same street address in the same town. The town must be stated
        on both: "100 Main St" alone is in half the towns of a state."""
        if self.key is None or other.key is None or self.differs(other):
            return False
        if (self.zip and other.zip) or (self.city and other.city):
            return True
        return _words(self.text) == _words(other.text)

    @property
    def house(self) -> str:
        return self.key.number if self.key else ""

    @property
    def placed(self) -> bool:
        """Enough of an address to look the store up."""
        return bool(self.key and (self.zip or (self.city and self.state)))


# ─── A brand's stores by address ────────────────────────────────────


@dataclass
class StoreVisit:
    """One of the brand's recaps or requests at an address."""

    spot: Spot
    chain: str
    # The number it shows, or that its own title or receipts give.
    number: str = ""
    # Its number repeats one that is already on another recap.
    copied: bool = False
    # A recap Spark may still fill.
    blank: bool = False
    recap_id: int | None = None
    request_id: int | None = None
    lookup: dict = field(default_factory=dict)


def _row_chain(index: ChainIndex, names, texts) -> str:
    """The chain a row shows: the first store name it carries, else the one
    named in its text (the order the reports read it in)."""
    for name in names:
        if _clean(name):
            return index.canonical(name) or chain_in_text(name, index)[0]
    for text in texts:
        chain = chain_in_text(text, index, builtin_only=True)[0]
        if chain:
            return chain
    return ""


class StoreBook:
    """One brand's visits by street address. Never holds another brand's."""

    def __init__(self):
        self._visits: dict[tuple, list[StoreVisit]] = {}

    def add(self, visit: StoreVisit) -> None:
        if visit.spot.key is not None and visit.chain:
            key = (visit.chain, visit.spot.key.number, visit.spot.key.name)
            self._visits.setdefault(key, []).append(visit)

    def at(self, spot: Spot | None, chain: str) -> list[StoreVisit]:
        if spot is None or spot.key is None or not chain:
            return []
        rows = self._visits.get((chain, spot.key.number, spot.key.name), ())
        return [v for v in rows if spot.same_as(v.spot)]

    def numbers_at(self, spot, chain, *, recap_id=None, request_id=None) -> list[str]:
        """The distinct numbers the brand's other visits to this store show."""
        return sorted(
            {
                v.number
                for v in self.at(spot, chain)
                if v.number
                and not v.copied
                and not (v.recap_id and v.recap_id == recap_id)
                and not (v.request_id and v.request_id == request_id)
            }
        )

    def lookup_at(self, spot, chain) -> dict:
        """What the website step already learned about this store."""
        for visit in self.at(spot, chain):
            if visit.lookup:
                return visit.lookup
        return {}

    @classmethod
    def for_tenant(
        cls, tenant_id: int, index: ChainIndex, *, house_number: str = ""
    ) -> StoreBook:
        """``house_number`` narrows the read to addresses that contain it: one
        recap, not a whole backfill."""
        from events.models import Request
        from recaps.models import CustomRecap, ReceiptReading

        book = cls()

        def near(*fields):
            q = Q()
            for name in fields:
                q |= (
                    Q(**{f"{name}__contains": house_number})
                    if house_number
                    else ~Q(**{name: ""})
                )
            return q

        def spot_of(addresses, city, state) -> Spot:
            spots = [Spot.of(a, city, state) for a in addresses]
            return next((x for x in spots if x.key is not None), spots[0])

        requests = (
            Request.objects.filter(tenant_id=tenant_id, deleted_at__isnull=True)
            .exclude(store_number="")
            .filter(near("address", "retailer_address"))
        )
        for r in requests.values(
            "id", "address", "retailer_address", "store_number", "retailer__name",
            "retailer_name", "name", "location__name", "state__code",
        ):  # fmt: skip
            spot = spot_of(
                (r["address"], r["retailer_address"]),
                r["location__name"],
                r["state__code"],
            )
            number = clean_number(r["store_number"])
            if number and number != spot.zip:
                chain = _row_chain(
                    index, (r["retailer__name"], r["retailer_name"]), (r["name"],)
                )
                book.add(StoreVisit(spot, chain, number, request_id=r["id"]))

        live = Q(event__request__isnull=True) | Q(
            event__request__deleted_at__isnull=True
        )
        recaps = CustomRecap.objects.filter(live, tenant_id=tenant_id).filter(
            near("event__address", "typed_store_address")
        )
        by_recap: dict[int, StoreVisit] = {}
        for r in recaps.values(
            "id", "name", "store_number", "location_fill", "event__address",
            "typed_store_address", "typed_store_name", "event__name", "retailer__name",
            "event__retailer__name", "event__request__retailer__name",
            "event__request__retailer_name", "location__name", "event__location__name",
            "state__code", "event__state__code",
        ):  # fmt: skip
            chain = _row_chain(
                index,
                (
                    r["retailer__name"], r["event__retailer__name"],
                    r["event__request__retailer__name"], r["event__request__retailer_name"],
                    r["typed_store_name"],
                ),
                (title_store_text(r["event__name"]), r["event__name"]),
            )  # fmt: skip
            spot = spot_of(
                (r["event__address"], r["typed_store_address"]),
                r["location__name"] or r["event__location__name"],
                r["state__code"] or r["event__state__code"],
            )
            fill = r["location_fill"] or {}
            blank = may_fill(r["store_number"], fill)
            visit = StoreVisit(
                spot,
                chain,
                text_number(r["name"], chain, index.keys, house_number=spot.house)
                if blank
                else clean_number(r["store_number"]),
                copied=stamp_of(fill).get("source") in COPY_SOURCES,
                blank=blank,
                recap_id=r["id"],
                lookup=fill.get("store_lookup") or {},
            )
            by_recap[r["id"]] = visit
            book.add(visit)

        printed: dict[int, set[str]] = {}
        readings = ReceiptReading.objects.filter(
            status=ReceiptReading.STATUS_READ,
            custom_recap_file__custom_recap__in=recaps.filter(
                Q(store_number="") | Q(store_number__isnull=True)
            ),
        ).exclude(store_number="")
        for reading in readings.select_related("custom_recap_file"):
            recap_id = reading.custom_recap_file.custom_recap_id
            visit = by_recap.get(recap_id)
            if visit is not None and visit.blank and not visit.number:
                printed.setdefault(recap_id, set()).add(
                    receipt_number(reading, visit.chain, visit.spot, index)
                )
        for recap_id, numbers in printed.items():
            numbers.discard("")
            if len(numbers) == 1:
                by_recap[recap_id].number = numbers.pop()
        return book


def receipt_number(reading, chain: str, spot: Spot | None, index: ChainIndex) -> str:
    """The number on a receipt of the same chain, unless what the receipt
    prints about the place says it is another store."""
    merchant = (
        index.canonical(reading.merchant)
        or chain_in_text(reading.merchant, builtin_only=True)[0]
    )
    if not chain or merchant != chain:
        return ""
    printed = Spot.of(reading.address, reading.city, reading.state_code)
    if spot is not None and printed.differs(spot):
        return ""
    return clean_number(reading.store_number)


# ─── Working it out ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Found:
    number: str
    step: str
    source: str
    confidence: str = CONF_HIGH


@dataclass
class Answer:
    """What Spark's own sources say about one recap (or upcoming event)."""

    number: str = ""
    step: str = ""
    source: str = ""
    confidence: str = ""
    found: list[Found] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    disagree: bool = False


_WHO_SAYS = {
    STEP_REQUEST: "the request",
    STEP_TEXT: "the store name",
    STEP_RECEIPT: "a receipt",
    STEP_SAME_ADDRESS: "another visit at this address",
}


def who_says(found: list[Found]) -> str:
    """ "614 from the request, 615 from a receipt" """
    seen: dict[str, str] = {}
    for f in found:
        seen.setdefault(f.number, _WHO_SAYS[f.step])
    return ", ".join(f"{number} from {who}" for number, who in seen.items())


def work_out(
    *,
    chain: str,
    spot: Spot | None,
    texts: list[tuple[str, str]],
    index: ChainIndex,
    request=None,
    readings=(),
    book: StoreBook | None = None,
    recap_id: int | None = None,
) -> Answer:
    """Every source that knows this store's number, and the number when they
    all agree. ``texts``: ``(source, text)`` naming the store."""
    out = Answer()
    if not chain:
        return out
    spot = spot or Spot("")

    request_moved = False
    if request is not None:
        req_spot = Spot.of(
            request.address or request.retailer_address,
            getattr(request.location, "name", ""),
            getattr(request.state, "code", ""),
        )
        # The demo ran at another store than the one requested.
        request_moved = req_spot.differs(spot)
        req_chain = _row_chain(
            index,
            (getattr(request.retailer, "name", ""), request.retailer_name),
            (request.name,),
        )
        number = clean_number(request.store_number)
        if (
            number
            and number != req_spot.zip
            and not request_moved
            and req_chain in ("", chain)
        ):
            out.found.append(Found(number, STEP_REQUEST, REQUEST))

    for source, text in texts:
        if source.startswith("request") and request_moved:
            continue
        if source == "store_number_field":
            number = clean_number(text)
        else:
            in_address = source.endswith("address") or source == "address_field"
            title = source in ("event_name", "request_name", "recap_title")
            number = text_number(
                text,
                chain,
                index.builtin if in_address or title else index.keys,
                in_address=in_address,
                house_number=spot.house,
                town=spot.city,
            )
        if number and number != spot.zip:
            out.found.append(Found(number, STEP_TEXT, source))

    if chain in _CHAIN_BY_KEY.values():
        for reading in readings:
            number = receipt_number(reading, chain, spot, index)
            if number:
                out.found.append(Found(number, STEP_RECEIPT, RECEIPT, CONF_MEDIUM))

    if book is not None:
        for number in book.numbers_at(
            spot, chain, recap_id=recap_id, request_id=getattr(request, "id", None)
        ):
            out.found.append(
                Found(number, STEP_SAME_ADDRESS, SAME_ADDRESS, CONF_MEDIUM)
            )

    numbers = {f.number for f in out.found}
    if len(numbers) > 1:
        out.disagree = True
        out.notes.append(
            f"store_number: sources disagree ({who_says(out.found)}); left blank"
        )
    elif numbers:
        first = out.found[0]
        out.number, out.step, out.source = first.number, first.step, first.source
        out.confidence = first.confidence
    return out


_ADDRESS_ORDER = ("event_address", "typed_address", "request_address", "address_field")


def recap_spot(snippets: list[Snippet], city: str, state: str) -> Spot | None:
    """Where the recap happened: the event's address first."""
    first: Spot | None = None
    for source in _ADDRESS_ORDER:
        for snippet in snippets:
            if snippet.source == source:
                spot = Spot.of(snippet.text, city, state)
                if spot.key is not None:
                    return spot
                first = first or spot
    if first is None and (city or state):
        first = Spot.of("", city, state)
    return first


def recap_answer(
    recap,
    snippets: list[Snippet],
    *,
    chain: str,
    retailer: str,
    retailer_source: str,
    city: str,
    state: str,
    index: ChainIndex,
    book: StoreBook | None,
) -> tuple[Answer, Spot | None]:
    """:func:`work_out` for a filed recap."""
    event = recap.event
    spot = recap_spot(snippets, city, state)
    texts = [(f"{retailer_source}_retailer", retailer)] if retailer else []
    texts += [
        (s.source, s.text)
        for s in snippets
        if s.source not in ("city_field", "state_field")
    ]
    texts.append(("recap_title", recap.name or ""))
    answer = work_out(
        chain=chain,
        spot=spot,
        texts=texts,
        index=index,
        request=getattr(event, "request", None) if event is not None else None,
        readings=_readings(recap),
        book=book,
        recap_id=recap.id,
    )
    return answer, spot


def _readings(recap):
    from recaps.models import ReceiptReading

    cached = getattr(recap, "_store_number_readings", None)
    if cached is not None:
        return cached
    return list(
        ReceiptReading.objects.filter(
            custom_recap_file__custom_recap_id=recap.id,
            status=ReceiptReading.STATUS_READ,
        ).exclude(store_number="")
    )


def load_readings(recaps) -> None:
    """One query for a page of recaps instead of one each."""
    from recaps.models import ReceiptReading

    by_id = {r.id: [] for r in recaps}
    rows = (
        ReceiptReading.objects.filter(
            custom_recap_file__custom_recap_id__in=list(by_id),
            status=ReceiptReading.STATUS_READ,
        )
        .exclude(store_number="")
        .select_related("custom_recap_file")
    )
    for reading in rows:
        by_id[reading.custom_recap_file.custom_recap_id].append(reading)
    for recap in recaps:
        recap._store_number_readings = by_id[recap.id]


# ─── What is written ────────────────────────────────────────────────


def stamp_of(fill: dict | None) -> dict:
    return ((fill or {}).get("fields") or {}).get("store_number") or {}


def may_fill(number: str | None, fill: dict | None) -> bool:
    """Spark may write a number: there is none, and no person left it so."""
    return (
        not (number or "").strip() and stamp_of(fill).get("source") not in HAND_SOURCES
    )


def _spark_filled(number: str | None, fill: dict | None) -> bool:
    """The number came from Spark's own sources, not from a person or from
    the chain's own page."""
    source = stamp_of(fill).get("source", "")
    decided = HAND_SOURCES | {STAFF_STORE, WEBSITE}
    return bool((number or "").strip() and source and source not in decided)


def stamped(
    fill: dict | None,
    number: str,
    source: str,
    *,
    before: str = "",
    confidence: str = CONF_HIGH,
    chain: str = "",
    address: str = "",
    **extra,
) -> dict:
    """``location_fill`` with this number's record on it."""
    out = dict(fill or {})
    fields = dict(out.get("fields") or {})
    fields["store_number"] = {
        "value": number,
        "source": source,
        "confidence": confidence,
        "before": before or "",
        "at": timezone.now().isoformat(),
        "chain": chain,
        "address": address,
        **extra,
    }
    out["v"] = 1
    out["fields"] = fields
    return out


def _locked(recap_ids) -> list:
    """The recaps' numbers and records, locked for this transaction."""
    from recaps.models import CustomRecap

    return list(
        CustomRecap.objects.select_for_update()
        .filter(id__in=recap_ids)
        .order_by("id")
        .values("id", "tenant_id", "store_number", "location_fill")
    )


def _save(recap_id: int, **values) -> None:
    from recaps.models import CustomRecap

    CustomRecap.objects.filter(pk=recap_id).update(updated_at=timezone.now(), **values)


def _refresh_reports(tenant_id: int) -> None:
    from recaps.report_cache import bump_tenant_report_cache

    bump_tenant_report_cache(tenant_id)


def fill_blank(
    recap_ids,
    number: str,
    source: str,
    *,
    chain: str,
    address: str,
    confidence: str = CONF_HIGH,
    lookup: dict | None = None,
    **extra,
) -> list[int]:
    """Write a number Spark worked out onto the recaps that still have none.
    Returns the ids written."""
    done = []
    with transaction.atomic():
        for row in _locked(recap_ids):
            if not may_fill(row["store_number"], row["location_fill"]):
                continue
            fill = stamped(
                row["location_fill"],
                number,
                source,
                confidence=confidence,
                chain=chain,
                address=address,
                **extra,
            )
            if lookup:
                fill["store_lookup"] = lookup
            _save(row["id"], store_number=number, location_fill=fill)
            done.append(row["id"])
    return done


def remember_lookup(recap_ids, lookup: dict) -> None:
    """Keep what the website step learned on the store's recaps, so the store
    is not looked up again."""
    with transaction.atomic():
        for row in _locked(recap_ids):
            _save(
                row["id"],
                location_fill={**(row["location_fill"] or {}), "store_lookup": lookup},
            )


# ─── The BA's own entry ─────────────────────────────────────────────


def ba_number_fields(
    typed: str | None,
    *,
    known: str = "",
    number: str = "",
    fill: dict | None = None,
    chain: str = "",
    address: str = "",
) -> dict:
    """The recap fields to save for what the BA sent, {} for nothing new.

    ``typed`` is None when the form did not ask. ``known`` is the number the
    box was filled with. A staff entry stays."""
    current = stamp_of(fill)
    if typed is None or current.get("source") in (STAFF, STAFF_ACCEPTED):
        return {}
    where = {"before": number or "", "chain": chain, "address": address}
    value = clean_number(typed)
    if value:
        source = BA_KEPT if value == known else BA_TYPED
        if value == number and current.get("source") in (BA_TYPED, source):
            return {}
        return {
            "store_number": value,
            "location_fill": stamped(fill, value, source, **where),
        }
    if not typed.strip() and known:
        return {
            "store_number": "",
            "location_fill": stamped(
                fill, "", BA_CLEARED, **{**where, "before": known}
            ),
        }
    return {}


def _event_store(event) -> tuple[Spot, str, list[tuple[str, str]]]:
    """``(where, chain, texts)`` of an event at a numbered chain; chain "" at
    any other store."""
    from recaps.recap_location import current_values, gather_snippets

    # The same readings a recap filed on this event will get.
    stub = SimpleNamespace(
        event=event,
        store_number="",
        location_fill={},
        retailer_id=None,
        location=None,
        state=None,
        typed_store_name="",
        typed_store_address="",
        custom_field_value=SimpleNamespace(all=lambda: []),
    )
    cur = current_values(stub)
    snippets = gather_snippets(stub)
    names = (
        [cur.retailer] if cur.retailer else [title_store_text(event.name), event.name]
    )
    chain = next((c for c in map(numbered_chain, names) if c), "")
    texts = [(f"{cur.retailer_source}_retailer", cur.retailer)] if cur.retailer else []
    texts += [(s.source, s.text) for s in snippets]
    return recap_spot(snippets, cur.city, cur.state_code) or Spot(""), chain, texts


def event_store(event) -> dict:
    """``{"chain", "address"}`` a number typed at this event belongs to."""
    spot, chain, _texts = _event_store(event)
    return {"chain": chain, "address": spot.text}


def store_number_ask(event) -> dict | None:
    """What the recap form's store number box needs, or None when it must not
    ask: only a retail demo at a chain whose stores are numbered."""
    from recaps.recap_types import RECAP_TYPE_RETAIL, classify_recap_type_from_names

    template = getattr(event, "custom_recap_template", None)
    kind = classify_recap_type_from_names(
        getattr(event.event_type, "name", ""),
        getattr(template, "name", ""),
        getattr(
            getattr(getattr(event, "request", None), "request_type", None), "name", ""
        ),
    )
    if kind != RECAP_TYPE_RETAIL:
        return None
    spot, chain, texts = _event_store(event)
    if not chain:
        return None
    index = ChainIndex.for_tenant(event.tenant_id)
    book = None
    if spot.key is not None:
        book = StoreBook.for_tenant(
            event.tenant_id, index, house_number=spot.key.number
        )
    answer = work_out(
        chain=chain,
        spot=spot,
        texts=texts,
        index=index,
        request=getattr(event, "request", None),
        book=book,
    )
    return {"number": answer.number}


# ─── After a recap is filed or its receipt read ─────────────────────


def _load(recap_id: int) -> Any:
    from recaps.models import CustomRecap

    return (
        CustomRecap.objects.filter(pk=recap_id)
        .select_related(
            "retailer",
            "location",
            "state",
            "ambassador__user",
            "custom_recap_template__event_type",
            "event__retailer",
            "event__location__state",
            "event__state",
            "event__event_type",
            "event__custom_recap_template",
            "event__request__retailer",
            "event__request__state",
            "event__request__location",
            "event__request__request_type",
        )
        .prefetch_related("custom_field_value__custom_field")
        .first()
    )


def _index(tenant_id: int) -> ChainIndex:
    from events.models import Retailer

    rows = Retailer.objects.filter(tenant_id=tenant_id).exclude(name="").order_by("id")
    return ChainIndex.for_tenant(tenant_id, list(rows.values_list("id", "name")))


def _read(recap) -> tuple[Answer, Spot | None, str, StoreBook | None]:
    """What Spark's sources say about one recap, with its store and the
    brand's other visits near that address."""
    from recaps.recap_location import current_values, gather_snippets, propose

    index = _index(recap.tenant_id)
    cur = current_values(recap)
    spot = recap_spot(gather_snippets(recap), cur.city, cur.state_code)
    book = None
    if spot is not None and spot.key is not None:
        book = StoreBook.for_tenant(
            recap.tenant_id, index, house_number=spot.key.number
        )
    prop = propose(recap, index, None, None, book)
    return prop.number_answer, prop.number_spot, prop.chain, book


def fill_recap_store_number(recap_id: int) -> str:
    """Work the number out from what Spark already has (no network) and write
    it when the recap has none. A number Spark had filled from the same
    sources is taken back when they no longer agree (a second receipt).
    Returns the number written."""
    recap = _load(recap_id)
    if recap is None:
        return ""
    filled = _spark_filled(recap.store_number, recap.location_fill)
    if not filled and not may_fill(recap.store_number, recap.location_fill):
        return ""
    answer, spot, chain, book = _read(recap)
    if filled:
        if answer.disagree:
            _take_back(recap.id, recap.store_number)
            _refresh_reports(recap.tenant_id)
        return ""
    address = spot.text if spot is not None else ""
    if answer.number:
        if fill_blank(
            [recap.id],
            answer.number,
            answer.source,
            chain=chain,
            address=address,
            confidence=answer.confidence,
        ):
            _refresh_reports(recap.tenant_id)
            return answer.number
        return ""
    known = (
        book.lookup_at(spot, chain) if book is not None and not answer.disagree else {}
    )
    if known and not (recap.location_fill or {}).get("store_lookup"):
        remember_lookup([recap.id], known)
    return ""


def _take_back(recap_id: int, number: str) -> None:
    """Blank a number Spark filled, unless someone changed it meanwhile."""
    with transaction.atomic():
        for row in _locked([recap_id]):
            if row["store_number"] == number and _spark_filled(
                number, row["location_fill"]
            ):
                _save(
                    row["id"],
                    store_number="",
                    location_fill=_without_number(row["location_fill"]),
                )


def _without_number(fill: dict | None) -> dict:
    out = dict(fill or {})
    out["fields"] = {
        k: v for k, v in (out.get("fields") or {}).items() if k != "store_number"
    }
    return out


def fill_quietly(recap_id: int) -> None:
    """:func:`fill_recap_store_number` for a background step: a failure is
    logged and never reaches the step it runs in."""
    try:
        fill_recap_store_number(int(recap_id))
    except Exception:  # noqa: BLE001
        logger.warning(
            "store number not worked out for recap %s", recap_id, exc_info=True
        )


def fill_event_store_numbers(event_id: int) -> None:
    """:func:`fill_quietly` for the event's recaps that have no number."""
    from recaps.models import CustomRecap

    blank = CustomRecap.objects.filter(event_id=event_id).filter(
        Q(store_number="") | Q(store_number__isnull=True)
    )
    for recap_id in list(blank.order_by("id").values_list("id", flat=True)):
        fill_quietly(recap_id)


def store_changed(recap) -> dict:
    """The fields to save with ``recap``'s unsaved new store (retailer or
    event): the number Spark had filled was the old store's. A number a person
    typed stays. {} when nothing changes. Follow the save with
    :func:`fill_quietly` to work it out again."""
    from recaps.models import CustomRecap

    source = stamp_of(recap.location_fill).get("source")
    if not (recap.store_number or "").strip() or not source or source in HAND_SOURCES:
        return {}
    saved = CustomRecap.objects.filter(pk=recap.pk).values_list(
        "retailer_id", "event_id"
    )
    if list(saved) == [(recap.retailer_id, recap.event_id)]:
        return {}
    fill = _without_number(recap.location_fill)
    fill.pop("store_lookup", None)
    return {"store_number": "", "location_fill": fill}


# ─── A run's report, and the stores left to look up ─────────────────

NO_CHAIN = "Other stores"


@dataclass
class WaitingStore:
    """One physical store whose number nothing in Spark gives."""

    chain: str
    spot: Spot
    recap_ids: list[int] = field(default_factory=list)


class NumberReport:
    """Counts one run's store numbers per chain, and collects the stores to
    look up on the chain's website: each store once, however many recaps."""

    def __init__(self, book: StoreBook, *, apply: bool):
        self.book = book
        self.apply = apply
        self.chains: dict[str, dict] = {}
        self.waiting: dict[tuple, list[WaitingStore]] = {}

    def add(self, recap, prop) -> None:
        """Count one recap of the run (after its proposal was written)."""
        chain, spot = prop.chain, prop.number_spot
        known_chain = chain in _CHAIN_BY_KEY.values()
        name = chain if known_chain else NO_CHAIN
        row = self.chains.setdefault(
            name,
            {
                "chain": name,
                "recaps": 0,
                "with_number": 0,
                "fills": dict.fromkeys(STEPS, 0),
                "sources_disagree": 0,
                "suggested": 0,
                "to_look_up": 0,
                "stores_to_look_up": 0,
            },
        )
        row["recaps"] += 1
        if (recap.store_number or "").strip():
            row["with_number"] += 1
        elif "store_number" in prop.changes:
            row["fills"][prop.number_answer.step] += 1
        elif prop.number_answer.disagree:
            row["sources_disagree"] += 1
        elif known_chain and may_fill(recap.store_number, recap.location_fill):
            own = (recap.location_fill or {}).get("store_lookup") or {}
            known = own or self.book.lookup_at(spot, chain)
            if known:
                row["suggested"] += known.get("result") == LOOKUP_SUGGESTED
                if not own and self.apply:
                    remember_lookup([recap.id], known)
            elif spot is not None and spot.placed:
                row["to_look_up"] += 1
                row["stores_to_look_up"] += self._wait(chain, spot, recap.id)

    def _wait(self, chain: str, spot: Spot, recap_id: int) -> bool:
        """Queue the recap's store. True when the store is new."""
        stores = self.waiting.setdefault(
            (chain, spot.house, spot.key and spot.key.name), []
        )
        for store in stores:
            if store.spot.same_as(spot):
                store.recap_ids.append(recap_id)
                return False
        stores.append(WaitingStore(chain, spot, [recap_id]))
        return True

    def as_dict(self) -> dict:
        def order(row):
            return (row["chain"] == NO_CHAIN, -row["recaps"], row["chain"])

        return {"chains": sorted(self.chains.values(), key=order)}

    def look_up_stores(
        self, tenant_id: int, *, on: bool, cap: int, seconds_left=None
    ) -> dict:
        """The website step: one paid search per waiting store, the busiest
        stores first, until ``cap`` searches or the time runs out."""
        from recaps import store_number_lookup as lookup

        stores = sorted(
            (s for group in self.waiting.values() for s in group),
            key=lambda s: -len(s.recap_ids),
        )
        counts = dict.fromkeys(
            (
                "lookups",
                "found",
                "suggested",
                "nothing_found",
                "failed",
                "recaps_filled",
            ),
            0,
        )
        status = "done" if on else "not run (dry run, or web lookups are off)"
        for store in stores if on else ():
            if counts["lookups"] >= cap:
                status = f"stopped at the cap of {cap} lookups"
                break
            if seconds_left is not None and seconds_left() < lookup.LOOKUP_WORST_S:
                status = "stopped: out of time"
                break
            try:
                result = lookup.look_up(store.chain, store.spot, tenant_id=tenant_id)
            except lookup.LookupUnavailable:
                status = "unavailable (no OPENAI_API_KEY, or the AI spending cap)"
                break
            counts["lookups"] += 1
            memory = result.as_memory(store.chain, store.spot)
            if not result.result:
                counts["failed"] += 1
            elif result.result == LOOKUP_FOUND:
                counts["found"] += 1
                counts["recaps_filled"] += len(
                    fill_blank(
                        store.recap_ids,
                        result.number,
                        WEBSITE,
                        chain=store.chain,
                        address=store.spot.text,
                        lookup=memory,
                        url=result.url,
                    )
                )
            else:
                suggested = result.result == LOOKUP_SUGGESTED
                counts["suggested" if suggested else "nothing_found"] += 1
                remember_lookup(store.recap_ids, memory)
        learned = counts["found"] + counts["suggested"] + counts["nothing_found"]
        return {
            "status": status,
            "cap": cap if on else 0,
            **counts,
            "stores_waiting": len(stores),
            "stores_left": len(stores) - learned,
        }


# ─── Staff ──────────────────────────────────────────────────────────


class StoreNumberError(ValueError):
    """Shown to staff as written."""


@dataclass
class StaffView:
    """One recap's store number, for the staff row on its page."""

    recap_id: int
    chain: str
    number: str
    source_label: str
    source_url: str
    # Why Spark left it blank, or what does not match the number shown.
    note: str
    suggestion: dict
    # Other recaps of the brand at this store that have no number.
    other_blank: int


def _siblings(recap, spot, chain, book) -> list[StoreVisit]:
    if book is None:
        return []
    return [v for v in book.at(spot, chain) if v.recap_id and v.recap_id != recap.id]


def staff_view(recap_id: int) -> StaffView | None:
    """None for a recap with no store number to have: a field event, an
    on-premise account, seeding (unless a number is already on it)."""
    from recaps.recap_types import RECAP_TYPE_RETAIL, recap_type_key

    recap = _load(recap_id)
    if recap is None:
        return None
    number = (recap.store_number or "").strip()
    if not number and recap_type_key(recap) != RECAP_TYPE_RETAIL:
        return None
    answer, spot, chain, book = _read(recap)
    stamp = stamp_of(recap.location_fill)
    note = ""
    if answer.disagree:
        note = f"The sources disagree: {who_says(answer.found)}."
    elif number and answer.number not in ("", clean_number(number)):
        note = f"Does not match: {who_says(answer.found)}."
    siblings = _siblings(recap, spot, chain, book)
    return StaffView(
        recap_id=recap.id,
        chain=chain,
        number=number,
        source_label=source_label(stamp.get("source", "")),
        source_url=str(stamp.get("url") or ""),
        note=note,
        suggestion={} if number else _suggestion(recap, spot, chain, book),
        other_blank=sum(1 for v in siblings if v.blank),
    )


def _suggestion(recap, spot, chain, book) -> dict:
    lookup = (recap.location_fill or {}).get("store_lookup") or (
        book.lookup_at(spot, chain) if book is not None else {}
    )
    if (
        lookup.get("result") != LOOKUP_SUGGESTED
        or (lookup.get("chain") or chain) != chain
    ):
        return {}
    return lookup


def staff_decide(
    recap_id: int, action: str, number: str, user_id: int | None
) -> tuple[str, int]:
    """Accept, dismiss or type a recap's number. Returns ``(what happened,
    recaps changed)``. Raises :class:`StoreNumberError` with a sentence for
    staff when it cannot be done."""
    recap = _load(recap_id)
    if recap is None:
        raise StoreNumberError("Recap not found.")
    _answer, spot, chain, book = _read(recap)
    address = spot.text if spot is not None else ""
    siblings = [v.recap_id for v in _siblings(recap, spot, chain, book) if v.recap_id]
    suggestion = _suggestion(recap, spot, chain, book)

    if action == "dismiss":
        if not suggestion:
            raise StoreNumberError("There is no suggestion to dismiss.")
        lookup = {
            **suggestion,
            "result": LOOKUP_DISMISSED,
            "at": timezone.now().isoformat(),
            "by": user_id,
        }
        remember_lookup([recap.id, *siblings], lookup)
        return "Suggestion dismissed.", 0

    if action == "accept":
        if (recap.store_number or "").strip():
            raise StoreNumberError("This recap already has a store number.")
        if not suggestion:
            raise StoreNumberError("There is no suggestion to accept.")
        value, source = clean_number(suggestion.get("number")), STAFF_ACCEPTED
        url = str(suggestion.get("url") or "")
    elif action == "set":
        value, source, url = clean_number(number), STAFF, ""
        if (number or "").strip() and not value:
            raise StoreNumberError(
                "Use only the digits of the store number, like 1234."
            )
    else:
        raise StoreNumberError("Unknown action.")

    changed = 0
    with transaction.atomic():
        rows = {r["id"]: r for r in _locked([recap.id, *siblings])}
        own = rows.pop(recap.id)
        old = (own["store_number"] or "").strip()
        _save(
            recap.id,
            store_number=value,
            location_fill=stamped(
                own["location_fill"],
                value,
                source,
                before=old,
                chain=chain,
                address=address,
                by=user_id,
                url=url,
            ),
        )
        for row in rows.values():
            shown = (row["store_number"] or "").strip()
            said_by = stamp_of(row["location_fill"]).get("source")
            blank = may_fill(row["store_number"], row["location_fill"])
            copy_of_old = (
                bool(old) and shown == old and said_by in (SAME_ADDRESS, STAFF_STORE)
            )
            if (value and blank) or copy_of_old:
                fill = stamped(
                    row["location_fill"],
                    value,
                    STAFF_STORE,
                    before=shown,
                    chain=chain,
                    address=address,
                    by=user_id,
                    url=url,
                )
                _save(row["id"], store_number=value, location_fill=fill)
                changed += 1
    _refresh_reports(recap.tenant_id)
    if not value:
        said = "Store number removed."
    else:
        said = f"Saved store number {value}."
    if changed:
        said += f" Also updated {changed} other visit{'s' if changed != 1 else ''} to this store."
    return said, changed + 1
