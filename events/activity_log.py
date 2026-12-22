"""
Tiny helpers for writing to the RequestActivityLog audit trail.

Centralizing writes here keeps the per-mutation code small and makes
it easy to add new event kinds later without touching every callsite.

All helpers are sync-safe: the calling mutation wraps with
sync_to_async if needed. None of these raise on bad inputs (a missing
actor or stale request still writes a log row with reduced info) —
audit logging should never break the underlying business operation.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from asgiref.sync import sync_to_async
from django.db.models import Q, QuerySet

from .models import Request, RequestActivityLog


def _safe_log(
    *,
    request: Request,
    kind: str,
    actor_user: Optional[Any] = None,
    summary: str = "",
    metadata: Optional[dict] = None,
) -> Optional[RequestActivityLog]:
    """Write a single audit row. Swallows DB errors — audit must never
    break the underlying mutation."""
    try:
        return RequestActivityLog.objects.create(
            tenant=request.tenant,
            request=request,
            kind=kind,
            actor_user=actor_user if getattr(actor_user, "id", None) else None,
            summary=summary[:512],
            metadata=metadata or {},
        )
    except Exception:
        # Best-effort: never let a logging failure cascade.
        return None


async def alog(
    *,
    request: Request,
    kind: str,
    actor_user: Optional[Any] = None,
    summary: str = "",
    metadata: Optional[dict] = None,
) -> None:
    """Async fire-and-forget version. Most strawberry mutations are
    async, so this is the path they should call."""
    await sync_to_async(_safe_log)(
        request=request,
        kind=kind,
        actor_user=actor_user,
        summary=summary,
        metadata=metadata,
    )


# --------------------------------------------------------------------
# Reading the trail. ``activityLogs`` and ``Request.activityLog`` share these
# so both show the same thing to the same person.
# --------------------------------------------------------------------

# Who was invited, declined, removed, chased or had a punch changed.
_STAFF_ONLY_KINDS = (
    RequestActivityLog.KIND_BA_INVITED,
    RequestActivityLog.KIND_BA_ACCEPTED,
    RequestActivityLog.KIND_BA_DECLINED,
    RequestActivityLog.KIND_BA_REMOVED,
    RequestActivityLog.KIND_NUDGE_SENT,
    RequestActivityLog.KIND_ATTENDANCE_ADJUSTED,
)


async def _load_viewer(request) -> tuple[bool, bool, Q | None]:
    """(Ignite staff, brand user, the rows a distributor login is held to)."""
    from events.distributor_scope import distributor_rows_q
    from utils.graphql.permissions import (
        _is_admin_access,
        resolve_request_user_access,
    )

    user = getattr(request, "user", None)
    access = await resolve_request_user_access(user, request=request)
    if _is_admin_access(*access):
        return True, False, None
    if access[0] != "client":
        return False, False, None
    own = await sync_to_async(distributor_rows_q)(
        user, lambda ids: Q(request__distributor_id__in=ids)
    )
    return False, True, own


async def visible_activity(info, rows: QuerySet) -> tuple[QuerySet, bool]:
    """(the rows this caller may read, whether they are Ignite staff).

    A brand user loses the ambassador entries, a distributor user also loses
    other distributors' requests, and an ambassador gets nothing."""
    # ``Request.activityLog`` can sit under every request in a list, and those
    # resolvers run side by side, so they share one lookup.
    request = info.context.request
    lookup = getattr(request, "_activity_viewer", None)
    if lookup is None:
        lookup = asyncio.ensure_future(_load_viewer(request))
        request._activity_viewer = lookup
    is_staff, is_brand_user, own_rows = await asyncio.shield(lookup)
    if is_staff:
        return rows, True
    if not is_brand_user:
        return rows.none(), False
    rows = rows.exclude(kind__in=_STAFF_ONLY_KINDS)
    if own_rows is not None:
        rows = rows.filter(own_rows)
    return rows, False


def activity_entry_fields(row: RequestActivityLog, *, is_staff: bool) -> dict:
    """One row as ``RequestActivityLogEntry`` fields. Anyone but staff gets a
    short name, no email and no metadata (it holds names, emails and notes)."""
    from recaps.pdf import client_safe_ba_name

    actor = row.actor_user
    first = getattr(actor, "first_name", None)
    last = getattr(actor, "last_name", None)
    summary = row.summary or ""
    if is_staff:
        name = " ".join(str(part) for part in (first, last) if part)
    else:
        name = client_safe_ba_name(first, last)
        if row.kind == RequestActivityLog.KIND_RECAP_FILED:
            summary = "Recap filed"  # the stored line names the ambassador
    return {
        "uuid": str(row.uuid),
        "kind": row.kind,
        "summary": summary,
        "metadata_json": json.dumps(row.metadata or {}) if is_staff else "{}",
        "actor_email": getattr(actor, "email", None) if is_staff else None,
        "actor_name": name or None,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


# --------------------------------------------------------------------
# Convenience constructors — one per event kind. Keeps callsites in the
# mutation file short and self-documenting.
# --------------------------------------------------------------------


async def log_created(*, request, actor_user) -> None:
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_CREATED,
        summary=f"Request created for {request.retailer_name or request.address or 'venue'}",
    )


async def log_updated(*, request, actor_user, changed_fields=None) -> None:
    fields = list(changed_fields or [])
    summary = (
        "Request updated"
        if not fields
        else "Updated: " + ", ".join(fields[:6]) + ("…" if len(fields) > 6 else "")
    )
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_UPDATED,
        summary=summary,
        metadata={"fields": fields[:20]},
    )


async def log_status_change(
    *, request, actor_user, from_status: str, to_status: str
) -> None:
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_STATUS_CHANGED,
        summary=f"Status: {from_status or '—'} → {to_status or '—'}",
        metadata={"from": from_status, "to": to_status},
    )


async def log_ba_invited(*, request, actor_user, ba_name: str, ba_uuid: str) -> None:
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_BA_INVITED,
        summary=f"Invited {ba_name}",
        metadata={"ambassador_uuid": ba_uuid, "ba_name": ba_name},
    )


async def log_cloned_from(*, request, actor_user, source_request_uuid: str) -> None:
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_CLONED_FROM,
        summary=f"Cloned from {source_request_uuid[:8]}",
        metadata={"source_request_uuid": source_request_uuid},
    )


async def log_recap_filed(
    *, request, actor_user, recap_uuid: str, ba_name: Optional[str] = None
) -> None:
    suffix = f" by {ba_name}" if ba_name else ""
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_RECAP_FILED,
        summary=f"Recap filed{suffix}",
        metadata={"recap_uuid": recap_uuid, "ba_name": ba_name or ""},
    )


async def log_nudge_sent(*, request, actor_user, ba_name: str) -> None:
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_NUDGE_SENT,
        summary=f"Nudged {ba_name} for recap",
        metadata={"ba_name": ba_name},
    )


async def log_attendance_adjusted(
    *,
    request,
    actor_user,
    summary: str,
    metadata: Optional[dict] = None,
) -> None:
    await alog(
        request=request,
        actor_user=actor_user,
        kind=RequestActivityLog.KIND_ATTENDANCE_ADJUSTED,
        summary=summary,
        metadata=metadata or {},
    )
