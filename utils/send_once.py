"""Send a scheduled message once, however often its job is started.

A scheduled job can be started twice at the same moment, again after a failure,
or hours late. So a message is written down BEFORE it is sent, as an
``AuditLogEntry`` with a ``kind`` (which job) and a ``key`` (which message:
usually the week, month or day it is about). A later run that finds the row
leaves the message alone.

If the message did not go out, the row is marked ``success=False`` and the next
run sends it. The same goes when nobody can tell (the mail service was given the
message and never answered), but then the next run sends it as the same message
(``utils.mailer.same_message``), so it cannot arrive twice. The mail service
remembers that for a day. After that the message is left alone, the job fails and
an error is logged, which staff get by email.

A report is the same message whatever it says by then. A reminder (``sending``,
``until_answered``) is the same one only while its words are the same: when the
shift moved or the store was corrected in between, the person gets the new words.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import logging
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.utils import timezone

from events.live_board import OPS_TZ
from utils.abuse.models import AuditLogEntry
from utils.db import write_through_a_drop
from utils.mailer import SAME_MESSAGE_FOR, OpenTries, may_have_gone_out, same_message

logger = logging.getLogger(__name__)

SENT = "sent"
ALREADY_SENT = "already_sent"
NOBODY = "nobody"

# For the error of a job whose emails to clients did not all go out.
HOW_TO_FINISH = (
    "Start the job again within a day to send only the ones that did not go out: "
    "nobody gets a second copy. After a day, ask the client first, then send one "
    "copy by hand"
)

# Next to a report whose email got no answer. A brand can read it.
NO_ANSWER_NOTE = "The mail service did not answer, so it may not have arrived."

# How long a job that starts every ten minutes waits before the next try of a
# message, so that an outage of an hour or two does not use up the tries. A
# minute short of the ten, so a try is not put off by a whole run.
RETRY_WAITS = tuple(timedelta(minutes=m) for m in (9, 19, 29, 59))


class NotAccepted(Exception):
    """The mail service answered, and did not take the message."""


class NobodyKnows(Exception):
    """The message may have arrived, too long ago to send it again safely."""


# Written down for a message that was given up, although it may not have arrived.
NOBODY_KNOWS = "Nobody knows whether it arrived."


def ops_day(now: datetime | None = None) -> date:
    """Today where we work. A run after midnight UTC is still today here."""
    return (now or timezone.now()).astimezone(ZoneInfo(OPS_TZ)).date()


def ops_week(now: datetime | None = None) -> date:
    """The Monday of this week, where we work."""
    today = ops_day(now)
    return today - timedelta(days=today.weekday())


def entries_for(kind: str, key: str, tenant_id: int | None):
    """What is written down about this message, the newest first."""
    return AuditLogEntry.objects.filter(
        kind=kind, operation=key, tenant_id=tenant_id
    ).order_by("-pk")


def already_sent(kind: str, key: str, *, tenant_id: int | None = None) -> bool:
    """False for one that was given up because nobody knows: ``send_once`` says so."""
    sent = entries_for(kind, key, tenant_id).filter(success=True)
    return sent.exclude(detail=NOBODY_KNOWS).exists()


def claim(
    kind: str,
    key: str,
    *,
    tenant_id: int | None = None,
    again: bool = False,
    waits: Sequence[timedelta] | None = None,
    repeat_after_a_day: bool = False,
) -> AuditLogEntry | None:
    """Write the message down as sent. ``None`` when another run already has, or
    when it is not to be tried (again) now.

    ``again`` is for a person who asks for another copy on purpose. ``waits`` is
    how long to wait after each failed try; when they are used up, the message
    is given up. Without it the next run may always try. ``repeat_after_a_day``
    is for a reminder that may come twice: when nobody knows whether the first
    one arrived, it goes out once more the next day.
    """
    with transaction.atomic():
        if connection.vendor == "postgresql":
            # No unique index covers these rows, so two runs take turns here.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    [f"send-once:{kind}:{tenant_id}:{key}"],
                )
        last = entries_for(kind, key, tenant_id).first()
        if last is not None and last.success:
            if not again:
                return None
            AuditLogEntry.objects.filter(pk=last.pk).update(
                success=False, detail="Sent again on request."
            )
            last = None
        if last is None:
            return AuditLogEntry.objects.create(
                kind=kind,
                operation=key,
                tenant_id=tenant_id,
                params={"tries": 1, "message": uuid4().hex},
            )
        now = timezone.now()
        params = {"message": uuid4().hex}
        if not again:
            if waits is not None and (
                tries_used(last) > len(waits)
                or now - last.created_at < waits[tries_used(last) - 1]
            ):
                return None
            since = _unsure_since(last)
            if since is not None and now - since < SAME_MESSAGE_FOR:
                params = last.params
            too_late = since is not None and "unsure_since" not in params
            if too_late and not repeat_after_a_day:
                AuditLogEntry.objects.filter(pk=last.pk).update(
                    success=True, detail=NOBODY_KNOWS
                )
                last = None
        if last is not None:
            last.params = {**params, "tries": tries_used(last) + 1}
            last.success = True
            last.detail = ""
            last.created_at = now
            last.save(update_fields=["params", "success", "detail", "created_at"])
    if last is None:
        # Staff get this one by email (utils.error_monitor).
        logger.error(
            "Nobody knows whether this message arrived, and it is too late to send"
            " it again without a second copy: %s %s, brand %s.",
            kind,
            key,
            _brand(tenant_id),
        )
    return last


def _brand(tenant_id: int | None) -> str:
    from tenants.models import Tenant

    name = Tenant.objects.filter(pk=tenant_id).values_list("name", flat=True).first()
    return f"{name} ({tenant_id})" if name else str(tenant_id)


def will_be_tried_again(
    kind: str, key: str, waits: Sequence[timedelta], *, tenant_id: int | None = None
) -> bool:
    """The last try failed, and a later run has tries left."""
    last = entries_for(kind, key, tenant_id).first()
    return last is not None and not last.success and not is_last_try(last, waits)


def tries_used(entry: AuditLogEntry) -> int:
    """How often this message has been handed over, this time included."""
    return int((entry.params or {}).get("tries") or 1)


def is_last_try(entry: AuditLogEntry, waits: Sequence[timedelta]) -> bool:
    return tries_used(entry) > len(waits)


def _unsure_since(entry: AuditLogEntry) -> datetime | None:
    """When the message was first handed over without a clear answer."""
    since = (entry.params or {}).get("unsure_since")
    return datetime.fromisoformat(since) if since else None


def _open_tries(*entries: AuditLogEntry) -> OpenTries:
    return OpenTries(
        {words: key for e in entries for words, key in (e.params.get("keys") or {}).items()}
    )


@contextmanager
def sending(*entries: AuditLogEntry) -> Iterator[None]:
    """Send the one email about these entries in here. After an unclear answer
    (``not_sure``) the same words are the same email, and other words a new one."""
    tries = _open_tries(*entries)
    try:
        with same_message(tries):
            yield
    finally:
        for entry in entries:
            entry.params = {**entry.params, "keys": tries.keys}


@contextmanager
def until_answered(kind: str, key: str) -> Iterator[None]:
    """``sending`` for a job that keeps its own record of what it sent. Only an
    email without a clear answer is written down here, until it gets one."""
    now = timezone.now()
    entry = entries_for(kind, key, None).filter(success=False).first()
    since = _unsure_since(entry) if entry is not None else None
    if entry is None or since is None or now - since >= SAME_MESSAGE_FOR:
        entry = AuditLogEntry(kind=kind, operation=key, params={})
    tries = _open_tries(entry)
    before = tries.keys
    try:
        with same_message(tries):
            yield
    finally:
        if tries.keys != before:
            entry.success = not tries.keys
            entry.params = {"unsure_since": now.isoformat(), "keys": tries.keys}
            entry.detail = "No clear answer: it may have gone out." if tries.keys else ""
            write_through_a_drop(entry.save)


def release(entry: AuditLogEntry, why: str = "") -> None:
    """The message did not go out: let the next run send it."""
    write_through_a_drop(
        AuditLogEntry.objects.filter(pk=entry.pk).update,
        success=False,
        detail=why[:500],
    )


def not_sure(entry: AuditLogEntry, **about: Any) -> None:
    """The message may have gone out: let the next run send it as the same one.

    ``about`` is what that run has to know. A text needs its words and the time:
    texts have no key, so the next run looks for it in Quo first.
    """
    now = timezone.now().isoformat()
    entry.params = {"unsure_since": now, **entry.params, **about}
    write_through_a_drop(
        AuditLogEntry.objects.filter(pk=entry.pk).update,
        success=False,
        params=entry.params,
        detail="No clear answer: it may have gone out.",
    )


def send_once(
    kind: str,
    key: str,
    send: Callable[[], bool | None],
    *,
    tenant_id: int | None = None,
    again: bool = False,
) -> str:
    """Call ``send`` (a mailer's ``send_now``) unless this message has gone out.

    Returns ``SENT``, ``ALREADY_SENT`` or ``NOBODY`` (no one to send it to, so
    nothing is written down). Raises when it was not sent, or might not be, also
    when that was an earlier run and it is too late to try again.
    """
    entry = claim(kind, key, tenant_id=tenant_id, again=again)
    if entry is None:
        if entries_for(kind, key, tenant_id).filter(detail=NOBODY_KNOWS).exists():
            raise NobodyKnows(f"{kind} {key}, brand {_brand(tenant_id)}: {NOBODY_KNOWS}")
        return ALREADY_SENT
    return send_claimed([entry], send)


def send_claimed(
    entries: list[AuditLogEntry],
    send: Callable[[], bool | None],
    *,
    follow_words: bool = False,
) -> str:
    """The second half of ``send_once``, for one message about several things.

    With ``follow_words`` other words are another message (see ``sending``).
    """

    def release_all(why: str) -> None:
        for entry in entries:
            release(entry, why)

    first = entries[0]
    if not follow_words and any(
        e.params["message"] != first.params["message"] for e in entries
    ):
        # Not the same people or shifts as last time, so it is another message.
        message = uuid4().hex
        for entry in entries:
            entry.params = {"tries": tries_used(entry), "message": message}
    name = f"{first.kind} {first.operation}, brand {first.tenant_id}, {first.params['message']}"
    try:
        with sending(*entries) if follow_words else same_message(name):
            accepted = send()
    except Exception as exc:
        if may_have_gone_out(exc):
            for entry in entries:
                not_sure(entry)
        else:
            release_all(type(exc).__name__)
        raise
    if accepted is False:
        release_all("Not accepted by the mail service.")
        raise NotAccepted("the mail service did not accept the email")
    if accepted is None:
        release_all("Nobody to send it to.")
        return NOBODY
    return SENT
