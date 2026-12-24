"""Read the total off receipt photos so it can be checked against the spend
an ambassador typed into the recap.

The existing review check only notices spend with NO receipt photo. It
cannot tell a $300 entry apart from $138 of receipts. This module reads each
receipt image once, stores what it found (``ReceiptReading``), and the
review check compares the sum to the entered spend.

Design notes:

* Reading is a background job (``read_recap_receipts``), never done inline
  in a page load — each image is a network call to the vision model.
* One reading per file, forever: a receipt photo does not change. A file
  that could not be read is stored as ``unreadable`` so it is not retried
  on every run (and so the check can say "couldn't read 1 of 3").
* The model is asked ONLY for the printed total, merchant and date. Card
  numbers and people are explicitly out of scope and nothing else about the
  image is stored.
* Fails closed on doubt: when the model is not confident of the total it is
  recorded as unreadable rather than guessed. A wrong "read" total would
  raise a false flag against an ambassador.

Same vision path as ``recaps.photo_check`` (``utils.ai_text``); without an
API key every file is simply left unread.

Reader v3 (Nov 2026) reads the whole ticket in the same single call: store
number and address, ticket / register / time, every line item, subtotal,
fees, tax, and the card's last four digits when printed (never more). It
checks the arithmetic (items + fees + tax == total within 2 cents) and
stores three duplicate keys so ``recaps.receipt_flags`` can spot the same
ticket on two recaps, even when the store header was edited. A daily cap
(``RECEIPT_READER_DAILY_MAX_READS``) bounds the cost.
"""

from __future__ import annotations

import gc
import hashlib
import logging
import re
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone

from utils.ai_text import AiUnavailable, generate_vision_json

logger = logging.getLogger(__name__)

RECEIPT_CATEGORY_RE = re.compile(
    r"receipt|product\s*spend|expense|reimburs", re.IGNORECASE
)
_IMAGE_RE = re.compile(r"\.(jpe?g|png|webp|gif|heic|heif)$", re.IGNORECASE)

# Bumped when the reader starts capturing more. Rows written by an older
# reader can be re-read once (``reread_older``) to fill the new fields.
READER_VERSION = 3

# A photo whose download or model call failed is tried this many times.
MAX_ATTEMPTS = 3
# A run stops after this many model failures in a row, like photo tagging.
MAX_CONSECUTIVE_FAILURES = 3
# Failures that say nothing about the photo (see ``AiUnavailable.kind``): no
# credits, OpenAI is down, Spark's own daily limit, or a key or model OpenAI
# does not accept. The photo stays in line and keeps its tries. Shelf photos
# use this too.
WAIT_KINDS = ("quota", "outage", "cap", "access")
# What a read that got no usable answer is saved with.
ERROR_NO_ANSWER = "The model returned nothing usable"
ERROR_NO_ANSWER_MULTI = "Multi-page receipt model returned nothing usable"
ERROR_READING_FAILED = "Reading failed"
# Not a used-up try: the receipt went to the back of the line.
ERROR_NOT_IN_TIME = "The AI service did not answer in time. Spark will try again."
# Model calls per UTC day, across all tenants, unless settings say otherwise.
DEFAULT_DAILY_MAX_READS = 300
# Receipts are long and the print is small: read them larger than the PDF
# downscale default.
READ_MAX_DIM = 1800
# Lines + fees + tax may differ from the printed total by this much.
ARITHMETIC_TOLERANCE = Decimal("0.02")

RECEIPT_SYSTEM = (
    "You read retail purchase receipts and card-activity screenshots (a "
    "banking or card app listing charges). Report only what is printed in the "
    "image. If it shows more than one paper receipt, read the one most fully "
    "in frame. Never report card or account numbers, or anything about people. "
    "If you cannot clearly read the amounts, say so."
)
RECEIPT_USER = (
    "Read this image. Give the final total paid (after tax), the store name, "
    "the store number if one is printed (for example 614 from 'H-E-B #614' or "
    "'STORE 614'; never a register, transaction or phone number), and the "
    "purchase date if printed. List every money line separately in `lines`: "
    "a paper receipt is usually one charge; a refund or return receipt is a "
    "refund; a card-activity screenshot lists each charge or refund shown. "
    "If this is neither a receipt nor card activity, or the amounts are not "
    "legible, set isReceipt or totalLegible to false."
)
_RECEIPT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "isReceipt", "totalLegible", "total", "merchant", "storeNumber", "date", "lines",
    ],
    "properties": {
        # True for a receipt OR a card-activity screenshot.
        "isReceipt": {"type": "boolean"},
        "totalLegible": {"type": "boolean"},
        # Final amount paid as a plain decimal string, e.g. "38.11".
        "total": {"type": "string"},
        "merchant": {"type": "string"},
        # Digits only, "" when no store number is printed.
        "storeNumber": {"type": "string"},
        # ISO date if printed, else "".
        "date": {"type": "string"},
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["amount", "kind"],
                "properties": {
                    "amount": {"type": "string"},
                    "kind": {"type": "string", "enum": ["charge", "refund"]},
                },
            },
        },
    },
}

RECEIPT_SYSTEM_V3 = (
    "You read retail purchase receipts and card-activity screenshots (a "
    "banking or card app listing charges) for a field-marketing agency that "
    "checks its own expense receipts. Report only what is printed in the "
    "image; use an empty string for anything not printed or not legible. If "
    "the image shows more than one paper receipt, read the one most fully in "
    "frame, and count every separate paper receipt you can see in "
    "receiptCount. Never report a full card or account number: only the last four "
    "digits of a card when they are printed. Never report cashier names or "
    "anything else about people. If you cannot clearly read the amounts, say so."
)
RECEIPT_USER_V3 = (
    "Read this image. Give the final total paid (after tax): the balance "
    "or amount charged (for example BALANCE, AMOUNT DUE, or the card / cash "
    "tender line), never a savings, coupon or rewards figure such as TOTAL "
    "SAVINGS, TOTAL COUPONS or Annual Card Savings. Give the store name, "
    "the store number if one is printed (for example 614 from 'H-E-B #614', "
    "'Store: 903' or '903-Total Wine'; never a register, ticket or phone "
    "number), the store's street address, city and 2-letter state if "
    "printed, the ticket / transaction / receipt number, the register "
    "number, the purchase date (YYYY-MM-DD; a two-digit year such as "
    "11/24/26 means 2026) and time (24-hour HH:MM).\n"
    "List every purchased item in `items` with its name as printed, "
    "quantity, unit price and line amount. Include a discount or coupon line "
    "(as a negative amount) only when it is subtracted from the item price "
    "above it to reach the subtotal/total (such as a coupon or instant rebate "
    "printed with a minus sign like '-1.00' or '3.00-'); omit informational "
    "savings or loyalty callouts whose discount is already built into the "
    "item's printed price (such as 'SOOPER SAVINGS 0.29', 'KROGER SAVINGS "
    "0.29', 'MEMBER SAVINGS', 'YOU SAVED' or 'REG 2.99' printed without a "
    "minus sign under a sale-priced item). Put bag fees, bottle deposits, CRV and similar fees "
    "in `fees` (their sum), not in items. Give the printed subtotal and "
    "sales tax. Set isBrandProduct on an item when it is one of the brand's "
    "products listed below. Give cardLast4 only if exactly four card digits "
    "are printed. List every money line separately in `lines`: a paper "
    "receipt is usually one charge; a refund or return receipt is a refund; "
    "a card-activity screenshot lists each charge or refund shown. Set "
    "totalLegible false when the total is cut off or not in this photo (for "
    "example the top half of a long receipt). Give your confidence from 0 to "
    "1 that the total, store number and ticket number are read correctly. "
    "If this is neither a receipt nor card activity, set isReceipt false. "
    "Set receiptCount to how many separate paper receipts appear in the "
    "photo, even partly (1 for a single receipt or a card-activity "
    "screenshot)."
)
_STR = {"type": "string"}
_RECEIPT_SCHEMA_V3 = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "isReceipt", "totalLegible", "total", "merchant", "storeNumber", "date",
        "lines", "address", "city", "state", "ticketNumber", "register", "time",
        "items", "subtotal", "fees", "tax", "cardLast4", "confidence",
        "receiptCount",
    ],
    "properties": {
        **_RECEIPT_SCHEMA["properties"],
        "address": _STR,
        "city": _STR,
        "state": _STR,
        "ticketNumber": _STR,
        "register": _STR,
        "time": _STR,
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "qty", "unitPrice", "amount", "isBrandProduct"],
                "properties": {
                    "name": _STR,
                    "qty": _STR,
                    "unitPrice": _STR,
                    "amount": _STR,
                    "isBrandProduct": {"type": "boolean"},
                },
            },
        },
        "subtotal": _STR,
        "fees": _STR,
        "tax": _STR,
        "cardLast4": _STR,
        "confidence": {"type": "number"},
        "receiptCount": {"type": "integer"},
    },
}

# A single field-marketing supply run above this is far more likely a
# misread (a barcode, a phone number) than a real purchase.
MAX_PLAUSIBLE_TOTAL = Decimal("5000")
_CENT = Decimal("0.01")


def parse_total(raw) -> Decimal | None:
    """A printed total → Decimal, or None when it is not a plausible amount."""
    text = str(raw if raw is not None else "").replace(",", "").replace("$", "").strip()
    if text.startswith("-"):
        text = text[1:].strip()
    if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", text):
        return None
    try:
        value = Decimal(text).quantize(_CENT)
    except InvalidOperation:
        return None
    if value <= 0 or value > MAX_PLAUSIBLE_TOTAL:
        return None
    return value


def parse_store_number(raw) -> str:
    """'#614' / '0614' / 'Store 614' → '614'; anything else → ''."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits or len(digits) > 5:
        return ""
    return digits.lstrip("0") or ""


def parse_lines(raw) -> list[Decimal] | None:
    """Model ``lines`` → signed amounts (refunds negative). ``None`` when any
    line is not a plausible amount, so a half-read screenshot is not trusted."""
    if not isinstance(raw, list):
        return None
    out: list[Decimal] = []
    for line in raw:
        if not isinstance(line, dict):
            return None
        amount = parse_total(line.get("amount"))
        if amount is None:
            return None
        out.append(-amount if line.get("kind") == "refund" else amount)
    return out


def interpret_reading(parsed: dict | None) -> dict:
    """Model output → ``{"status", "total", "merchant", "receipt_date",
    "store_number", "charges"}``.

    ``charges`` are signed decimal strings (refunds negative) whose sum is
    ``total``. When the listed lines do not add up to the printed total the
    lines are dropped and the total stands as one charge — the total is the
    figure printed most prominently, so it is the one trusted. Anything
    short of a confident, plausible total is ``unreadable``."""
    unreadable = {
        "status": "unreadable", "total": None, "merchant": "", "receipt_date": "",
        "store_number": "", "charges": [],
    }
    if not isinstance(parsed, dict):
        return unreadable
    if parsed.get("isReceipt") is not True or parsed.get("totalLegible") is not True:
        return unreadable
    lines = parse_lines(parsed.get("lines")) or []
    printed = parse_total(parsed.get("total"))
    net = sum(lines, Decimal("0")).quantize(_CENT) if lines else None
    if printed is not None and net is not None and abs(net) != printed:
        lines, net = [], None  # lines disagree with the total: trust the total
    if printed is None and net is None:
        return unreadable
    if net is not None:
        total = net  # signed: a refund-only receipt nets negative
    else:
        raw_total = str(parsed.get("total") or "").strip()
        total = -printed if raw_total.startswith("-") else printed
        lines = [total]
    if total == 0 and not lines:
        return unreadable
    date_text = str(parsed.get("date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
        date_text = ""
    return {
        "status": "read",
        "total": total,
        "merchant": str(parsed.get("merchant") or "").strip()[:120],
        "receipt_date": date_text,
        "store_number": parse_store_number(parsed.get("storeNumber")),
        "charges": [str(x) for x in lines],
    }


# ─── Reader v3: the whole ticket ─────────────────────────────────────

_SIGNED_MONEY_RE = re.compile(r"^\(?-?\$?\s*-?\d{1,5}(?:\.\d{1,2})?\)?-?$")
_CARD_RUN_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::\d{2})?\s*([ap]\.?m\.?)?$", re.IGNORECASE)
_STATE_RE = re.compile(r"^[A-Za-z]{2}$")

# Words in a brand's name that say nothing about the brand on a receipt line.
_GENERIC_BRAND_WORDS = frozenset(
    """
    the and of co company inc llc ltd corp brand brands drink drinks beverage
    beverages bev energy water waters soda sodas seltzer seltzers sparkling
    coffee tea teas juice juices beer beers brewing brewery wine wines winery
    spirits vodka whiskey tequila rum gin cider kombucha foods food snack
    snacks bar bars farms farm kitchen bakery bread organic natural original
    premium craft hard
    """.split()
)


def parse_signed_money(raw) -> Decimal | None:
    """"-1.50" / "(1.50)" / "1.50-" / "$3.49" → Decimal (sign kept); "" → None."""
    text = str(raw if raw is not None else "").replace(",", "").strip()
    if not text or not _SIGNED_MONEY_RE.fullmatch(text):
        return None
    negative = text.startswith("(") or "-" in text
    digits = re.sub(r"[^\d.]", "", text)
    try:
        value = Decimal(digits).quantize(_CENT)
    except InvalidOperation:
        return None
    if value > MAX_PLAUSIBLE_TOTAL:
        return None
    return -value if negative else value


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def scrub_card_numbers(value):
    """``value`` with any card-number-like digit run (13–19 digits passing
    the Luhn check) replaced by "[card]". Recurses through dicts and lists.
    A product barcode (12 digits) is left alone."""
    if isinstance(value, dict):
        return {k: scrub_card_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_card_numbers(v) for v in value]
    if isinstance(value, str):
        def _sub(match):
            digits = re.sub(r"\D", "", match.group(0))
            if 13 <= len(digits) <= 19 and _luhn_ok(digits):
                return "[card]"
            return match.group(0)

        return _CARD_RUN_RE.sub(_sub, value)
    return value


def parse_card_last4(raw) -> str:
    """Exactly four digits, else "" — a longer number is never kept."""
    text = re.sub(r"[\s*xX•.#-]", "", str(raw or ""))
    return text if re.fullmatch(r"\d{4}", text) else ""


def parse_time(raw) -> str:
    """"2:07 PM" / "14:07:39" → "14:07"; anything else → ""."""
    m = _TIME_RE.match(str(raw or "").strip())
    if not m:
        return ""
    hour, minute, ampm = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if ampm.startswith("p") and hour < 12:
        hour += 12
    elif ampm.startswith("a") and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


def normalize_ticket(raw) -> str:
    """Ticket / transaction number → upper-case letters and digits, leading
    zeros dropped. "" when it is too short or too long to be one."""
    text = re.sub(r"[^0-9A-Za-z]", "", str(raw or "")).upper().lstrip("0")
    return text if 3 <= len(text) <= 32 else ""


def _merchant_key(merchant: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (merchant or "").lower())[:24]


def _sha(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def receipt_keys(
    *, store_number: str, merchant: str, ticket: str, receipt_date: str, total
) -> dict:
    """The three duplicate keys for one reading (sha256 hex, "" when the
    reading lacks what the key needs).

    * ``fingerprint`` — store + ticket + date + total: the same receipt.
    * ``ticket_key`` — store + ticket + date: the same receipt photographed
      in two halves (one half may have no total).
    * ``loose_key`` — ticket + date + total, ignoring the store: catches a
      copy whose store header was edited.

    The store is the printed store number, or the merchant name when no
    number is printed.
    """
    ticket = normalize_ticket(ticket)
    store = parse_store_number(store_number) or (
        "m:" + _merchant_key(merchant) if _merchant_key(merchant) else ""
    )
    day = receipt_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", receipt_date or "") else ""
    amount = ""
    if total is not None:
        try:
            amount = str(abs(Decimal(str(total))).quantize(_CENT))
        except InvalidOperation:
            amount = ""
    keys = {"fingerprint": "", "ticket_key": "", "loose_key": ""}
    if not ticket or not day:
        return keys
    if store and amount:
        keys["fingerprint"] = _sha("fp", store, ticket, day, amount)
    if store:
        keys["ticket_key"] = _sha("tk", store, ticket, day)
    if amount:
        keys["loose_key"] = _sha("lk", ticket, day, amount)
    return keys


def brand_tokens(*names: str) -> set[str]:
    """Distinctive words of a brand's name ("Pivot Energy Drink" → {"pivot"}),
    for spotting the brand's own products on a receipt line."""
    out: set[str] = set()
    for name in names:
        for word in re.findall(r"[a-z0-9]+", (name or "").lower()):
            if len(word) >= 3 and word not in _GENERIC_BRAND_WORDS and not word.isdigit():
                out.add(word)
    return out


def is_brand_line(name: str, tokens: set[str], model_says: bool = False) -> bool:
    """A receipt line is the brand's product when it names a distinctive
    word of the brand, or the model matched it to the brand's product list."""
    words = set(re.findall(r"[a-z0-9]+", (name or "").lower()))
    return bool(words & tokens) or bool(model_says)


def check_arithmetic(
    items: list[Decimal], fees: Decimal | None, tax: Decimal | None,
    subtotal: Decimal | None, total: Decimal | None,
) -> tuple[bool | None, str]:
    """Do the printed numbers add up? ``(ok, note)``; ``ok`` is None when
    there is nothing to check, or when the photo plainly shows only part of
    the item lines (the printed subtotal is larger than the lines in view,
    and subtotal + tax still equals the total)."""
    if total is None or (not items and subtotal is None):
        return None, ""
    paid = abs(total)
    lines = sum(items, Decimal("0"))
    fee = fees or Decimal("0")
    tx = tax or Decimal("0")
    tol = ARITHMETIC_TOLERANCE
    if subtotal is not None:
        if min(abs(subtotal + fee + tx - paid), abs(subtotal + tx - paid)) > tol:
            return False, (
                f"Subtotal ${subtotal:,.2f} + fees ${fee:,.2f} + tax ${tx:,.2f} "
                f"does not equal the printed total ${paid:,.2f}"
            )
        if not items:
            return True, ""
        if min(abs(subtotal - lines), abs(subtotal - (lines + fee))) <= tol:
            return True, ""
        if lines < subtotal:
            return None, "Some item lines are not in this photo"
        return False, (
            f"Items add up to ${lines:,.2f}, more than the printed subtotal "
            f"${subtotal:,.2f}"
        )
    expected = (lines + fee + tx).quantize(_CENT)
    if abs(expected - paid) <= tol:
        return True, ""
    return False, (
        f"Items ${lines:,.2f} + fees ${fee:,.2f} + tax ${tx:,.2f} = "
        f"${expected:,.2f}, but the printed total is ${paid:,.2f} "
        f"(off by ${abs(paid - expected):,.2f})"
    )


def parse_receipt_count(parsed: dict | None) -> int:
    """How many separate paper receipts the model saw in the photo (≥ 1).

    Readings stored before the model was asked report nothing and count as 1."""
    if not isinstance(parsed, dict):
        return 1
    raw = parsed.get("receiptCount")
    if isinstance(raw, bool):
        return 1
    try:
        count = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, min(count, 20))


_INFORMATIONAL_SAVINGS_RE = re.compile(
    r"\b(?:"
    r"savings?|"
    r"you\s+save[ds]?|"
    r"total\s+save[ds]?|"
    r"reg(?:ular)?\s+price|"
    r"orig(?:inal)?\s+price|"
    r"member\s+(?:price|disc(?:ount)?)|"
    r"card\s+(?:price|disc(?:ount)?)|"
    r"loyalty\s*(?:disc(?:ount)?|card)?|"
    r"club\s+card|"
    r"price\s+plus|"
    r"vic\s+(?:card|special)|"
    r"mega\s+event|"
    r"bonus\s+(?:buy|card)"
    r")\b",
    re.IGNORECASE,
)
_DISCOUNT_CALLOUT_RE = re.compile(
    r"\b(?:"
    r"save[ds]?|discounts?|disc|coupons?|cpn|promo(?:tion)?s?|rebates?|"
    r"markdowns?|rewards?|m?perks"
    r")\b",
    re.IGNORECASE,
)


def _negate_item(item: dict, amount: Decimal) -> tuple[dict, Decimal]:
    neg = -abs(amount)
    unit = parse_signed_money(item.get("unitPrice"))
    neg_unit = str(-abs(unit)) if unit is not None and unit > 0 else item.get("unitPrice")
    return {**item, "amount": str(neg), "unitPrice": neg_unit}, neg


def reconcile_savings_items(
    items: list[dict],
    amounts: list[Decimal],
    fees: Decimal | None,
    tax: Decimal | None,
    subtotal: Decimal | None,
    total: Decimal | None,
) -> tuple[list[dict], list[Decimal], bool | None, str]:
    """Reconcile informational loyalty/savings callouts vs real discounts.

    Grocery chains print savings two ways:
      1. Net-priced item + informational callout (King Soopers ``SOOPER
         SAVINGS 0.29``, Kroger, Safeway, Publix): the item line above is
         ALREADY the discounted sale price, so counting the savings line
         again under-counts (or over-counts) the receipt by the exact savings
         sum.
      2. Gross-priced item + real subtracted discount (Costco ``INSTANT
         SAVINGS 3.50-``, manufacturer coupons): the discount line is
         genuinely subtracted to reach the subtotal/total.

    When all lines already satisfy :func:`check_arithmetic`, nothing is
    touched. Otherwise we test dropping informational savings callouts (or
    flipping unsigned real discounts) and accept a transform when it makes
    the receipt reconcile against the printed subtotal/total.
    """
    ok, note = check_arithmetic(amounts, fees, tax, subtotal, total)
    if ok is True or not items or (subtotal is None and total is None):
        return items, amounts, ok, note

    def _is_info(name: str) -> bool:
        return bool(_INFORMATIONAL_SAVINGS_RE.search(name or ""))

    def _is_disc(name: str) -> bool:
        return bool(
            _INFORMATIONAL_SAVINGS_RE.search(name or "")
            or _DISCOUNT_CALLOUT_RE.search(name or "")
        )

    candidates: list[tuple[list[dict], list[Decimal]]] = []

    # 1. Drop informational savings callouts (keeps real coupons like DIGITAL COUPON -1.00).
    no_info = [(it, amt) for it, amt in zip(items, amounts) if not _is_info(it["name"])]
    if 0 < len(no_info) < len(items):
        candidates.append(([p[0] for p in no_info], [p[1] for p in no_info]))

    # 2. Drop all savings / discount / coupon callout lines (for stores that
    #    label already-applied callouts "PROMO DISCOUNT 0.29" or "MEMBER COUPON").
    no_disc = [(it, amt) for it, amt in zip(items, amounts) if not _is_disc(it["name"])]
    if 0 < len(no_disc) < len(items) and len(no_disc) != len(no_info):
        candidates.append(([p[0] for p in no_disc], [p[1] for p in no_disc]))

    # 3. Flip unsigned real discounts (printed without a minus sign under a
    #    gross-priced item and emitted as +X.XX by the model).
    pos_disc = [
        idx
        for idx, (it, amt) in enumerate(zip(items, amounts))
        if amt > 0 and (_is_info(it["name"]) or (_is_disc(it["name"]) and not it.get("isBrand")))
    ]
    if pos_disc:
        flipped = [
            _negate_item(it, amt) if idx in pos_disc else (it, amt)
            for idx, (it, amt) in enumerate(zip(items, amounts))
        ]
        candidates.append(([p[0] for p in flipped], [p[1] for p in flipped]))

    # 4. Drop informational savings AND flip positive coupon/discount lines.
    if 0 < len(no_info) < len(items):
        mixed_pos = [
            idx
            for idx, (it, amt) in enumerate(no_info)
            if amt > 0 and _is_disc(it["name"]) and not it.get("isBrand")
        ]
        if mixed_pos:
            mixed = [
                _negate_item(it, amt) if idx in mixed_pos else (it, amt)
                for idx, (it, amt) in enumerate(no_info)
            ]
            candidates.append(([p[0] for p in mixed], [p[1] for p in mixed]))

    for cand_items, cand_amounts in candidates:
        c_ok, c_note = check_arithmetic(cand_amounts, fees, tax, subtotal, total)
        if c_ok is True:
            return cand_items, cand_amounts, c_ok, c_note

    # 5. Near-exact fallback: if informational savings lines clearly caused the
    #    bulk of the discrepancy alongside a minor fee/rounding gap (<= $0.50),
    #    still strip the duplicate savings callouts.
    if 0 < len(no_info) < len(items):
        target = (
            subtotal
            if subtotal is not None
            else (abs(total) - (fees or Decimal("0")) - (tax or Decimal("0")))
        )
        cand_a_items = [p[0] for p in no_info]
        cand_a_amounts = [p[1] for p in no_info]
        err_with = abs(sum(amounts, Decimal("0")) - target)
        err_without = abs(sum(cand_a_amounts, Decimal("0")) - target)
        savings_mag = abs(
            sum(
                (amt for it, amt in zip(items, amounts) if _is_info(it["name"])),
                Decimal("0"),
            )
        )
        if (
            savings_mag >= Decimal("0.10")
            and err_without <= Decimal("0.50")
            and (err_with - err_without) >= (savings_mag * Decimal("0.8")).quantize(_CENT)
        ):
            c_ok, c_note = check_arithmetic(cand_a_amounts, fees, tax, subtotal, total)
            return cand_a_items, cand_a_amounts, c_ok, c_note

    return items, amounts, ok, note


def interpret_detail(parsed: dict | None, tokens: set[str] | None = None) -> dict:
    """Model output → the v3 fields (address, ticket, items, fees, tax,
    card last four, confidence, arithmetic, duplicate keys). Pure."""
    tokens = tokens or set()
    empty = {
        "address": "", "city": "", "state_code": "", "ticket_number": "",
        "register": "", "purchase_time": "", "line_items": [], "subtotal": None,
        "fees": None, "tax": None, "card_last4": "", "confidence": None,
        "arithmetic_ok": None, "arithmetic_note": "",
        "fingerprint": "", "ticket_key": "", "loose_key": "", "receipt_count": 1,
    }
    if not isinstance(parsed, dict) or parsed.get("isReceipt") is not True:
        return empty
    items: list[dict] = []
    amounts: list[Decimal] = []
    items_ok = True
    for raw in parsed.get("items") or []:
        if not isinstance(raw, dict):
            continue
        amount = parse_signed_money(raw.get("amount"))
        name = str(raw.get("name") or "").strip()[:120]
        if amount is None:
            items_ok = False
            continue
        unit = parse_signed_money(raw.get("unitPrice"))
        qty_text = str(raw.get("qty") or "").strip()
        try:
            qty = float(qty_text) if qty_text else None
        except ValueError:
            qty = None
        amounts.append(amount)
        items.append(
            {
                "name": name,
                "qty": qty,
                "unitPrice": str(unit) if unit is not None else None,
                "amount": str(amount),
                "isBrand": is_brand_line(name, tokens, raw.get("isBrandProduct") is True),
            }
        )
    fees = parse_signed_money(parsed.get("fees"))
    tax = parse_signed_money(parsed.get("tax"))
    subtotal = parse_signed_money(parsed.get("subtotal"))
    total = parse_total(parsed.get("total")) if parsed.get("totalLegible") is True else None
    if items_ok:
        items, amounts, ok, note = reconcile_savings_items(
            items, amounts, fees, tax, subtotal, total
        )
    else:
        ok, note = False, "Some item amounts could not be read"
    try:
        confidence = float(parsed.get("confidence"))
        confidence = max(0.0, min(1.0, confidence))
    except (TypeError, ValueError):
        confidence = None
    if ok is False:
        confidence = min(confidence if confidence is not None else 1.0, 0.4)
    if total is None and parsed.get("totalLegible") is not True:
        note = note or "No total in this photo"
    state = str(parsed.get("state") or "").strip().upper()
    date_text = str(parsed.get("date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
        date_text = ""
    store_number = parse_store_number(parsed.get("storeNumber"))
    merchant = str(parsed.get("merchant") or "").strip()[:120]
    ticket = normalize_ticket(parsed.get("ticketNumber"))
    keys = receipt_keys(
        store_number=store_number, merchant=merchant, ticket=ticket,
        receipt_date=date_text, total=total,
    )
    return {
        # Also for a photo with no legible total (the top half of a long
        # receipt), so the halves can be matched by store and ticket.
        "merchant": merchant,
        "store_number": store_number,
        "receipt_date": date_text,
        "address": str(parsed.get("address") or "").strip()[:200],
        "city": str(parsed.get("city") or "").strip()[:80],
        "state_code": state if _STATE_RE.fullmatch(state) else "",
        "ticket_number": ticket,
        "register": re.sub(r"[^0-9A-Za-z]", "", str(parsed.get("register") or ""))[:16],
        "purchase_time": parse_time(parsed.get("time")),
        "line_items": items,
        "subtotal": subtotal,
        "fees": fees,
        "tax": tax,
        "card_last4": parse_card_last4(parsed.get("cardLast4")),
        "confidence": confidence,
        "arithmetic_ok": ok,
        "arithmetic_note": note[:200],
        "receipt_count": parse_receipt_count(parsed),
        **keys,
    }


def image_dhash(image_bytes: bytes) -> str:
    """64-bit difference hash of an image, "" when it cannot be decoded."""
    if not image_bytes:
        return ""
    try:
        from io import BytesIO

        from PIL import Image

        from recaps.photo_picks import difference_hash

        with Image.open(BytesIO(image_bytes)) as im:
            return difference_hash(im)
    except Exception:  # noqa: BLE001
        return ""


def read_receipt_image(
    image_bytes: bytes,
    content_type: str = "image/jpeg",
    *,
    brand_hint: str = "",
    tokens: set[str] | None = None,
) -> dict:
    """One receipt image → interpreted reading (v2 keys + v3 detail + the
    model's raw answer and usage). Never raises except :class:`AiUnavailable`
    (no API key). A model call that came back with nothing is ``failed``."""
    if not image_bytes:
        return {**interpret_reading(None), **interpret_detail(None), "raw": {}}
    user = RECEIPT_USER_V3
    if brand_hint:
        user += "\nThe brand and its products: " + brand_hint[:600]
    meta: dict = {}
    try:
        parsed = generate_vision_json(
            RECEIPT_SYSTEM_V3,
            user,
            image_bytes=image_bytes,
            content_type=content_type,
            schema=_RECEIPT_SCHEMA_V3,
            max_tokens=1200,
            meta=meta,
            small=bool(getattr(settings, "RECEIPT_READER_USE_SMALL_MODEL", False)),
            detail="high",
            service_tier="flex",
        )
    except AiUnavailable:
        raise
    except Exception:  # noqa: BLE001
        parsed = None
    usage = {
        "model": meta.get("model") or "",
        "input_tokens": meta.get("input_tokens"),
        "output_tokens": meta.get("output_tokens"),
    }
    if parsed is None:
        return {
            **interpret_reading(None), **interpret_detail(None), **usage,
            "status": "failed", "raw": {}, "error": ERROR_NO_ANSWER,
        }
    reading = {**interpret_reading(parsed), **interpret_detail(parsed, tokens), **usage}
    if parsed.get("isReceipt") is not True:
        reading["status"] = "not_a_receipt"
    reading["raw"] = scrub_card_numbers(parsed)
    return reading


def read_receipt_images_multi(
    images: list[tuple[bytes, str]],
    *,
    brand_hint: str = "",
    tokens: set[str] | None = None,
) -> dict:
    """Reconcile a multi-photo / multi-page receipt (2-4 images) in ONE
    OpenAI Responses multi-image call so split subtotals and line items do
    not get double-counted or dropped."""
    from utils.ai_text import generate_multi_vision_json

    valid = [(b, ct or "image/jpeg") for b, ct in images if b][:4]
    if not valid:
        return {**interpret_reading(None), **interpret_detail(None), "raw": {}}
    if len(valid) == 1:
        return read_receipt_image(valid[0][0], valid[0][1], brand_hint=brand_hint, tokens=tokens)
    user = (
        RECEIPT_USER_V3
        + "\nThese images are multiple shots/pages of the SAME purchase receipt. "
        "Combine line items without double-counting overlapping lines and return one reconciled total."
    )
    if brand_hint:
        user += "\nThe brand and its products: " + brand_hint[:600]
    try:
        parsed = generate_multi_vision_json(
            RECEIPT_SYSTEM_V3,
            user,
            images=valid,
            schema=_RECEIPT_SCHEMA_V3,
            max_tokens=1600,
            small=bool(getattr(settings, "RECEIPT_READER_USE_SMALL_MODEL", False)),
            detail="high",
            service_tier="flex",
            max_images=4,
        )
    except AiUnavailable:
        raise
    except Exception:  # noqa: BLE001
        parsed = None
    if parsed is None:
        return {
            **interpret_reading(None),
            **interpret_detail(None),
            "status": "failed",
            "raw": {},
            "error": ERROR_NO_ANSWER_MULTI,
        }
    reading = {**interpret_reading(parsed), **interpret_detail(parsed, tokens)}
    if parsed.get("isReceipt") is not True:
        reading["status"] = "not_a_receipt"
    scrubbed = scrub_card_numbers(parsed)
    scrubbed["multi_image_count"] = len(valid)
    reading["raw"] = scrubbed
    return reading


def _receipt_file_q():
    from django.db.models import Q

    images = Q()
    for suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"):
        images |= Q(url__iendswith=suffix)
    return Q(file_recap_category__name__iregex=RECEIPT_CATEGORY_RE.pattern) & images


def _event_window_q(prefix: str, date_from: date | None, date_to: date | None):
    """Recaps whose EVENT date (else filing date) is in the range."""
    from django.db.models import Q

    if not date_from and not date_to:
        return Q()
    on_event = Q(**{f"{prefix}event__date__isnull": False})
    on_created = Q(**{f"{prefix}event__date__isnull": True})
    if date_from:
        on_event &= Q(**{f"{prefix}event__date__date__gte": date_from})
        on_created &= Q(**{f"{prefix}created_at__date__gte": date_from})
    if date_to:
        on_event &= Q(**{f"{prefix}event__date__date__lte": date_to})
        on_created &= Q(**{f"{prefix}created_at__date__lte": date_to})
    return on_event | on_created


def pending_receipt_files(
    *,
    tenant_id: int | None = None,
    since_days: int = 45,
    reread_older: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
    file_ids: list[int] | None = None,
):
    """Receipt-bucket image files on custom recaps that still need a read,
    newest first: no reading yet, queued (``pending``), or ``failed`` with
    tries left. Those that got no answer in time come last. ``reread_older``
    also includes files read by an older reader.
    A date range (event date) replaces ``since_days`` when given."""
    from django.db.models import Case, F, Q, When

    from recaps.models import CustomRecapFile, ReceiptReading

    if file_ids:
        # Named photos are read again whatever their status or date: the
        # caller is correcting a reading by hand.
        qs = CustomRecapFile.objects.filter(
            _receipt_file_q(), id__in=list(file_ids), custom_recap__isnull=False
        ).select_related("custom_recap")
        if tenant_id:
            qs = qs.filter(custom_recap__tenant_id=tenant_id)
        return qs.order_by("-id")

    unread = (
        Q(receipt_reading__isnull=True)
        | Q(receipt_reading__status=ReceiptReading.STATUS_PENDING)
        | Q(
            receipt_reading__status=ReceiptReading.STATUS_FAILED,
            receipt_reading__attempts__lt=MAX_ATTEMPTS,
        )
    )
    if reread_older:
        unread |= Q(receipt_reading__reader_version__lt=READER_VERSION) & ~Q(
            receipt_reading__status=ReceiptReading.STATUS_FAILED,
            receipt_reading__attempts__gte=MAX_ATTEMPTS,
        )
    qs = CustomRecapFile.objects.filter(
        unread, _receipt_file_q(), custom_recap__isnull=False
    ).select_related("custom_recap")
    if date_from or date_to:
        qs = qs.filter(_event_window_q("custom_recap__", date_from, date_to))
    else:
        qs = qs.filter(
            custom_recap__created_at__gte=timezone.now() - timedelta(days=since_days)
        )
    if tenant_id:
        qs = qs.filter(custom_recap__tenant_id=tenant_id)
    back_since = Case(
        When(receipt_reading__error=ERROR_NOT_IN_TIME, then=F("receipt_reading__read_at"))
    )
    return qs.order_by(back_since.asc(nulls_first=True), "-id")


def _file_summary(recap_file) -> dict:
    """One receipt photo and its current reading, for a dry run. No images,
    no people: ids, store, date and amounts only."""
    reading = getattr(recap_file, "receipt_reading", None)
    return {
        "fileId": recap_file.id,
        "recapId": recap_file.custom_recap_id,
        "tenantId": recap_file.custom_recap.tenant_id,
        "status": getattr(reading, "status", None),
        "merchant": getattr(reading, "merchant", ""),
        "receiptDate": getattr(reading, "receipt_date", ""),
        "total": str(reading.total) if reading is not None and reading.total is not None else None,
        "subtotal": str(reading.subtotal) if reading is not None and reading.subtotal is not None else None,
    }


def find_read_receipts(
    *,
    merchant: str,
    tenant_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 40,
) -> list[dict]:
    """Receipt photos already read whose store name contains ``merchant``,
    within an event-date window. Read-only: finds the file id to pass to
    ``file_ids`` when a reading needs correcting."""
    from recaps.models import CustomRecapFile

    qs = CustomRecapFile.objects.filter(
        _receipt_file_q(),
        custom_recap__isnull=False,
        receipt_reading__merchant__icontains=merchant,
    ).select_related("custom_recap", "receipt_reading")
    if date_from or date_to:
        qs = qs.filter(_event_window_q("custom_recap__", date_from, date_to))
    if tenant_id:
        qs = qs.filter(custom_recap__tenant_id=tenant_id)
    return [_file_summary(f) for f in qs.order_by("-id")[:limit]]


def daily_cap() -> int:
    try:
        return max(0, int(getattr(settings, "RECEIPT_READER_DAILY_MAX_READS", DEFAULT_DAILY_MAX_READS)))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_MAX_READS


def model_calls_today(now: datetime | None = None) -> int:
    from recaps.models import ReceiptReading

    now = now or timezone.now()
    start = datetime.combine(now.astimezone(dt_timezone.utc).date(), time.min, tzinfo=dt_timezone.utc)
    return ReceiptReading.objects.filter(model_called_at__gte=start).count()


def brand_hint_for_tenant(tenant_id: int | None) -> tuple[str, set[str]]:
    """``(hint text for the prompt, distinctive brand words)`` for a tenant:
    its name and up to 40 catalog product names."""
    if not tenant_id:
        return "", set()
    from events.models import Product
    from tenants.models import Tenant

    name = Tenant.objects.filter(id=tenant_id).values_list("name", flat=True).first() or ""
    products = list(
        Product.objects.filter(tenant_id=tenant_id, is_archived=False)
        .order_by("name")
        .values_list("name", flat=True)[:40]
    )
    hint = name
    if products:
        hint += " — products: " + "; ".join(p for p in products if p)
    return hint, brand_tokens(name)


def queue_recap_receipts(custom_recap_id: int) -> int:
    """Mark a recap's unread receipt photos ``pending`` so the background
    reader picks them up first. Cheap (no model call). Returns how many."""
    from recaps.models import CustomRecapFile, ReceiptReading

    files = CustomRecapFile.objects.filter(
        _receipt_file_q(), custom_recap_id=custom_recap_id, receipt_reading__isnull=True
    ).values_list("id", flat=True)
    made = 0
    for file_id in files:
        _row, created = ReceiptReading.objects.get_or_create(
            custom_recap_file_id=file_id,
            defaults={"status": ReceiptReading.STATUS_PENDING, "reader_version": READER_VERSION},
        )
        made += int(created)
    return made


_SAVED_FIELDS = (
    "address", "city", "state_code", "ticket_number", "register", "purchase_time",
    "line_items", "subtotal", "fees", "tax", "card_last4", "confidence",
    "arithmetic_ok", "arithmetic_note", "raw", "model", "input_tokens",
    "output_tokens", "fingerprint", "ticket_key", "loose_key",
)


def read_pending_receipts(
    *,
    tenant_id: int | None = None,
    since_days: int = 45,
    limit: int = 40,
    reread_older: bool = False,
    dry_run: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
    file_ids: list[int] | None = None,
) -> dict:
    """Read up to ``limit`` unread receipt images and store the results.

    ``file_ids`` reads exactly those receipt photos again, even ones already
    read (to correct a misread); the dry run then lists them with their
    current reading.

    Stops at the daily cap (``RECEIPT_READER_DAILY_MAX_READS`` model calls
    per UTC day), and after :data:`MAX_CONSECUTIVE_FAILURES` failures in a row
    (``stopped``). When OpenAI is down or out of credits a receipt keeps its
    tries for a later run, and is counted in ``kept_waiting``. One that got no
    answer in time is then tried after the others.
    Without ``file_ids`` this is a background catch-up job, so it pauses at
    the daily spending warning. ``dry_run`` reads nothing and reports what
    would be read.
    ``recap_ids`` lists the recaps whose receipts changed, for the flag
    checker."""
    from contextlib import nullcontext

    from PIL import Image as PilImage
    from PIL import UnidentifiedImageError

    from digest.cron_views import cron_advisory_lock
    from recaps.heic_conversion import display_blob_name, is_heic_blob
    from recaps.models import ReceiptReading
    from recaps.pdf import (
        MAX_DECODE_IMAGE_BYTES,
        ImageOversizedError,
        downscale_image_bytes,
    )
    from utils.ai_telemetry import ai_telemetry_context, watch_failures
    from utils.gcs import (
        BlobTooLargeError,
        download_blob_bytes,
    )
    from utils.stored_links import recap_file_key

    counts = {
        "read": 0, "unreadable": 0, "not_a_receipt": 0, "failed": 0,
        "skipped": 0, "errors": 0, "kept_waiting": 0,
    }
    lock_ctx = (
        nullcontext(True)
        if dry_run
        else cron_advisory_lock("read-recap-receipts")
    )
    with lock_ctx as acquired:
        if not acquired:
            return {
                **counts,
                "daily_cap": daily_cap(),
                "model_calls_today": 0,
                "capped": False,
                "dry_run": False,
                "recap_ids": [],
                "ai_unavailable": False,
                "locked": True,
                "skipped_reason": "locked",
            }
        pending = pending_receipt_files(
            tenant_id=tenant_id, since_days=since_days, reread_older=reread_older,
            date_from=date_from, date_to=date_to, file_ids=file_ids,
        )
        cap = daily_cap()
        used = model_calls_today()
        remaining = max(0, cap - used)
        report_extra = {
            "daily_cap": cap, "model_calls_today": used, "capped": False,
            "dry_run": dry_run, "recap_ids": [],
        }
        if dry_run:
            waiting = pending.count()
            out = {
                **counts, **report_extra, "ai_unavailable": False,
                "would_read": min(waiting, limit, remaining), "waiting": waiting,
            }
            if file_ids:
                out["files"] = [_file_summary(f) for f in pending[:limit]]
            return out
        budget = min(limit, remaining)
        if budget <= 0:
            return {**counts, **report_extra, "capped": True, "ai_unavailable": False}

        batch = list(pending[:budget])
        batch_file_ids = [rf.id for rf in batch if getattr(rf, "id", None) is not None]
        prior_by_file_id: dict[int, ReceiptReading] = (
            {
                r.custom_recap_file_id: r
                for r in ReceiptReading.objects.filter(
                    custom_recap_file_id__in=batch_file_ids
                ).only("id", "custom_recap_file_id", "attempts", "status")
            }
            if batch_file_ids
            else {}
        )

        hints: dict[int, tuple[str, set[str]]] = {}
        touched: set[int] = set()
        failures_in_a_row = 0
        worked = False
        stopped = ""
        for recap_file in batch:
            blob = recap_file_key(str(recap_file.url)) or ""
            if not blob or not _IMAGE_RE.search(blob):
                counts["skipped"] += 1
                continue
            tenant = recap_file.custom_recap.tenant_id
            if tenant not in hints:
                try:
                    hints[tenant] = brand_hint_for_tenant(tenant)
                except Exception:  # noqa: BLE001
                    hints[tenant] = ("", set())
            hint, tokens = hints[tenant]
            prior = prior_by_file_id.get(recap_file.id)
            attempts = (prior.attempts if prior else 0) + 1
            try:
                source = display_blob_name(blob) if is_heic_blob(blob) else blob
                try:
                    data = download_blob_bytes(
                        source, max_bytes=MAX_DECODE_IMAGE_BYTES
                    )
                except TypeError:
                    data = download_blob_bytes(source)
                if data and len(data) > MAX_DECODE_IMAGE_BYTES:
                    raise BlobTooLargeError(
                        f"Receipt blob {source} exceeds {MAX_DECODE_IMAGE_BYTES} byte cap"
                    )
                if not data:
                    counts["errors"] += 1
                    _save_failure(recap_file, attempts, "Photo could not be downloaded", called=False)
                    continue
                try:
                    data = downscale_image_bytes(
                        data, max_dim=READ_MAX_DIM, strict_limits=True
                    )
                except TypeError:
                    data = downscale_image_bytes(data, max_dim=READ_MAX_DIM) or data
                dhash = image_dhash(data)
                with (
                    ai_telemetry_context(tenant_id=tenant, catch_up=not file_ids),
                    watch_failures() as reasons,
                ):
                    reading = read_receipt_image(
                        data, "image/jpeg", brand_hint=hint, tokens=tokens
                    )
            except AiUnavailable:
                # No API key or spend cap hit: leave this file unread so a later
                # run picks it up once AI recovers.
                counts["skipped"] += 1
                _use_store_numbers(touched)
                return {**counts, **report_extra, "ai_unavailable": True,
                        "stopped": "ai_unavailable", "recap_ids": sorted(touched)}
            except (
                BlobTooLargeError,
                ImageOversizedError,
                UnidentifiedImageError,
                PilImage.DecompressionBombError,
            ) as exc:
                logger.warning(
                    "receipt photo unreadable/oversized for file %s: %s",
                    recap_file.id,
                    exc,
                )
                ReceiptReading.objects.update_or_create(
                    custom_recap_file=recap_file,
                    defaults={
                        "status": ReceiptReading.STATUS_UNREADABLE,
                        "attempts": attempts,
                        "error": str(exc)[:200],
                    },
                )
                counts["unreadable"] += 1
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("receipt read failed for file %s: %s", recap_file.id, exc)
                counts["errors"] += 1
                _save_failure(recap_file, attempts, ERROR_READING_FAILED, called=True)
                continue
            finally:
                gc.collect()
            status = reading.get("status") or "unreadable"
            wait = status == "failed" and bool(reasons) and reasons[-1] in WAIT_KINDS
            if status == "failed":
                failures_in_a_row += 1
                if failures_in_a_row >= MAX_CONSECUTIVE_FAILURES and (wait or not worked):
                    stopped = "failures"
            else:
                failures_in_a_row = 0
                worked = True
            if wait:
                counts["kept_waiting"] += 1
                if reasons[-1] == "outage" and _is_unread(prior):
                    ReceiptReading.objects.update_or_create(
                        custom_recap_file=recap_file,
                        defaults={"error": ERROR_NOT_IN_TIME},
                        create_defaults={
                            "status": ReceiptReading.STATUS_PENDING,
                            "reader_version": READER_VERSION,
                            "error": ERROR_NOT_IN_TIME,
                        },
                    )
                if stopped:
                    break
                continue
            defaults = {
                "status": status,
                "total": reading.get("total"),
                "merchant": reading.get("merchant", ""),
                "receipt_date": reading.get("receipt_date", ""),
                "store_number": reading.get("store_number", ""),
                "charges": reading.get("charges", []),
                "reader_version": READER_VERSION,
                "image_dhash": dhash,
                "attempts": attempts,
                "error": str(reading.get("error") or "")[:200],
                "model_called_at": timezone.now(),
            }
            for field in _SAVED_FIELDS:
                if field in reading:
                    defaults[field] = reading[field]
            if defaults.get("raw") is None:
                defaults["raw"] = {}
            reading_row, _ = ReceiptReading.objects.update_or_create(
                custom_recap_file=recap_file, defaults=defaults
            )
            counts[status if status in counts else "unreadable"] += 1
            touched.add(recap_file.custom_recap_id)
            # Success → auto-match; reread fail / drift → withdraw auto-links only.
            try:
                from pilot.finance import sync_auto_match_after_ocr

                sync_auto_match_after_ocr(reading_row)
            except Exception:  # noqa: BLE001 — OCR cron must not fail on finance heal
                logger.exception(
                    "auto-match sync for receipt reading %s failed", reading_row.id
                )
            try:
                from recaps.receipt_audit import (
                    stage_crew_purchase_adjustments_from_reading,
                )

                stage_crew_purchase_adjustments_from_reading(reading_row)
            except Exception:  # noqa: BLE001 — OCR cron must not fail on POS crew staging
                logger.exception(
                    "crew purchase staging for receipt reading %s failed", reading_row.id
                )
            if stopped:
                break
        _use_store_numbers(touched)
        report_extra["capped"] = budget < limit and pending.count() > 0
        if counts["kept_waiting"] and not worked and not stopped:
            stopped = "ai_unavailable"  # too few receipts to count as failing
        return {
            **counts,
            **report_extra,
            "ai_unavailable": counts["kept_waiting"] > 0,
            "stopped": stopped,
            "recap_ids": sorted(touched),
        }


def requeue_failed_receipts(*, apply: bool = False, since_days: int = 45) -> dict:
    """Put receipts back in line that used up their tries on failed AI calls.

    Until December 2026 an OpenAI outage or empty credits used up a receipt's
    tries, and the reason was not saved. So this covers every receipt whose
    last try got no usable answer, which can include a few photos that OpenAI
    really could not read. A photo that could not be downloaded is left out.

    Reads nothing itself: the hourly run picks them up within its own daily
    limits. Only recaps from the last ``since_days`` days count, because the
    hourly run looks no further back; older ones are only reported. Changes
    nothing unless ``apply`` is True. Safe to run twice."""
    from django.db.models import Count

    from recaps.models import ReceiptReading

    gave_up = ReceiptReading.objects.filter(
        status=ReceiptReading.STATUS_FAILED,
        attempts__gte=MAX_ATTEMPTS,
        error__in=(ERROR_NO_ANSWER, ERROR_NO_ANSWER_MULTI, ERROR_READING_FAILED),
        custom_recap_file__custom_recap__isnull=False,
    )
    since = timezone.now() - timedelta(days=since_days)
    recent = gave_up.filter(custom_recap_file__custom_recap__created_at__gte=since)
    by_brand = [
        {"brand": name, "count": count}
        for name, count in recent.values_list(
            "custom_recap_file__custom_recap__tenant__name"
        )
        .annotate(count=Count("id"))
        .order_by("-count", "custom_recap_file__custom_recap__tenant__name")
    ]
    report = {
        "dryRun": not apply,
        "sinceDays": since_days,
        "found": sum(row["count"] for row in by_brand),
        "tooOld": gave_up.filter(
            custom_recap_file__custom_recap__created_at__lt=since
        ).count(),
        "byBrand": by_brand,
        "requeued": 0,
    }
    if apply:
        report["requeued"] = ReceiptReading.objects.filter(
            id__in=list(recent.values_list("id", flat=True)),
            status=ReceiptReading.STATUS_FAILED,
        ).update(status=ReceiptReading.STATUS_PENDING, attempts=0, error="")
    return report


def reconcile_stored_readings(
    *,
    tenant_id: int | None = None,
    recap_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    dry_run: bool = False,
) -> dict:
    """Re-interpret stored ``ReceiptReading.raw`` payloads whose arithmetic was
    not ``True`` — zero vision API calls.

    Repairs historical readings where informational loyalty/savings lines
    (e.g. ``SOOPER SAVINGS``, ``KROGER SAVINGS``) were counted as extra negative
    items, updates ``line_items`` / ``arithmetic_ok`` / ``arithmetic_note`` /
    ``confidence``, removes parser-generated unreviewed ``receipt_math`` flags
    on repaired files, and returns touched ``recap_ids`` for flag evaluation.
    """
    from recaps.models import RecapFlag, ReceiptReading

    qs = (
        ReceiptReading.objects.filter(
            status=ReceiptReading.STATUS_READ,
            custom_recap_file__custom_recap__isnull=False,
        )
        .exclude(arithmetic_ok=True)
        .select_related("custom_recap_file", "custom_recap_file__custom_recap")
    )
    if recap_id:
        qs = qs.filter(custom_recap_file__custom_recap_id=recap_id)
    if tenant_id:
        qs = qs.filter(custom_recap_file__custom_recap__tenant_id=tenant_id)
    if date_from or date_to:
        qs = qs.filter(_event_window_q("custom_recap_file__custom_recap__", date_from, date_to))

    hints: dict[int, tuple[str, set[str]]] = {}
    scanned = 0
    updated = 0
    cleared_math_flags = 0
    touched: set[int] = set()
    samples: list[dict] = []

    for row in qs.order_by("-id")[:5000]:
        raw = row.raw
        if not isinstance(raw, dict) or raw.get("isReceipt") is not True or not raw.get("items"):
            continue
        scanned += 1
        recap = row.custom_recap_file.custom_recap
        tid = recap.tenant_id
        if tid not in hints:
            try:
                hints[tid] = brand_hint_for_tenant(tid)
            except Exception:  # noqa: BLE001
                hints[tid] = ("", set())
        _, tokens = hints[tid]
        detail = interpret_detail(raw, tokens)
        new_items = detail["line_items"]
        new_ok = detail["arithmetic_ok"]
        new_note = detail["arithmetic_note"]
        new_conf = detail["confidence"]
        if (
            new_items == (row.line_items or [])
            and new_ok == row.arithmetic_ok
            and new_note == (row.arithmetic_note or "")
            and new_conf == row.confidence
        ):
            continue

        updated += 1
        touched.add(recap.id)
        if len(samples) < 25:
            samples.append(
                {
                    "fileId": row.custom_recap_file_id,
                    "recapId": recap.id,
                    "merchant": row.merchant,
                    "ticket": row.ticket_number,
                    "beforeOk": row.arithmetic_ok,
                    "afterOk": new_ok,
                    "beforeLines": len(row.line_items or []),
                    "afterLines": len(new_items),
                }
            )
        if dry_run:
            continue

        row.line_items = new_items
        row.arithmetic_ok = new_ok
        row.arithmetic_note = new_note
        row.confidence = new_conf
        row.save(update_fields=["line_items", "arithmetic_ok", "arithmetic_note", "confidence"])

        if new_ok is True:
            deleted, _ = RecapFlag.objects.filter(
                custom_recap_id=recap.id,
                kind=RecapFlag.KIND_RECEIPT_MATH,
                dedupe_key=f"file:{row.custom_recap_file_id}",
                resolved_by__isnull=True,
            ).delete()
            cleared_math_flags += deleted

        try:
            from pilot.finance import sync_auto_match_after_ocr

            sync_auto_match_after_ocr(row)
        except Exception:  # noqa: BLE001
            logger.exception("auto-match sync for reconciled reading %s failed", row.id)
        try:
            from recaps.receipt_audit import (
                stage_crew_purchase_adjustments_from_reading,
            )

            stage_crew_purchase_adjustments_from_reading(row)
        except Exception:  # noqa: BLE001
            logger.exception(
                "crew purchase staging for reconciled reading %s failed", row.id
            )

    return {
        "scanned": scanned,
        "reconciled": updated,
        "cleared_math_flags": cleared_math_flags,
        "dry_run": dry_run,
        "recap_ids": sorted(touched),
        "samples": samples,
    }


def _use_store_numbers(recap_ids) -> None:
    """The receipts just read may give their recaps the store number they
    lack. Once per recap, after all of its receipts are read."""
    from recaps.store_numbers import fill_quietly

    for recap_id in sorted(filter(None, recap_ids)):
        fill_quietly(recap_id)


def _is_unread(reading) -> bool:
    """No reading yet, or only queued or failed: there is nothing to keep."""
    return reading is None or reading.status in (
        reading.STATUS_PENDING,
        reading.STATUS_FAILED,
    )


def _save_failure(recap_file, attempts: int, error: str, *, called: bool) -> None:
    from recaps.models import ReceiptReading

    defaults = {
        "status": ReceiptReading.STATUS_FAILED,
        "attempts": attempts,
        "error": error[:200],
        "reader_version": READER_VERSION,
    }
    if called:
        defaults["model_called_at"] = timezone.now()
    ReceiptReading.objects.update_or_create(custom_recap_file=recap_file, defaults=defaults)


# ─── Review check ───────────────────────────────────────────────────

# Entered spend may differ from the receipts by rounding or a small tip.
TOLERANCE_ABS = Decimal("1.00")
TOLERANCE_PCT = Decimal("0.05")


# What ``compare_spend_to_receipts`` needs of a stored reading.
SPEND_CHECK_FIELDS = ("status", "total", "store_number", "fingerprint", "ticket_key", "loose_key")


def _same_receipt(a: dict, b: dict) -> bool:
    """True for two photos of one receipt. A return has the keys of its
    purchase but another total. The loose key leaves the store out, so it
    counts only when one photo does not show the store number."""
    if a["total"] != b["total"]:
        return False
    if any(a.get(key) and a[key] == b.get(key) for key in ("fingerprint", "ticket_key")):
        return True
    return bool(a.get("loose_key")) and a["loose_key"] == b.get("loose_key") and not (
        a.get("store_number") and b.get("store_number")
    )


def compare_spend_to_receipts(
    entered: float | Decimal | None, readings: list[dict], receipt_files: int
) -> dict:
    """Pure comparison → ``{"status", "label", "detail"}``.

    ``readings`` are the stored rows for this recap's receipt files
    (``SPEND_CHECK_FIELDS``). Two photos of one receipt count once;
    ``receipt_files`` is how many receipt-bucket
    images the recap has. ``na`` whenever the comparison would be a guess:
    no spend entered, no receipt images, or not every receipt has been read.
    """
    label = "Receipts match spend"
    if entered is None or receipt_files <= 0:
        return {"status": "na", "label": label, "detail": ""}
    read = [r for r in readings if r.get("status") == "read" and r.get("total") is not None]
    unreadable = sum(1 for r in readings if r.get("status") == "unreadable")
    if len(readings) < receipt_files:
        return {"status": "na", "label": label, "detail": "Receipts not read yet"}
    photos, read = read, []
    for photo in photos:
        if not any(_same_receipt(photo, other) for other in read):
            read.append(photo)
    if not read:
        return {
            "status": "na",
            "label": label,
            "detail": f"Couldn't read {unreadable} receipt photo{'s' if unreadable != 1 else ''}",
        }
    entered_d = Decimal(str(entered)).quantize(Decimal("0.01"))
    total = sum((Decimal(str(r["total"])) for r in read), Decimal("0")).quantize(Decimal("0.01"))
    gap = entered_d - total
    allowed = max(TOLERANCE_ABS, (entered_d * TOLERANCE_PCT).quantize(Decimal("0.01")))
    note = f" ({unreadable} couldn't be read)" if unreadable else ""
    count = f"{len(read)} receipt{'s' if len(read) != 1 else ''}"
    if unreadable:
        # Some receipts are unread, so the receipts can only UNDER-count.
        # Entered spend above what was read proves nothing; only flag when
        # the receipts already exceed what was entered.
        if total - entered_d > allowed:
            return {
                "status": "flag",
                "label": f"Receipts total ${total:,.2f}, more than the ${entered_d:,.2f} entered",
                "detail": f"{count} read{note}",
            }
        return {"status": "na", "label": label, "detail": f"{count} read{note}"}
    if abs(gap) > allowed:
        direction = "more" if gap > 0 else "less"
        return {
            "status": "flag",
            "label": f"${entered_d:,.2f} entered, receipts total ${total:,.2f}",
            "detail": f"Entered is ${abs(gap):,.2f} {direction} than {count} read",
        }
    return {
        "status": "pass",
        "label": label,
        "detail": f"${entered_d:,.2f} entered, {count} total ${total:,.2f}",
    }


# ─── Overnight OpenAI Batch API (/v1/batches) helpers ────────────────


def build_receipt_batch_requests(
    items: list[dict],
    *,
    model: str | None = None,
    max_tokens: int = 1200,
) -> list[dict]:
    """Build ``/v1/chat/completions`` Batch API envelopes for receipt OCR.

    Each item must provide ``file_id`` and ``image_bytes`` (plus optional
    ``content_type`` and ``brand_hint``). Compatible with
    :func:`utils.batch_jobs.submit_overnight_json_batch` (job ``"receipt_reader"``).
    """
    import base64

    from utils.ai_text import (
        _completion_cap,
        _resolve_model_effort,
        _small_model,
        _supports_reasoning_effort,
    )

    use_small = bool(getattr(settings, "RECEIPT_READER_USE_SMALL_MODEL", False))
    chosen_model = (
        model
        or (
            _small_model()
            if use_small
            else (getattr(settings, "OPENAI_MODEL", "") or _small_model())
        )
    ).strip()
    effort = _resolve_model_effort(chosen_model, explicit_effort=None, small=use_small)
    requests_list: list[dict] = []
    for item in items or ():
        file_id = int(item["file_id"])
        image_bytes = item.get("image_bytes") or b""
        if not image_bytes:
            continue
        content_type = str(item.get("content_type") or "image/jpeg").strip() or "image/jpeg"
        brand_hint = str(item.get("brand_hint") or "").strip()
        user_text = RECEIPT_USER_V3
        if brand_hint:
            user_text += "\nThe brand and its products: " + brand_hint[:600]
        b64 = base64.b64encode(image_bytes).decode("ascii")
        body: dict = {
            "model": chosen_model,
            "messages": [
                {"role": "system", "content": RECEIPT_SYSTEM_V3},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_text},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{content_type};base64,{b64}",
                                "detail": "high",
                            },
                        },
                    ],
                },
            ],
            "max_completion_tokens": _completion_cap(max_tokens, effort=effort),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "receipt_reading_v3",
                    "strict": True,
                    "schema": _RECEIPT_SCHEMA_V3,
                },
            },
            "store": False,
        }
        if effort and _supports_reasoning_effort(chosen_model):
            body["reasoning_effort"] = effort
        requests_list.append(
            {
                "custom_id": f"receipt:{file_id}:v{READER_VERSION}",
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": body,
            }
        )
    return requests_list


def apply_receipt_batch_results(
    records: list[dict],
    *,
    tokens_by_file_id: dict[int, set[str]] | None = None,
    apply: bool = False,
) -> dict:
    """Interpret (and optionally persist) completed ``receipt_reader`` Batch outputs.

    ``records`` come from :func:`utils.batch_jobs.parse_overnight_json_batch_output`
    or :func:`utils.batch_jobs.collect_overnight_json_batch`.
    """
    from recaps.models import CustomRecapFile, ReceiptReading

    tokens_map = tokens_by_file_id or {}
    parsed_readings: list[dict] = []
    touched: set[int] = set()
    counts = {"read": 0, "unreadable": 0, "not_a_receipt": 0, "failed": 0, "skipped": 0}
    persisted = 0

    for rec in records or ():
        custom_id = str(rec.get("custom_id") or "")
        match = re.match(r"^receipt:(\d+)(?::v\d+)?$", custom_id)
        if not match:
            counts["skipped"] += 1
            continue
        file_id = int(match.group(1))
        if not rec.get("ok") or not isinstance(rec.get("parsed"), dict):
            counts["failed"] += 1
            parsed_readings.append(
                {
                    "file_id": file_id,
                    "status": "failed",
                    "error": str(rec.get("error") or "batch_error"),
                }
            )
            continue
        raw = rec["parsed"]
        usage = rec.get("usage") or {}
        reading = {
            **interpret_reading(raw),
            **interpret_detail(raw, tokens_map.get(file_id)),
            "file_id": file_id,
            "model": str(rec.get("model") or ""),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "raw": scrub_card_numbers(raw),
        }
        if raw.get("isReceipt") is not True:
            reading["status"] = "not_a_receipt"
        status = str(reading.get("status") or "unreadable")
        counts[status if status in counts else "unreadable"] += 1
        parsed_readings.append(reading)

        if apply:
            rf = CustomRecapFile.objects.filter(id=file_id).first()
            if rf is None:
                counts["skipped"] += 1
                continue
            defaults = {
                "status": status,
                "total": reading.get("total"),
                "merchant": reading.get("merchant", ""),
                "receipt_date": reading.get("receipt_date", ""),
                "store_number": reading.get("store_number", ""),
                "charges": reading.get("charges", []),
                "reader_version": READER_VERSION,
                "error": "",
                "model_called_at": timezone.now(),
            }
            for field in _SAVED_FIELDS:
                if field in reading:
                    defaults[field] = reading[field]
            ReceiptReading.objects.update_or_create(
                custom_recap_file=rf, defaults=defaults
            )
            persisted += 1
            touched.add(rf.custom_recap_id)

    _use_store_numbers(touched)
    return {
        **counts,
        "dry_run": not apply,
        "persisted": persisted,
        "readings": parsed_readings,
    }
