"""Send a scheduled message once, however often its job is started.

A scheduled job can be started twice at the same moment, again after a failure,
or hours late. So a message is written down BEFORE it is sent, as an
``AuditLogEntry`` with a ``kind`` (which job) and a ``key`` (which message:
usually the week, month or day it is about). A later run that finds the row
leaves the message alone.

If the message did not go out, the row is marked ``success=False`` and the next
run sends it. If nobody can tell (the mail service was given the message and
never answered), the row stays: a second copy is worse than a late one, and the
error still reaches the caller, so a person can look and send it by hand.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.utils import timezone

from events.live_board import OPS_TZ
from utils.abuse.models import AuditLogEntry
from utils.db import write_through_a_drop
from utils.mailer import may_have_gone_out

SENT = "sent"
ALREADY_SENT = "already_sent"
NOBODY = "nobody"


class NotAccepted(Exception):
    """The mail service answered, and did not take the message."""


def ops_day(now: datetime | None = None) -> date:
    """Today where we work. A run after midnight UTC is still today here."""
    return (now or timezone.now()).astimezone(ZoneInfo(OPS_TZ)).date()


def ops_week(now: datetime | None = None) -> date:
    """The Monday of this week, where we work."""
    today = ops_day(now)
    return today - timedelta(days=today.weekday())


def already_sent(kind: str, key: str, *, tenant_id: int | None = None) -> bool:
    return AuditLogEntry.objects.filter(
        kind=kind, operation=key, tenant_id=tenant_id, success=True
    ).exists()


def claim(
    kind: str,
    key: str,
    *,
    tenant_id: int | None = None,
    again: bool = False,
    tries: int | None = None,
) -> AuditLogEntry | None:
    """Write the message down as sent. ``None`` when another run already has,
    or when it was refused ``tries`` times.

    ``again`` is for a person who asks for another copy on purpose.
    """
    with transaction.atomic():
        if connection.vendor == "postgresql":
            # No unique index covers these rows, so two runs take turns here.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    [f"send-once:{kind}:{tenant_id}:{key}"],
                )
        last = (
            AuditLogEntry.objects.filter(kind=kind, operation=key, tenant_id=tenant_id)
            .order_by("-pk")
            .first()
        )
        if last is not None and last.success:
            if not again:
                return None
            AuditLogEntry.objects.filter(pk=last.pk).update(
                success=False, detail="Sent again on request."
            )
            last = None
        if last is None:
            return AuditLogEntry.objects.create(
                kind=kind, operation=key, tenant_id=tenant_id, params={"tries": 1}
            )
        if tries is not None and tries_used(last) >= tries and not again:
            return None
        last.params = {"tries": tries_used(last) + 1}
        last.success = True
        last.detail = ""
        last.created_at = timezone.now()
        last.save(update_fields=["params", "success", "detail", "created_at"])
        return last


def tries_used(entry: AuditLogEntry) -> int:
    """How often this message has been handed over, this time included."""
    return int((entry.params or {}).get("tries") or 1)


def release(entry: AuditLogEntry, why: str = "") -> None:
    """The message did not go out: let the next run send it."""
    write_through_a_drop(
        AuditLogEntry.objects.filter(pk=entry.pk).update,
        success=False,
        detail=why[:500],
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
    nothing is written down). Raises when it was not sent, or might not be.
    """
    entry = claim(kind, key, tenant_id=tenant_id, again=again)
    if entry is None:
        return ALREADY_SENT
    return send_claimed([entry], send)


def send_claimed(
    entries: list[AuditLogEntry], send: Callable[[], bool | None]
) -> str:
    """The second half of ``send_once``, for one message about several things."""

    def release_all(why: str) -> None:
        for entry in entries:
            release(entry, why)

    try:
        accepted = send()
    except Exception as exc:
        if may_have_gone_out(exc):
            AuditLogEntry.objects.filter(pk__in=[e.pk for e in entries]).update(
                detail="No answer from the mail service: it may have gone out."
            )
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
