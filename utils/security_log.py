"""The activity log: who signed in, who took what, who changed what, and when.

One JSON line per event, written with :mod:`utils.private_log`. Google keeps the
lines that carry ``log = "spark.security"``.

What a line may hold is decided by ``_FIELDS`` below: record numbers, counts,
times, and short words that come from our own code. Everything else is dropped,
so text typed by a person has no way in. Links are written as a short one-way
code (:func:`ref`): the same link always gives the same code, and the code opens
nothing.

Nothing here raises, touches the database or calls the network, with one marked
exception (:func:`brand_numbers`, once per brand and process).

    begin(request) / end(token)   around a request (utils/security_log_http.py)
    note(**facts)                 let a view add who, which brand, how many rows
    note_brand(id)                the brand of a record this request opens
    note_brand_of(record, ...)    the same, from the record
    emit(event, **facts)          write one line now
    sign_in(way, ok, ...)         a sign-in that worked or did not
    @signs_in(way)                the same for a function with many ways out
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import decimal
import functools
import hashlib
import hmac
import ipaddress
import itertools
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from inspect import iscoroutinefunction
from typing import Any, TypeVar

from django.conf import settings

from utils import private_log

MARK = "spark.security"
VERSION = 1
MAX_LINE = 6000
MAX_IDS = 50
# How many keys and record numbers are read of one root field, and of a whole
# request: one value can be sent to hundreds of fields. Our largest form has
# about 70 keys.
MAX_PARTS = 200
MAX_REQUEST_PARTS = 1000
# No number of ours is this large. A longer one takes long to write out.
_TOO_LARGE = 10**18

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])

_context: ContextVar[dict | None] = ContextVar("activity_log_request", default=None)
# The GraphQL root field being answered: its name in the answer. One request can
# hold several, each with its own brand and row count.
_field: ContextVar[str | None] = ContextVar("activity_log_field", default=None)

# Written when a value does not look like what its field may hold.
HIDDEN = "[hidden]"

_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/<>+\-]{0,119}")
_ROUTE = re.compile(r"[\w.:/<>\-^$()\[\]?+*\\|]{0,200}")
_LONG_NUMBER = re.compile(r"(?:\d[ .()\-]?){9,}")
_REF = re.compile(r"[0-9a-f]{16}")
_TRACE = re.compile(r"[0-9a-f]{32}")
_ADDRESS = re.compile(r"\S*@\S*")
_UA_ODD = re.compile(r"[^\x20-\x7e]")
_RELAY_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,59}:([0-9]{1,18}|[0-9a-fA-F\-]{32,36})")
_BASE64 = re.compile(r"[A-Za-z0-9+/=_\-]{6,120}")


def quiet(fn):
    """A log that cannot be written never stops the caller."""

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                # No details: they could hold what the log must not.
                logger.warning("activity log: %s did not finish", fn.__name__)
            return None

    return wrapped


# ── What a field may hold ─────────────────────────────────────────────────


def _word(value) -> str:
    text = str(value)
    if _WORD.fullmatch(text) and not _LONG_NUMBER.search(text):
        return text
    return HIDDEN


def _words(value) -> list[str]:
    return [_word(v) for v in list(value)[:40]]


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if -_TOO_LARGE < value < _TOO_LARGE else None


def _flag(value):
    return bool(value)


def record_number(value):
    """An id as a number or a UUID; None for anything else."""
    if isinstance(value, int):
        return _number(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        return None  # writing out a list or a group takes as long as it is large
    if len(value) <= 18 and value.isascii() and value.isdigit():
        return int(value)
    if len(value) in (32, 36):
        try:
            return str(uuid.UUID(value))
        except ValueError:
            return None
    return None


def _record_numbers(value) -> list:
    found = (record_number(v) for v in list(value)[:MAX_IDS])
    return [v for v in found if v is not None]


def _code(value):
    text = str(value)
    return text if _REF.fullmatch(text) else None


def _route(value):
    text = str(value)[:200]
    return text if _ROUTE.fullmatch(text) else HIDDEN


def _address(value):
    try:
        return str(ipaddress.ip_address(str(value)))
    except ValueError:
        return "unknown"


def _browser(value):
    return _UA_ODD.sub("", _ADDRESS.sub("", str(value)))[:160]


def scalar(value):
    """An old or new value: yes or no, a number, a date, an id or a status word."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _number(value)
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, uuid.UUID):
        return str(value)
    return _word(value)


def _values(value) -> dict:
    return {_word(k): scalar(v) for k, v in list(value.items())[:40]}


def _provider_number(value):
    return record_number(value) or _word(value)


def _args(value) -> dict:
    """Already reduced by :func:`safe_args`."""
    return value if isinstance(value, dict) else {}


_FIELDS = {
    # what happened
    "result": _word, "reason": _word, "kind": _word, "action": _word, "source": _word,
    # who
    "user_id": record_number, "role": _word, "staff": _flag, "who_ref": _code,
    # to whom, to what
    "target_user_id": record_number, "tenant_id": record_number, "brand_from": _word,
    "tenant_ids": _record_numbers, "asked_tenant_id": record_number,
    "target_type": _word, "target_id": record_number, "target_ids": _record_numbers,
    "target_count": _number, "fields": _words, "old": _values, "new": _values,
    "grants_admin": _flag, "grants_brand_admin": _flag,
    # the request
    "ip": _address, "ua": _browser, "operation": _word, "schema": _word, "roots": _words,
    "args": _args, "via": _route, "route": _route, "method": _word, "status": _number,
    "rows": _number, "bytes": _number, "ms": _number, "limit": _number, "window": _number,
    # links and files
    "link_ref": _code, "file_ref": _code, "file_kind": _word,
    # connector, jobs, email
    "client": record_number, "connection_id": record_number, "tool": _word, "job": _word,
    "email_kind": _word, "recipient_count": _number, "provider_id": _provider_number, "day": _word,
}  # fmt: skip


def ref(value) -> str | None:
    """A short code for a link or a typed address. Same in, same code out; the
    code cannot be turned back and opens nothing."""
    if not value:
        return None
    message = b"activity-log:" + str(value).encode("utf-8", "replace")
    key = str(settings.SECRET_KEY).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()[:16]


def who_ref(address) -> str | None:
    """The code for an email or phone somebody typed."""
    return ref(str(address).strip().lower()) if address else None


# ── What a GraphQL request asked for ──────────────────────────────────────

_NAME_PARTS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+|\d+")
_ID_PARTS = {"id", "ids", "uuid", "uuids"}
_PAGE_KEYS = {"first", "last", "limit", "offset", "page", "pagesize", "page_size", "take", "skip"}
_DAY_PARTS = {
    "date", "start", "starts", "end", "ends", "from", "since", "until", "month", "week", "day",
}  # fmt: skip
_NEVER_PARTS = {
    "password", "pass", "passcode", "token", "secret", "code", "otp", "pin", "phone", "mobile",
    "email", "birth", "birthday", "dob", "expiry", "expires", "expiration", "license", "licence",
    "ssn", "government", "tax", "lat", "lng", "lon", "latitude", "longitude", "zip", "postal",
    "address", "mutation", "device", "nonce", "signature", "key",
}  # fmt: skip
_TENANT_KEYS = ("tenantid", "tenantuuid", "tenant", "brandid", "branduuid", "workspaceid")
# Roles a request may ask for. Any other text is written as "other".
_ROLE_KEYS = {"role", "workspacerole"}
_ROLE_WORDS = {
    "admin", "ambassador", "brand_admin", "brand_reviewer", "client", "field_contributor",
    "finance_reviewer", "provider_manager", "spark", "spark-admin", "viewer",
}  # fmt: skip


@functools.lru_cache(maxsize=4096)
def _parts(name: str) -> tuple[str, ...]:
    """``startDate`` and ``start_date`` are both ("start", "date")."""
    return tuple(part.lower() for part in _NAME_PARTS.findall(name))


def _names_an_id(key: str) -> bool:
    parts = _parts(key)
    return bool(parts) and parts[-1] in _ID_PARTS


def _names_a_brand(key: str) -> bool:
    return key.replace("_", "").lower() in _TENANT_KEYS


def _decoded_id(value):
    """``Request:12`` for a relay id, the number itself otherwise."""
    plain = record_number(value)
    if plain is not None or not isinstance(value, str) or not _BASE64.fullmatch(value):
        return plain
    try:
        text = base64.b64decode(value + "=" * (-len(value) % 4), validate=True).decode("ascii")
    except ValueError:
        return None
    return text if _RELAY_ID.fullmatch(text) else None


def _next(parts, left: list[int], most: int = MAX_PARTS) -> list:
    """The first of ``parts``. ``left`` is how many more may be read of the
    whole, so the work does not depend on what was sent."""
    found = list(itertools.islice(parts, min(left[0], most)))
    left[0] -= len(found)
    return found


def _safe_arg(key: str, value, depth: int, left: list[int]):
    if value is None or not _NEVER_PARTS.isdisjoint(_parts(key)):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return _safe_part(value, depth + 1, left) or None
    if isinstance(value, (list, tuple)):
        if _names_an_id(key):
            ids = [i for i in map(_decoded_id, _next(value, left, 20)) if i is not None]
            return {"n": len(value), "ids": ids}
        return {"n": len(value)}
    if _names_an_id(key) or _names_a_brand(key):
        return _decoded_id(value)
    if isinstance(value, int):
        return _number(value) if key.lower() in _PAGE_KEYS else None
    if isinstance(value, str) and key.replace("_", "").lower() in _ROLE_KEYS:
        # A long text is never a role, and one text can be sent under many keys.
        word = value.strip().lower() if len(value) <= 32 else ""
        return word if word in _ROLE_WORDS else "other"
    if isinstance(value, str) and len(value) <= 32 and not _DAY_PARTS.isdisjoint(_parts(key)):
        try:
            return datetime.datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            return None
    return None


def safe_args(args: Any, most: int = MAX_PARTS) -> dict:
    """Record numbers, page sizes, days, yes or no, and how long lists are.

    What somebody sent is read here and nowhere else in the log: at most ``most``
    parts of it. The rest of the log works with what this returns."""
    return _safe_part(args, 0, [most])


def _safe_part(args: Any, depth: int, left: list[int]) -> dict:
    if not isinstance(args, dict) or depth > 3:
        return {}
    kept = {}
    for key, value in _next(args.items(), left):
        name = str(key)
        if not _WORD.fullmatch(name):
            continue
        found = _safe_arg(name, value, depth, left)
        if found is not None:
            kept[name[:60]] = found
    return kept


def brand_in_args(args: dict):
    """The brand a request names (number or UUID), in what :func:`safe_args` kept."""
    for key, value in args.items():
        if _names_a_brand(key) and not isinstance(value, (bool, dict)):
            if isinstance(value, str) and ":" in value:
                kind, _, number = value.partition(":")
                value = record_number(number) if "tenant" in kind.lower() else None
            if value is not None:
                return value
    for value in args.values():
        found = brand_in_args(value) if isinstance(value, dict) else None
        if found is not None:
            return found
    return None


_brand_numbers: dict[str, int] = {}


@quiet
def brand_numbers(sent, *, look_up: bool = True) -> dict:
    """The numbers of the brands a request names by UUID. The ones this process
    has not seen before take one query together."""
    named = {value for value in sent if isinstance(value, str)}
    known = {value: _brand_numbers[value] for value in named if value in _brand_numbers}
    missing = named - known.keys()
    if missing and look_up:
        from tenants.models import Tenant

        rows = Tenant.objects.filter(uuid__in=missing).values_list("uuid", "pk")
        found = {str(value): number for value, number in rows}
        if len(_brand_numbers) > 5000:
            _brand_numbers.clear()
        _brand_numbers.update(found)
        known |= found
    return known


# ── The request being answered ────────────────────────────────────────────


def enabled() -> bool:
    return bool(getattr(settings, "SECURITY_LOG_ENABLED", True))


@quiet
def begin(request):
    """Start a request. Returns what :func:`end` needs."""
    from utils.abuse.identity import client_ip, user_agent

    trace = (request.META.get("HTTP_X_CLOUD_TRACE_CONTEXT") or "").split("/")[0].lower()
    return _context.set(
        {
            "request": request,
            "ip": client_ip(request),
            "ua": user_agent(request),
            "trace": trace if _TRACE.fullmatch(trace) else "",
            "started": time.perf_counter(),
            "facts": {},
        }
    )


@quiet
def end(token) -> None:
    if token is not None:
        _context.reset(token)


def current() -> dict | None:
    return _context.get()


def note(**facts) -> None:
    """Facts for the line that is written when this request ends. ``event``
    names that line."""
    context = _context.get()
    if context is not None:
        known = {k: v for k, v in facts.items() if v is not None}
        context["facts"].update(known)
        entry = context.get("fields", {}).get(_field.get())
        if entry is not None:
            entry["facts"].update(known)


@quiet
def note_brand(tenant_id) -> None:
    """The brand of a record this request opens. It counts for more than the
    brand the person is on, and one action can open records of several."""
    context = _context.get()
    if context is None or tenant_id is None:
        return
    for place in (context, context.get("fields", {}).get(_field.get())):
        if place is not None:
            brands = place.setdefault("brands", [])
            if tenant_id not in brands:
                brands.append(tenant_id)


def note_brand_of(*records) -> None:
    """:func:`note_brand` for records that keep their brand as ``tenant``."""
    for record in records:
        note_brand(getattr(record, "tenant_id", None))


@quiet
def note_no(reason: str = "not_allowed") -> None:
    """This root field answers with nothing because the person may not have it.
    The answer itself is the same as for a record that does not exist."""
    entry = field_entry()
    if entry:
        entry["no"] = reason


@quiet
def enter_field(key: str, name: str):
    """A GraphQL root field starts. Returns what :func:`leave_field` needs."""
    context = _context.get()
    if context is None:
        return None
    fields = context.setdefault("fields", {})
    fields.setdefault(key, {"name": name, "facts": {}})
    return _field.set(key)


@quiet
def leave_field(token) -> None:
    if token is not None:
        _field.reset(token)


def answered(key: str, **facts) -> None:
    """How a root field ended, before the caller's choice of fields is applied."""
    context = _context.get()
    entry = context.get("fields", {}).get(key) if context is not None else None
    if entry is not None:
        entry.update(facts)


def field_entry(key: str | None = None) -> dict:
    """What is known about one root field; the one being answered by default."""
    context = _context.get()
    if context is None:
        return {}
    return context.get("fields", {}).get(key or _field.get()) or {}


def one_brand(place: dict) -> int | None:
    """The brand a request or a root field is about, when there is just one."""
    brands = place.get("brands") or []
    if brands:
        return brands[0] if len(brands) == 1 else None
    return place.get("facts", {}).get("tenant_id")


@quiet
def note_person(user, *, tenant_id=None, source=None) -> None:
    """The person a view checked itself (its own token or link)."""
    note(tenant_id=tenant_id, source=source, **person(user))


@quiet
def note_file(name) -> None:
    """The stored file this request opens: a code for its name, and its type."""
    last = str(name).rsplit("/", 1)[-1]
    note(file_ref=ref(name), file_kind=last.rsplit(".", 1)[-1].lower() if "." in last else None)


@quiet
def note_record(record, *, tenant_id=None) -> None:
    """The record a link opens, and its brand if that is already in memory."""
    if tenant_id is None:
        event = record._state.fields_cache.get("event")
        tenant_id = getattr(event, "tenant_id", None) or getattr(record, "tenant_id", None)
    note(target_type=record._meta.label, target_id=record.pk, tenant_id=tenant_id)


def connection(row) -> dict:
    """Whose AI connection this is, for :func:`note` and :func:`attempt`."""
    return {
        "user_id": row.user_id,
        "tenant_id": row.tenant_id,
        "connection_id": row.pk,
        "client": row.client_id,
    }


# ``tenants.Role`` rows that every database starts with (utils.utils.ROLE_ID).
_ROLES = {1: "ambassador", 2: "spark-admin", 3: "client"}


def person(user) -> dict:
    """Who, from what is already in memory. Never reads the database."""
    if user is None or not getattr(user, "is_authenticated", False):
        return {}
    role = getattr(user, "_state", None) and user._state.fields_cache.get("role")
    slug = getattr(role, "slug", None) or _ROLES.get(getattr(user, "role_id", None) or 0)
    facts = {
        "user_id": getattr(user, "pk", None),
        "staff": bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)),
    }
    if slug:
        facts["role"] = str(slug).lower()
    return facts


@quiet
def signed_in_person() -> dict:
    """Who this request belongs to, if that is already known."""
    context = _context.get()
    if context is None:
        return {}
    facts = context["facts"]
    if facts.get("user_id") is not None:
        return {k: facts[k] for k in ("user_id", "role", "staff") if k in facts}
    request = context.get("request")
    checked = getattr(request, "UserOrError", None)  # gqlauth's USER_OR_ERROR_KEY
    found = person(getattr(checked, "user", None))
    if not found:
        found = person(getattr(request, "_cached_user", None))
    return found


def through() -> str | None:
    """The GraphQL action or page this is happening on."""
    context = _context.get()
    if context is None:
        return None
    name = field_entry().get("name") or context.get("via")
    if name:
        return name
    return getattr(getattr(context["request"], "resolver_match", None), "route", None) or None


# ── Writing ───────────────────────────────────────────────────────────────

_BIG = ("args", "target_ids", "fields", "old", "new", "roots", "tenant_ids")


def _with_place(row: dict, context: dict | None, place: bool) -> None:
    if context is None:
        return
    if place:
        row["ip"] = _address(context["ip"])
        if context["ua"]:
            row["ua"] = _browser(context["ua"])
    if context["trace"]:
        project = getattr(settings, "GS_PROJECT_ID", None)
        if project:
            # Google shows the line next to its own line for the same request.
            row["logging.googleapis.com/trace"] = f"projects/{project}/traces/{context['trace']}"
        else:
            row["trace"] = context["trace"]


@quiet
def emit(event: str, *, severity: str = "NOTICE", place: bool = False, **facts) -> None:
    """Write one line. ``place`` adds the visitor's address and browser."""
    if not enabled():
        return
    row: dict[str, Any] = {"severity": severity, "log": MARK, "v": VERSION}
    for name, value in facts.items():
        clean = _FIELDS.get(name)
        if clean is None or value is None:
            continue
        value = clean(value)
        if value is not None and value != {} and value != []:
            row[name] = value
    _with_place(row, _context.get(), place)
    if any(name in row for name in _BIG):
        for name in _BIG:
            if len(json.dumps(row, default=str)) <= MAX_LINE:
                break
            if row.pop(name, None) is not None:
                row["cut"] = True
    private_log.write(_word(event), **row)


@quiet
def sign_in(way: str, ok: bool, *, user=None, who=None, reason: str | None = None, **facts) -> None:
    """``who`` is what the visitor typed; it is only ever written as a code."""
    named = person(user)
    if ok:
        note(**named)
    emit(
        f"signin.{way}",
        severity="NOTICE" if ok else "WARNING",
        place=True,
        result="ok" if ok else "failed",
        reason=None if ok else (reason or "refused"),
        who_ref=who_ref(who),
        **{"via": through(), **named, **facts},
    )


_attempt: ContextVar[dict | None] = ContextVar("activity_log_attempt", default=None)


def attempt(**facts) -> None:
    """What is known so far about the sign-in that is under way."""
    current_attempt = _attempt.get()
    if current_attempt is not None:
        current_attempt.update(facts)


@quiet
def _attempted(way: str, facts: dict, answer) -> None:
    ok = facts.pop("ok", None)
    sign_in(way, bool(getattr(answer, "success", False)) if ok is None else ok, **facts)


def signs_in(way: str) -> Callable[[F], F]:
    """Write one line for each call of a sign-in function. It worked when the
    answer says ``success``, or when the function said ``attempt(ok=True)``."""

    def decorate(fn: Any) -> Any:
        if iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def wrapped(*args, **kwargs):
                facts: dict[str, Any] = {}
                token = _attempt.set(facts)
                answer = None
                try:
                    answer = await fn(*args, **kwargs)
                    return answer
                finally:
                    _attempt.reset(token)
                    _attempted(way, facts, answer)

        else:

            @functools.wraps(fn)
            def wrapped(*args, **kwargs):
                facts: dict[str, Any] = {}
                token = _attempt.set(facts)
                answer = None
                try:
                    answer = fn(*args, **kwargs)
                    return answer
                finally:
                    _attempt.reset(token)
                    _attempted(way, facts, answer)

        return wrapped

    return decorate
