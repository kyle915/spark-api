"""Find a chain's store number at a street address on the chain's own website.

The last step of ``recaps.store_numbers``, for a store nothing in Spark gives a
number for. A web search model is told only the chain and the store's address:
no brand, BA, client or recap.

The model's word is never enough. The page it names is opened here, and the
number counts only when that page is on the chain's own website and shows the
same street address, in the same town, together with that number. Anything
weaker that still has a source is a suggestion for staff. An answer with no
source is not used at all.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.utils import timezone

from recaps.store_numbers import (
    LOOKUP_FOUND,
    LOOKUP_NOTHING,
    LOOKUP_SUGGESTED,
    Spot,
    clean_number,
)

# Each chain's own website. A page anywhere else can only be a suggestion, and
# only pages here are ever opened.
CHAIN_SITES: dict[str, tuple[str, ...]] = {
    "H-E-B": ("heb.com",),
    "Whole Foods Market": ("wholefoodsmarket.com",),
    "Kroger": ("kroger.com",),
    "Albertsons": ("albertsons.com",),
    "Vons": ("vons.com",),
    "Safeway": ("safeway.com",),
    "Ralphs": ("ralphs.com",),
    "Pavilions": ("pavilions.com",),
    "Sprouts Farmers Market": ("sprouts.com",),
    "Trader Joe's": ("traderjoes.com",),
    "Publix": ("publix.com",),
    "Wegmans": ("wegmans.com",),
    "Harris Teeter": ("harristeeter.com",),
    "Meijer": ("meijer.com",),
    "Target": ("target.com",),
    "Walmart": ("walmart.com",),
    "Costco": ("costco.com",),
    "Sam's Club": ("samsclub.com",),
    "BJ's Wholesale Club": ("bjs.com",),
    "Total Wine & More": ("totalwine.com",),
    "BevMo!": ("bevmo.com",),
    "Spec's": ("specsonline.com",),
    "Binny's Beverage Depot": ("binnys.com",),
    "ABC Fine Wine & Spirits": ("abcfws.com",),
    "Twin Liquors": ("twinliquors.com",),
    "Central Market": ("centralmarket.com",),
    "CVS": ("cvs.com",),
    "Walgreens": ("walgreens.com",),
    "7-Eleven": ("7-eleven.com",),
    "Circle K": ("circlek.com",),
    "Food Lion": ("foodlion.com",),
    "Giant Eagle": ("gianteagle.com",),
    "Hy-Vee": ("hy-vee.com",),
    "Stater Bros.": ("staterbros.com",),
    "Smart & Final": ("smartandfinal.com",),
    "The Fresh Market": ("thefreshmarket.com",),
    "Gelson's": ("gelsons.com",),
    "Bristol Farms": ("bristolfarms.com",),
    "Erewhon": ("erewhon.com",),
    "Jewel-Osco": ("jewelosco.com",),
    "King Soopers": ("kingsoopers.com",),
    "Fry's Food Stores": ("frysfood.com",),
    "Fred Meyer": ("fredmeyer.com",),
    "Market of Choice": ("marketofchoice.com",),
    "Winn-Dixie": ("winndixie.com",),
    "ShopRite": ("shoprite.com",),
    "Stop & Shop": ("stopandshop.com",),
    "Hannaford": ("hannaford.com",),
    "Raley's": ("raleys.com",),
    "WinCo Foods": ("wincofoods.com",),
    "Lowes Foods": ("lowesfoods.com",),
    "Ingles": ("ingles-markets.com",),
    "Giant": ("giantfood.com", "giantfoodstores.com"),
    "Food 4 Less": ("food4less.com",),
    "Cardenas Markets": ("cardenasmarkets.com",),
    "Northgate Market": ("northgatemarket.com",),
}

SEARCH_TIMEOUT_S = 40.0
PAGE_TIMEOUT_S = 10.0
PAGE_STEP_TIMEOUT_S = 5.0
MAX_PAGE_BYTES = 3_000_000
# The longest one store can take: no lookup starts with less time than this.
LOOKUP_WORST_S = SEARCH_TIMEOUT_S + 2 * (PAGE_TIMEOUT_S + PAGE_STEP_TIMEOUT_S)

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["store_number", "source_url", "address_on_page"],
    "properties": {
        "store_number": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
        "address_on_page": {"type": ["string", "null"]},
    },
}
_SYSTEM = (
    "You find the store number a retail chain gives one of its own stores. Search the "
    "web for the chain's store page for the exact street address you are given, on the "
    "chain's own website first. Answer only with what a page you opened says: "
    "store_number is the number the chain uses for that store (digits), source_url is "
    "the exact address of the page that shows it, and address_on_page is the street "
    "address, city, state and ZIP written on that page. Never answer from memory and "
    "never use a store at another address. When no page shows it, answer null for all."
)


class LookupUnavailable(Exception):
    """The search model cannot be called now (no key, or the spending cap)."""


@dataclass(frozen=True)
class Lookup:
    """What one store's lookup came to. ``result`` "" means the call failed:
    nothing was learned, so it is not remembered."""

    result: str = ""
    number: str = ""
    url: str = ""
    why: str = ""

    def as_memory(self, chain: str, spot: Spot) -> dict:
        """The JSON kept on the store's recaps."""
        out = {
            "result": self.result,
            "chain": chain,
            "address": spot.text,
            "at": timezone.now().isoformat(),
        }
        if self.result in (LOOKUP_FOUND, LOOKUP_SUGGESTED):
            out |= {"number": self.number, "url": self.url, "why": self.why}
        return out


def on_chain_site(chain: str, url: str) -> bool:
    """An https page on the chain's own domain."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if (
        parts.scheme != "https"
        or parts.username
        or parts.password
        or port not in (None, 443)
    ):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return any(
        host == site or host.endswith("." + site) for site in CHAIN_SITES.get(chain, ())
    )


def _question(chain: str, spot: Spot) -> str:
    """Everything the model is told: the chain and the store's address, from
    the house number (``Spot``) to the ZIP."""
    from recaps.recap_location import scrub

    town = " ".join(spot.city).title()
    tail = " ".join(x for x in (spot.state, spot.zip) if x)
    address = spot.text
    end = re.search(rf"\b{re.escape(spot.zip)}\b", address) if spot.zip else None
    if end:
        address = address[: end.end()]
    if spot.city and not re.search(rf"\b{re.escape(town)}\b", address, re.I):
        address = f"{address}, {town}"
    if tail and not re.search(rf"\b{re.escape(spot.zip or spot.state)}\b", address):
        address = f"{address}, {tail}"
    return f"Chain: {chain}\nStore address: {scrub(address)}"


def look_up(chain: str, spot: Spot, *, tenant_id: int | None = None) -> Lookup:
    """One paid web search, and at most one page opened to check it."""
    from utils.ai_telemetry import ai_telemetry_context
    from utils.ai_text import AiUnavailable, generate_web_search_json

    try:
        with ai_telemetry_context(feature="store_number_lookup", tenant_id=tenant_id):
            answer, cited = generate_web_search_json(
                _SYSTEM,
                _question(chain, spot),
                schema=_SCHEMA,
                max_tokens=800,
                timeout=SEARCH_TIMEOUT_S,
            )
    except AiUnavailable as exc:
        raise LookupUnavailable(str(exc)) from exc
    if not isinstance(answer, dict):
        return Lookup()
    return judge(chain, spot, answer, cited)


def judge(chain: str, spot: Spot, answer: dict, cited: list[str]) -> Lookup:
    """Decide what the model's answer is worth."""
    nothing = Lookup(LOOKUP_NOTHING)
    number = clean_number(answer.get("store_number"))
    url = str(answer.get("source_url") or "").strip()
    if not number or not url:
        return nothing
    claimed = Spot.of(str(answer.get("address_on_page") or ""))
    was_cited = _same_page(url) in {_same_page(c) for c in cited}
    site = (urlsplit(url).hostname or "").removeprefix("www.") if _is_web(url) else ""

    if on_chain_site(chain, url):
        page = fetch_page(chain, url)
        if page is None:
            why = f"Named on {site}, but Spark could not open the page to check it."
        else:
            verdict = check_page(page, spot, number)
            if verdict == VERIFIED:
                return Lookup(LOOKUP_FOUND, number, url)
            if verdict == WRONG:
                return nothing
            why = (
                f"{site} lists this address and this number, but not clearly together."
                if verdict == BOTH
                else f"Named on {site}, but the page Spark opened does not show it."
            )
    else:
        why = f"Named on {site}, which is not the chain's own website."
    # Weaker than the chain's own page: staff decide, and only when the
    # search really used that page and it is about this very address.
    if site and was_cited and claimed.same_as(spot):
        return Lookup(LOOKUP_SUGGESTED, number, url, why)
    return nothing


def _is_web(url: str) -> bool:
    try:
        return urlsplit(url).scheme in ("http", "https")
    except ValueError:
        return False


def _same_page(url: str) -> str:
    """A URL without what a search tool adds to it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = "&".join(
        q for q in parts.query.split("&") if q and not q.startswith("utm_")
    )
    host = (parts.hostname or "").removeprefix("www.")
    return f"{host}{parts.path.rstrip('/')}?{query}"


# ─── Opening the page ───────────────────────────────────────────────


def _fetcher():
    """The guarded fetcher brand websites are read with: it refuses private
    and internal addresses, on every redirect too, and stops at the caps."""
    from product_knowledge.fetch import Fetcher

    return Fetcher(timeout=PAGE_STEP_TIMEOUT_S, max_seconds=PAGE_TIMEOUT_S)


def fetch_page(chain: str, url: str) -> str | None:
    """The page's HTML, or None when it cannot be read. Only https pages on
    the chain's own website are opened, redirects included, and only where its
    robots.txt lets Spark read them."""
    from product_knowledge.crawler import ROBOTS_AGENT, _robots, site_host

    def on_site(target: str) -> bool:
        return on_chain_site(chain, target)

    if not on_site(url):
        return None
    site = f"https://{urlsplit(url).hostname}"
    with _fetcher() as fetcher:
        rules, _why = _robots(fetcher, site, site_host(site), allow_url=on_site)
        if rules is None or not rules.can_fetch(ROBOTS_AGENT, url):
            return None
        page = fetcher.get(url, max_bytes=MAX_PAGE_BYTES, allow_url=on_site)
    # A page cut off at the cap may leave out the other stores on it.
    if not page.ok or page.truncated or "html" not in page.content_type.lower():
        return None
    return page.data.decode("utf-8", "replace")


# ─── Checking the page ──────────────────────────────────────────────

VERIFIED = "verified"  # this address and this number, together
BOTH = "both"  # both are on the page, with other stores or numbers too
ABSENT = "absent"  # the page shows no store address Spark can read
WRONG = "wrong"  # another number at this address, or only other addresses

_JSON_SCRIPT_RE = re.compile(
    r"<script[^>]*type=[\"']application/(?:ld\+)?json[^>]*>(.*?)</script>", re.I | re.S
)
_NUMBER_KEYS = {"branchcode", "storenumber", "storeno", "storenbr", "storenum"}
_STREET_KEYS = (
    "streetaddress",
    "addressline1",
    "addresslineone",
    "address1",
    "line1",
    "street",
)
_CITY_KEYS = ("addresslocality", "city", "town")
_STATE_KEYS = ("addressregion", "state", "statecode", "stateorprovincecode")
_ZIP_KEYS = ("postalcode", "zip", "zipcode", "postal")
_PAGE_NUMBER_RE = re.compile(
    r"\bstore\s*(?:number|num|no\.?|id)?\s*[:#]?\s*#?\s*0*(\d{2,6})\b|#\s*0*(\d{2,6})\b",
    re.I,
)
_PAGE_STREET_RE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Za-z0-9.'-]+\s+){1,6}?"
    r"(?:street|st|avenue|ave|road|rd|highway|hwy|parkway|pkwy|boulevard|blvd|drive|dr|lane|ln|"
    r"way|trail|trl|court|ct|circle|cir|expressway|expy|freeway|fwy|plaza|plz|place|pl|loop|"
    r"square|sq|pike|terrace|ter|crossing|xing)\b\.?(?:\s+(?:[NSEW]{1,2})\b)?",
    re.I,
)


def check_page(page: str, spot: Spot, number: str) -> str:
    """Whether the page itself shows ``number`` for the store at ``spot``."""
    stores = _stores_in_data(page)
    here = [numbers for where, numbers in stores if where.same_as(spot)]
    said = {n for numbers in here for n in numbers}
    if said:
        return VERIFIED if said == {number} else BOTH if number in said else WRONG

    text = _visible_text(page)
    numbers = {(a or b).lstrip("0") for a, b in _PAGE_NUMBER_RE.findall(text)}
    addresses = _addresses_in(text)
    ours = [where for where in addresses if where.same_as(spot)]
    if here or ours:
        if number not in numbers:
            return WRONG if numbers else ABSENT
        others = [
            w for w in (*addresses, *(w for w, _n in stores)) if not w.same_as(spot)
        ]
        # "Our store 1234 Main St": in plain text a number that is also the
        # house number proves nothing.
        is_house = spot.key is not None and number == spot.key.number
        return VERIFIED if numbers == {number} and not others and not is_house else BOTH
    return WRONG if addresses or stores else ABSENT


def _visible_text(page: str) -> str:
    text = re.sub(
        r"<(script|style|noscript|template)\b.*?</\1\s*>", " ", page, flags=re.I | re.S
    )
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(
        r"<(?:br|/p|/div|/li|/h\d|/span|/address)\b[^>]*>", ", ", text, flags=re.I
    )
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"(?:\s*,\s*)+", ", ", text)


def _addresses_in(text: str) -> list[Spot]:
    """Every street address in the page's text that has its state and ZIP
    written right after it."""
    found: dict[tuple, Spot] = {}
    for match in _PAGE_STREET_RE.finditer(text):
        after = text[match.end() : match.end() + 90]
        zip_match = re.search(r"\b([A-Z]{2})\s*,?\s*(\d{5})\b", after)
        if zip_match is None:
            continue
        where = Spot.of(match.group(0) + after[: zip_match.end()])
        if where.key is None:
            continue
        found.setdefault((where.key.number, where.key.name, where.zip), where)
    return list(found.values())


def _stores_in_data(page: str) -> list[tuple[Spot, set[str]]]:
    """``(address, store numbers)`` of every store in the page's own data
    (schema.org and the page state). A number counts only under a key that
    says it is the store's number."""
    out: list[tuple[Spot, set[str]]] = []
    for block in _JSON_SCRIPT_RE.findall(page):
        try:
            data = json.loads(html.unescape(block) if "&quot;" in block else block)
        except ValueError:
            continue
        stack, seen = [data], 0
        while stack and seen < 200_000:
            seen += 1
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
            flat = {
                re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in node.items()
            }
            where = _place_in(flat.get("address")) or _place_in(node)
            if where is None:
                continue
            numbers = {clean_number(v) for k, v in flat.items() if k in _NUMBER_KEYS}
            out.append((where, numbers - {""}))
    return out


def _place_in(node) -> Spot | None:
    if isinstance(node, list):
        node = node[0] if node else None
    if isinstance(node, str):
        where = Spot.of(html.unescape(node))
        return where if where.key is not None else None
    if not isinstance(node, dict):
        return None
    flat = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in node.items()}

    def first(keys) -> str:
        return next(
            (str(flat[k]).strip() for k in keys if isinstance(flat.get(k), (str, int))),
            "",
        )

    street = first(_STREET_KEYS)
    if not street:
        return None
    city, state, code = first(_CITY_KEYS), first(_STATE_KEYS), first(_ZIP_KEYS)[:5]
    where = Spot.of(html.unescape(f"{street}, {city}, {state} {code}"))
    return where if where.key is not None else None
