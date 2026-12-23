"""Activity log lines for the four GraphQL schemas, called from one place:
``utils/abuse/graphql_extension.py``.

    graphql.read / graphql.write   one per request: who, brand, action, records, time
    graphql.refused                turned away: limits, no permission, not signed in
    download.export, ...           an extra line, with the address, for each file or
                                   link a request hands out (``HANDED_OUT``)
"""

from __future__ import annotations

import functools
import re
import time
from dataclasses import dataclass
from inspect import isawaitable
from typing import Any

from graphql import GraphQLError

from utils import security_log

_SHEET, _PDF, _CSV, _LINK, _FEED, _EMAIL = "sheet", "pdf", "csv", "link", "feed", "email"

# Root fields that hand data out of Spark: event, and what is handed out. Kept
# apart from utils/abuse/policy.py, whose lists set the speed limits.
HANDED_OUT: dict[str, tuple[str, str]] = {
    # files
    "clientRecapDeckPdf": ("download.export", _PDF),
    "clientRecapDraftPdf": ("download.export", _PDF),
    "exportCustomRecapXlsx": ("download.export", _SHEET),
    "exportCustomRecapsXlsx": ("download.export", _SHEET),
    "exportExecutiveSnapshotPdf": ("download.export", _PDF),
    "exportExpenseReceipts": ("download.export", _PDF),
    "exportFullBrandDataPack": ("download.export", _SHEET),
    "exportRecapXlsx": ("download.export", _SHEET),
    "exportRecapsXlsx": ("download.export", _SHEET),
    "exportReceiptsPaypalMassPayCsv": ("download.export", _CSV),
    "exportWeeklyBuyerReport": ("download.export", _CSV),
    "financeExceptionDisputePack": ("download.export", _CSV),
    "generateCampaignReportPdf": ("download.export", _PDF),
    "generateCustomRecapPdf": ("download.export", _PDF),
    "generateRecapPdf": ("download.export", _PDF),
    "payrollTimesheetExport": ("download.export", _SHEET),
    # sent out by email
    "emailCampaignReport": ("download.export", _EMAIL),
    "sendSavedReportViewNow": ("download.export", _EMAIL),
    "sendTestClientReport": ("download.export", _EMAIL),
    "shareRecapByEmail": ("download.export", _EMAIL),
    "shareRecapsByEmail": ("download.export", _EMAIL),
    # links to one stored file
    "getDownloadUrl": ("download.file", _LINK),
    "recapFileDownloadUrl": ("download.file", _LINK),
    "requestBatchTemplateDownloadUrl": ("download.file", _LINK),
    "getUploadUrl": ("file.upload_link", _LINK),
    # shared links and feeds
    "calendarFeedInfo": ("link.made", _FEED),
    "clientLiveToken": ("link.made", _LINK),
    "createBuyerPitchDeck": ("link.made", _LINK),
    "createPhotoAlbumShareLink": ("link.made", _LINK),
    "createWorkspaceSharedLink": ("link.made", _LINK),
    "eventIcsUrl": ("link.made", _FEED),
    "eventReceiptUploadLink": ("link.made", _LINK),
    "markRecapsShared": ("link.made", _LINK),
    "mintBiFeedToken": ("link.made", _FEED),
    "programShareLink": ("link.made", _LINK),
    "rotateCalendarFeedToken": ("link.made", _FEED),
}

_REFUSAL_CODES = {
    "BULK_LIMIT", "EXPORT_LIMIT", "FORBIDDEN", "INTROSPECTION_DISABLED",
    "LEGAL_ACCEPTANCE_REQUIRED", "LOGIN_THROTTLED", "PERSISTED_QUERY_REQUIRED",
    "QUERY_TOO_COMPLEX", "RATE_LIMITED", "UNAUTHENTICATED",
}  # fmt: skip
# What our own checks say. Read to tell "no" from "broken", never written.
_REFUSAL_TEXT = re.compile(
    r"permission|authentication (?:is )?required|not authenticated|not authori[sz]ed"
    r"|unauthori[sz]ed|access denied|access (?:is )?required|access has been|read-only access"
    r"|\bno [\w ]{0,40}\baccess\b|n(?:o|['\u2019])t have (?:\w+ )?access|no longer has access"
    r"|not a member|not (?:allowed|permitted|accessible)|restricted to"
    r"|not available (?:to|for) (?:you|this account)"
    r"|\bonly (?:the |an? )?(?:assigned |full )?"
    r"(?:admin|brand (?:admin|workspace|user)|client|ignite|owner|spark|staff)"
    r"|\b(?:admins?|staff) only\b|for your own (?:brand|workspace)"
    r"|\b(?:accounts|agencies|ambassadors|clients|distributors|providers|viewers)\b"
    r"[^.]{0,80}\bcannot\b"
    r"|belongs? to (?:another|a different) (?:brand|tenant|workspace)"
    r"|not belong to (?:this|your) (?:brand|tenant|workspace)|^not your\b"
    r"|^(?:please )?sign in (?:to|again)|unable to sign in",
    re.I,
)
# The same said with a plain error. Other plain errors are faults, and can hold
# somebody else's words ("permission denied for table ...").
_PLAIN_REFUSAL = re.compile(
    r"(?:Not allowed for this tenant|Authentication required|Ignite staff access required)\."
)
# Also what somebody is told about a record of another brand.
_MISSING_TEXT = re.compile(r"\bnot found\b|does not exist|n['\u2019]t find\b", re.I)
# As many as a line names.
_MAX_ROOTS = 40
_LISTS = ("edges", "items", "results", "rows", "nodes")
_COUNTS = ("totalRows", "rowCount", "recapCount", "count", "totalCount", "successCount")
_FILE_KEYS = re.compile(r"base64|csv|content", re.I)
_RECAP_KEYS = re.compile(r"(custom_?)?(recap_?)?(id|uuid)s?", re.I)


def _records(value: Any) -> int:
    """How many records an answer holds, without walking it."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return 0
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        for key in _LISTS:
            if isinstance(value.get(key), list):
                return len(value[key])
        lists = [len(v) for v in value.values() if isinstance(v, list)]
        return max(lists, default=1)
    return 1


def _file_facts(value: Any) -> dict:
    """Rows and size of a file inside an answer."""
    if not isinstance(value, dict):
        return {"rows": len(value) if isinstance(value, list) else None}
    facts: dict[str, Any] = {}
    for key in _COUNTS:
        if isinstance(value.get(key), int) and not isinstance(value[key], bool):
            facts["rows"] = value[key]
            break
    for key, part in value.items():
        if isinstance(part, str) and len(part) > 100 and _FILE_KEYS.search(key):
            facts["bytes"] = len(part) * 3 // 4 if "64" in key else len(part)
            if "rows" not in facts and "csv" in key.lower() and "64" not in key:
                facts["rows"] = max(part.strip().count("\n"), 0)
            break
    if "rows" not in facts:
        found = [len(v) for v in value.values() if isinstance(v, list)]
        if found:
            facts["rows"] = max(found)
    return facts


@dataclass
class Asked:
    """One root field of a request."""

    name: str
    key: str  # its name in the answer
    args: dict

    @property
    def known(self) -> dict:
        return security_log.field_entry(self.key)


def _read(asked: list[Asked]) -> list[Asked]:
    """The fields of a request with only the part of ``args`` that a line may
    hold. Every field gets the same share of what is read, so one cannot hide
    another. A field that is repeated under the same name runs, and counts, once."""
    fields = {one.key: one for one in asked}.values()
    share = min(security_log.MAX_PARTS, security_log.MAX_REQUEST_PARTS // max(len(fields), 1))
    found = []
    for one in fields:
        args = one.args
        if len(args) == 1 and "input" in args:
            args = args["input"]
        found.append(Asked(one.name, one.key, security_log.safe_args(args, share)))
    return found


def _reason(words) -> str:
    text = str(words or "")[:500]
    if _REFUSAL_TEXT.search(text):
        return "not_allowed"
    return "not_found" if _MISSING_TEXT.search(text) else "not_done"


def _refusal(error) -> str | None:
    """A short reason when an error means "no", None when it means "broken"."""
    from django.core.exceptions import PermissionDenied

    code = (getattr(error, "extensions", None) or {}).get("code")
    if code in _REFUSAL_CODES:
        return str(code).lower()
    cause = getattr(error, "original_error", None)
    if isinstance(cause, (PermissionError, PermissionDenied)):
        return "not_allowed"
    if isinstance(cause, ValueError) and _PLAIN_REFUSAL.fullmatch(str(cause)):
        return "not_allowed"
    if getattr(error, "path", None) is None or not isinstance(cause or error, GraphQLError):
        return None  # a request that is not valid, or a fault
    reason = _reason(getattr(error, "message", ""))
    return None if reason == "not_done" else reason


def _part(value: Any, name: str):
    """A field of an answer that is already in memory."""
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, "__dict__", {}).get(name)


def _answer_problem(value: Any) -> str | None:
    """Many actions say no in their answer: ``success``, ``ok`` or ``allowed``
    is false, and there is no error."""
    if hasattr(value, "_meta"):
        return None  # a record
    if _part(value, "allowed") is False:
        return "not_allowed"
    if _part(value, "success") is not False and _part(value, "ok") is not False:
        return None
    words = (_part(value, name) for name in ("message", "error", "errors", "reason"))
    return _reason(next((w for w in words if w), ""))


def said_no(key: str, value: Any) -> bool:
    """Whether a root field answered no, whatever the caller picked from it."""
    known = security_log.field_entry(key)
    return bool(known["problem"] if "problem" in known else _answer_problem(value))


def _record_brand(value: Any) -> int | None:
    """The brand of a record that is the whole answer, if already in memory."""
    if not hasattr(value, "_meta"):
        return None
    if value._meta.label == "tenants.Tenant":
        return value.pk
    event = value._state.fields_cache.get("event")
    return value.__dict__.get("tenant_id") or getattr(event, "tenant_id", None)


@security_log.quiet
def _note_answer(key: str, value: Any) -> None:
    known = security_log.field_entry(key)
    brand = _record_brand(value)
    if brand is not None and not known.get("brands"):
        security_log.answered(key, brands=[brand])
    problem = known.get("no") if value is None else _answer_problem(value)
    security_log.answered(
        key,
        answered=True,
        problem=problem,
        empty="token" in getattr(value, "__dict__", {}) and not value.token,
    )


def watch_roots(schema) -> None:
    """Remember, for each root field, how it ended and what was noted while it
    ran. What comes back to the caller holds only the fields they picked."""
    for root in (schema.query_type, schema.mutation_type):
        for name, field in (root.fields if root is not None else {}).items():
            if field.resolve is not None and not hasattr(field.resolve, "activity_log"):
                field.resolve = _watched(name, field.resolve)


def _watched(name: str, resolve):
    @functools.wraps(resolve)
    def run(source, info, **kwargs):
        key = info.path.key
        token = security_log.enter_field(key, name)
        try:
            value = resolve(source, info, **kwargs)
        finally:
            security_log.leave_field(token)
        if token is None:
            return value
        if isawaitable(value):
            return later(key, value)
        _note_answer(key, value)
        return value

    async def later(key, waiting):
        # A task of its own when the request has several fields.
        token = security_log.enter_field(key, name)
        try:
            value = await waiting
        finally:
            security_log.leave_field(token)
        _note_answer(key, value)
        return value

    run.activity_log = True  # type: ignore[attr-defined]
    return run


def _safe(asked: list[Asked]) -> dict:
    """What was asked for, by field. The second time a field comes: ``name:2``."""
    kept: dict[str, dict] = {}
    seen: dict[str, int] = {}
    for one in asked:
        seen[one.name] = seen.get(one.name, 0) + 1
        if one.args:
            kept[one.name if seen[one.name] == 1 else f"{one.name}:{seen[one.name]}"] = one.args
    return kept


@dataclass(frozen=True)
class Whose:
    """The brands of the person who asks."""

    brands: tuple[int, ...] = ()
    any_brand: bool = True  # Ignite staff, and requests without a sign-in


def _whose(who: dict) -> Whose:
    """What is known without asking the database."""
    return Whose(any_brand=not who or bool(who.get("staff")) or who.get("role") == "spark-admin")


def _brands(asked: list[Asked], whose: Whose, alone: bool, *, look_up: bool = True) -> list[dict]:
    """The brand of each root field."""
    sent = [security_log.brand_in_args(one.args) for one in asked]
    numbers = security_log.brand_numbers(sent, look_up=look_up) or {}
    return [_brand(one, whose, alone, s, numbers) for one, s in zip(asked, sent, strict=True)]


def _brand(one: Asked, whose: Whose, alone: bool, sent, numbers: dict) -> dict:
    """The brand a view checked, else the one asked for, else the person's own.
    Nothing is claimed that is not known: a brand somebody asked for and is not
    on is ``asked_tenant_id``, as it was sent when its number is not known."""
    place = one.known
    context = security_log.current()
    if alone and context is not None:
        brands = place.get("brands") or context.get("brands")
        place = {"brands": brands, "facts": context["facts"]}
    asked = numbers.get(sent) if isinstance(sent, str) else sent
    brands = place.get("brands") or []
    if len(brands) > 1:
        return {"tenant_ids": sorted(brands), "brand_from": "checked"}
    checked = security_log.one_brand(place)
    if checked is not None:
        found = {"tenant_id": checked, "brand_from": "checked"}
    elif asked is not None and (whose.any_brand or asked in whose.brands):
        security_log.answered(one.key, brands=[asked])
        if alone:
            security_log.note(tenant_id=asked)
        return {"tenant_id": asked, "brand_from": "asked"}
    elif sent is not None:
        return {"asked_tenant_id": sent if asked is None else asked, "brand_from": "unknown"}
    elif len(whose.brands) == 1 and not whose.any_brand:
        return {"tenant_id": whose.brands[0], "brand_from": "person"}
    else:
        return {"brand_from": "several"} if whose.brands and not whose.any_brand else {}
    if asked is not None and asked != checked:
        found["asked_tenant_id"] = asked
    return found


def _together(found: list[dict]) -> dict:
    """One answer for a request with several root fields."""
    if len(found) == 1:
        return found[0]
    brands = {b for one in found for b in (one.get("tenant_ids") or [one.get("tenant_id")])}
    brands.discard(None)
    asked = {one["asked_tenant_id"] for one in found if "asked_tenant_id" in one}
    sources = {one.get("brand_from") for one in found}
    facts: dict[str, Any] = {
        "brand_from": next(
            (s for s in ("checked", "asked", "unknown", "several", "person") if s in sources), None
        )
    }
    if len(brands) == 1:
        facts["tenant_id"] = brands.pop()
    elif brands:
        facts["tenant_ids"] = sorted(brands)
    if len(asked) == 1:
        facts["asked_tenant_id"] = asked.pop()
    return facts


def _counted_rows(args: dict, facts: dict | None = None):
    """How many rows the export itself said it wrote, or how many recaps it was
    asked for by number."""
    counted = (facts or {}).get("rows")
    return _named_recaps(args) if counted is None else counted


def _named_recaps(args: dict) -> int | None:
    most: int | None = None
    for key, value in args.items():
        if isinstance(value, dict) and "ids" not in value:
            found = _named_recaps(value)
        elif _RECAP_KEYS.fullmatch(key):
            found = value["n"] if isinstance(value, dict) else 1
        else:
            found = None
        if found is not None:
            most = max(most or 0, found)
    return most


def _ms(started: float | None) -> int | None:
    context = security_log.current()
    began = context["started"] if context is not None else started
    return round((time.perf_counter() - began) * 1000) if began is not None else None


def _mark_written() -> None:
    context = security_log.current()
    if context is not None:
        context["graphql"] = True


@security_log.quiet
def started(who: dict, root_names) -> None:
    """Let the lines written along the way name the person and the action."""
    context = security_log.current()
    if context is not None:
        context["via"] = sorted(root_names)[0] if root_names else None
        security_log.note(**who)


@security_log.quiet
def refused(schema: str, operation, error=None, *, reason=None, who=None,
            asked: list[Asked] | None = None, whose=None, began=None) -> None:  # fmt: skip
    """Turned away before anything ran."""
    _mark_written()
    code = (getattr(error, "extensions", None) or {}).get("code")
    reason = reason or (str(code).lower() if code else "not_valid")
    # The browser asks by short code first and sends the full text when that is
    # unknown. That is not somebody being turned away.
    routine = reason == "persisted_query_not_found"
    asked = _read(asked or [])[:_MAX_ROOTS]
    who = who or security_log.signed_in_person() or {}
    whose = whose or _whose(who)
    security_log.emit(
        "graphql.failed" if routine else "graphql.refused",
        severity="INFO" if routine else "WARNING",
        place=not routine,
        result="failed" if routine else "refused",
        reason=reason,
        schema=schema,
        operation=operation,
        roots=sorted({one.name for one in asked}),
        ms=_ms(began),
        # Nothing is asked of the database for something that was not done.
        **(_together(_brands(asked, whose, False, look_up=False)) if asked else {}),
        **who,
    )


@security_log.quiet
def finished(schema: str, operation, kind: str, asked: list[Asked], result, *,
             who=None, whose=None, began=None) -> None:  # fmt: skip
    """One line for the request, and one for each file or link it handed out.
    ``asked`` holds the fields that ran, or would have if the request was valid."""
    _mark_written()
    data = getattr(result, "data", None)
    data = data if isinstance(data, dict) else {}
    errors = getattr(result, "errors", None) or []
    who = who or security_log.signed_in_person() or {}
    asked = _read(asked)
    alone = len(asked) == 1
    whose = whose or _whose(who)
    brands = _brands(asked, whose, alone)
    values = [data.get(one.key) for one in asked]
    noes = [
        one.known.get("problem") if "problem" in one.known else _answer_problem(value)
        for one, value in zip(asked, values, strict=True)
    ]

    problems = [r for r in map(_refusal, errors) if r] + [no for no in noes if no]
    if errors and not problems:
        problems = ["error"]
    soft = ("error", "not_done", "not_found")
    no = next((p for p in problems if p not in soft), None)
    done = any(
        no_ is None and (value is not None or (one.known.get("answered") and not errors))
        for one, value, no_ in zip(asked, values, noes, strict=True)
    )
    write = kind == "mutation"
    if no and not done:
        event, outcome = "graphql.refused", "refused"
    else:
        event = "graphql.write" if write else "graphql.read"
        outcome = "refused_in_part" if no else "failed" if problems else "ok"
    if not asked and not problems:
        outcome = "not_run"  # everything was under @skip or @include
    security_log.emit(
        event,
        severity="WARNING" if no else "NOTICE" if problems or (write and asked) else "INFO",
        place=bool(no or (problems and (write or "not_found" in problems))),
        result=outcome,
        reason=no or (problems[0] if problems else None),
        schema=schema,
        operation=operation,
        roots=[one.name for one in asked],
        args=_safe(asked),
        rows=sum(_records(value) for value in values),
        ms=_ms(began),
        **_together(brands),
        **who,
    )
    for one, value, problem, brand in zip(asked, values, noes, brands, strict=True):
        came_back = value is not None or bool(one.known.get("answered"))
        if one.name == "revokeToken" and came_back and not problem:
            security_log.emit("signout", place=True, source="app", **who)
        handed = HANDED_OUT.get(one.name)
        if handed is None or not came_back:
            continue
        nothing = value is None or one.known.get("empty")
        if nothing and problem is None and not errors:
            continue
        if problem is None and value is None and handed[1] != _EMAIL:
            problem = "error"  # an email has left already, the rest did not arrive
        args = _safe([one])
        context = security_log.current()
        facts = context["facts"] if alone and context is not None else one.known.get("facts")
        security_log.emit(
            handed[0],
            place=True,
            severity="WARNING" if problem == "not_allowed" else "NOTICE",
            kind=handed[1],
            result="refused" if problem == "not_allowed" else "failed" if problem else "ok",
            reason=problem,
            source="graphql",
            operation=one.name,
            args=args,
            **{"rows": _counted_rows(args, facts), **_file_facts(value)},
            **brand,
            **who,
        )
