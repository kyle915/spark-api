"""High-level push delivery for spark-mobile.

The low-level Expo client is in ``utils/expo_push.py``. This module
provides ``send_push_to_user`` — the canonical entry point any caller
elsewhere in spark-api should use to deliver a notification. It:

  1. Pulls all active ``PushDevice`` rows for the user.
  2. Builds one ``ExpoPushMessage`` per device, with Android channel
     defaulted to "default" (matches the channel registered by
     spark-mobile in ``src/lib/push.ts``).
  3. Sends via the Expo relay.
  4. Reads back the tickets and deactivates any token that came back
     ``DeviceNotRegistered`` — the mobile client will re-register on
     next launch and we'll get a fresh token.

Best-effort by design: failures are logged but never raised to the
caller. A failed push must not break the request that triggered it
(e.g. clock-in shouldn't fail because the Expo relay is having a
bad day).

Usage::

    from ambassadors.push import send_push_to_user

    await send_push_to_user(
        user,
        title="Your shift starts in 15 minutes",
        body="Live Nation · Houston Pavilion",
        data={"screen": "shifts", "shiftId": str(shift.uuid)},
    )
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.db import connections
from django.utils import timezone

from utils.mobile_app import mobile_app_enabled
from utils.outbound import block_if_suppressed
from utils.expo_push import (
    ExpoPushClient,
    ExpoPushError,
    ExpoPushMessage,
    expo_push_client,
)

from .models import PushDevice

logger = logging.getLogger(__name__)
User = get_user_model()

# Matches Notifications.setNotificationChannelAsync("default", ...) in
# spark-mobile/src/lib/push.ts. If we ever ship a channel-per-category
# (shifts, recap, payroll) the mobile side needs to register them too.
DEFAULT_ANDROID_CHANNEL = "default"


def _close_thread_connections() -> None:
    """Close every Django DB connection held by the CURRENT thread.

    Load-bearing for push sends: their DB work runs on asgiref's shared
    single-thread executor (see ``_send_push_to_user_sync``), a long-lived
    thread Django's request_started/request_finished cleanup never reaches
    — those signals fire on the ASGI event-loop thread and connections are
    thread-local. CONN_MAX_AGE recycling and CONN_HEALTH_CHECKS only run
    off those signals too, so the executor thread's connection is opened
    once and never validated. When Cloud SQL drops it for idleness, the
    wrapper keeps the dead psycopg handle and every query fails with
    ``OperationalError: the connection is closed`` until the whole Cloud
    Run instance recycles (the shift-confirmation cron paged on this 215
    times, 2026-07). Closing around each use keeps that thread's
    connection perpetually fresh.
    """
    for conn in connections.all(initialized_only=True):
        try:
            conn.close()
        except Exception:
            logger.debug("Failed closing DB connection during push send", exc_info=True)


def _db_sync(func):
    """``sync_to_async`` (thread-sensitive) wrapper with connection hygiene.

    Use for every ORM touch inside the async send path so none of them can
    inherit a stale connection from the long-lived executor thread.
    """

    @sync_to_async
    def _inner(*args, **kwargs):
        _close_thread_connections()
        try:
            return func(*args, **kwargs)
        finally:
            _close_thread_connections()

    return _inner


def _record_push_notification(
    user_id: int,
    title: str,
    body: str,
    data: "dict[str, Any] | None",
) -> None:
    """Best-effort: persist an in-app record of this push for the inbox.

    Logged regardless of device reachability, so the BA's Notifications inbox
    reflects everything we sent (push delivery itself is fire-and-forget and
    keeps no history). Never raises into the caller. Plain sync — call via
    ``_db_sync`` so it never runs on a stale executor-thread connection.
    """
    from .models import PushNotification

    kind = ""
    if isinstance(data, dict):
        kind = str(data.get("kind") or data.get("screen") or "")[:64]
    PushNotification.objects.create(
        user_id=user_id,
        title=(title or "")[:255],
        body=body or "",
        data=data if isinstance(data, dict) else None,
        kind=kind,
    )


# Discretionary push categories the BA can mute (PushPreference). Everything
# not resolved here is transactional (you got booked, your shift was
# cancelled, an applicant decision, …) and ALWAYS sends. Resolution leans on
# the payload fields each sender already sets — `type` for shift offers,
# `kind` for chat/pay/gigs/checklist, `screen` for reminders/pay fallbacks.
def _push_category(data: "dict[str, Any] | None") -> "str | None":
    """Map a push ``data`` payload to a mutable preference category, or None.

    None means "not a discretionary category" → never gated.
    """
    if not isinstance(data, dict):
        return None
    type_ = str(data.get("type") or "").strip().lower()
    kind = str(data.get("kind") or "").strip().lower()
    screen = str(data.get("screen") or "").strip().lower()

    if type_ == "shift_offer":
        return "shift_offers"
    if kind == "chat" or screen == "chat":
        return "chat"
    if kind == "payment" or screen == "earnings":
        return "pay"
    if kind in {"new_gig_nearby", "new_gig", "gig_digest", "job_digest", "open_shift"}:
        return "gigs"
    if (
        kind in {"activation_reminder", "recap_nudge", "recap_reminder", "pre_shift_checklist"}
        or screen == "recap"
    ):
        return "reminders"
    return None


def _is_push_category_muted(user_id: int, category: str) -> bool:
    """True when the user has explicitly turned this category off.

    Missing PushPreference row → all categories on (returns False).
    Plain sync — call via ``_db_sync``.
    """
    from .models import PushPreference

    pref = PushPreference.objects.filter(user_id=user_id).first()
    if pref is None:
        return False
    return not bool(getattr(pref, category, True))


async def send_push_to_user(
    user: "User | int",
    *,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
    sound: str | None = "default",
    badge: int | None = None,
    priority: str | None = "high",
    client: ExpoPushClient | None = None,
) -> int:
    """Send a push to every active device registered to the user.

    Returns the number of tickets the Expo relay reported as ``ok``.
    Errors are swallowed and logged — see module docstring.

    ``user`` accepts either a User instance or a primary key, so callers
    don't need to fetch the user just to push.
    """
    user_id = user.pk if hasattr(user, "pk") else int(user)
    client = client or expo_push_client
    if block_if_suppressed("push", title):
        return 0

    # Log the in-app record FIRST, before the device check — the BA's
    # Notifications inbox should reflect everything we sent even when no device
    # is currently reachable. Best-effort: a logging failure never blocks send.
    try:
        await _db_sync(_record_push_notification)(user_id, title, body, data)
    except Exception:
        logger.warning(
            "failed to record push notification for user_id=%s", user_id, exc_info=True
        )

    # No phone to reach while the app is retired. The record above still feeds
    # the notification bell on the web.
    if not mobile_app_enabled():
        return 0

    # Respect the BA's push opt-outs for discretionary categories. The inbox
    # record above is already written, so muting silences the banner without
    # losing history. Best-effort: a preference lookup failure must never
    # block a send (fail open).
    try:
        category = _push_category(data)
        if category and await _db_sync(_is_push_category_muted)(user_id, category):
            logger.info(
                "push suppressed by preference user_id=%s category=%s", user_id, category
            )
            return 0
    except Exception:
        logger.warning(
            "push preference check failed for user_id=%s", user_id, exc_info=True
        )

    devices = await _db_sync(
        lambda: list(
            PushDevice.objects.filter(user_id=user_id, is_active=True).only(
                "id", "token", "platform"
            )
        )
    )()
    if not devices:
        return 0

    messages = [
        ExpoPushMessage(
            to=d.token,
            title=title,
            body=body,
            data=data,
            sound=sound,
            badge=badge,
            channel_id=DEFAULT_ANDROID_CHANNEL if d.platform == "android" else None,
            priority=priority,
        )
        for d in devices
    ]

    try:
        tickets = await client.send(messages)
    except ExpoPushError as exc:
        logger.warning("expo push relay failed for user_id=%s: %s", user_id, exc)
        return 0
    except Exception:
        # Best-effort: callers leave rows unstamped and retry on the next
        # run. WARNING, not exception — a relay hiccup must not page the
        # error monitor once per BA per run.
        logger.warning(
            "unexpected expo push failure for user_id=%s", user_id, exc_info=True
        )
        return 0

    now = timezone.now()
    invalid_ids: list[int] = []
    used_ids: list[int] = []
    ok_count = 0

    for device, ticket in zip(devices, tickets):
        if ticket.ok:
            ok_count += 1
            used_ids.append(device.id)
        elif ticket.is_invalid_token:
            invalid_ids.append(device.id)
        else:
            logger.warning(
                "expo push ticket error user_id=%s token=%s code=%s message=%s",
                user_id,
                device.token[:12],
                ticket.error_code,
                ticket.message,
            )

    def mark_devices():
        if invalid_ids:
            PushDevice.objects.filter(id__in=invalid_ids).update(is_active=False)
        if used_ids:
            PushDevice.objects.filter(id__in=used_ids).update(last_used_at=now)

    try:
        await _db_sync(mark_devices)()
    except Exception:
        # Don't let bookkeeping failures hide the push outcome — and don't
        # page the error monitor for them either (best-effort by design).
        logger.warning(
            "failed to update PushDevice rows after send", exc_info=True
        )

    return ok_count


# ---------------------------------------------------------------------------
# RQ-friendly entry points
# ---------------------------------------------------------------------------
#
# RQ workers are sync. The helpers below let any caller — signals,
# mutations, the recap nudge cron — enqueue a push without awaiting
# anything themselves.


async def send_silent_update_check_push(
    *,
    client: ExpoPushClient | None = None,
) -> tuple[int, int]:
    """Broadcast a silent (no alert/sound/banner) push to EVERY active
    device, telling spark-mobile to run its background OTA-update check
    (see spark-mobile ``src/lib/backgroundUpdateTask.ts``).

    Unlike ``send_push_to_user`` this is not tied to any one user or event —
    it's an operational nudge, not user-facing content, so it deliberately
    skips the Notifications-inbox record and the per-category mute check.

    Returns ``(ok_count, total_count)``. Best-effort per device: a bad
    ticket for one device never blocks the rest.
    """
    if not mobile_app_enabled():
        return 0, 0
    client = client or expo_push_client

    devices = await _db_sync(
        lambda: list(PushDevice.objects.filter(is_active=True).only("id", "token", "platform"))
    )()
    if not devices:
        return (0, 0)

    messages = [
        ExpoPushMessage(
            to=d.token,
            title=None,
            body=None,
            sound=None,
            data={"type": "ota_check"},
            priority="high",
            # iOS: wakes the app in the background to run the registered
            # TaskManager task even with no visible alert. Expo's relay
            # only applies this when bridging to APNs — harmless on Android.
            extra={"_contentAvailable": True},
        )
        for d in devices
    ]

    try:
        tickets = await client.send(messages)
    except ExpoPushError as exc:
        logger.warning("expo push relay failed for silent update-check broadcast: %s", exc)
        return (0, len(devices))
    except Exception:
        logger.warning(
            "unexpected expo push failure for silent update-check broadcast",
            exc_info=True,
        )
        return (0, len(devices))

    now = timezone.now()
    invalid_ids: list[int] = []
    used_ids: list[int] = []
    ok_count = 0

    for device, ticket in zip(devices, tickets):
        if ticket.ok:
            ok_count += 1
            used_ids.append(device.id)
        elif ticket.is_invalid_token:
            invalid_ids.append(device.id)
        else:
            logger.warning(
                "expo push ticket error (update-check broadcast) token=%s code=%s message=%s",
                device.token[:12],
                ticket.error_code,
                ticket.message,
            )

    def mark_devices():
        if invalid_ids:
            PushDevice.objects.filter(id__in=invalid_ids).update(is_active=False)
        if used_ids:
            PushDevice.objects.filter(id__in=used_ids).update(last_used_at=now)

    try:
        await _db_sync(mark_devices)()
    except Exception:
        logger.warning(
            "failed to update PushDevice rows after update-check broadcast",
            exc_info=True,
        )

    return (ok_count, len(devices))


def _send_push_to_user_sync(
    user_id: int,
    *,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
    sound: str | None = "default",
    badge: int | None = None,
    priority: str | None = "high",
) -> int:
    """Sync wrapper for the async push send.

    Safe to call from ANY context: a plain sync RQ worker, an async GraphQL
    resolver's inline fallback, a sync Django view running under ASGI, or
    inside a ``sync_to_async`` block.

    It ALWAYS drives the coroutine on a fresh, dedicated thread (its own clean
    event loop) — never on the calling thread. This is deliberate and load-
    bearing:

    Under ASGI (Cloud Run), Django runs sync views — and ``sync_to_async``
    bodies — on asgiref's *thread-sensitive* executor thread, which has no
    running event loop. The old code detected "no running loop" and called
    ``asyncio.run()`` directly on that thread. But ``send_push_to_user`` then
    ``await``s ``_record_push_notification``, a ``thread_sensitive=True``
    ``sync_to_async`` DB write, which asgiref routes back to that SAME
    thread-sensitive thread — the one now blocked inside ``asyncio.run()``.
    Result: deadlock until Cloud Run's ~300s request timeout (504). It only
    bit when the target user had a registered push device (recap-nudge cron,
    extension decisions, etc.).

    A fresh thread starts with no asgiref thread-local, so the nested
    ``thread_sensitive`` write falls back to asgiref's shared single-thread
    executor (a *different* thread) and completes — no deadlock from any
    caller. This is the same dedicated-thread path that already worked in prod
    for the inline async fallback (#820).

    That shared executor thread is immortal, so its Django DB connection is
    never touched by request-boundary cleanup and goes stale between cron
    runs — every ORM call inside the send therefore goes through
    ``_db_sync``, which closes the thread's connections around each use
    (see ``_close_thread_connections``).
    """

    def _run() -> int:
        return asyncio.run(
            send_push_to_user(
                user_id,
                title=title,
                body=body,
                data=data,
                sound=sound,
                badge=badge,
                priority=priority,
            )
        )

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(_run).result()


def enqueue_push(
    user_id: int,
    *,
    title: str,
    body: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Enqueue a push to be sent ASAP via RQ. Best-effort.

    Falls back to running the send inline if the queue (Redis) is
    unreachable — same posture as utils/mailer.send().
    """
    from django.conf import settings

    if not getattr(settings, "PUSH_ENABLED", True):
        # Tests/dev: the inline fallback's dedicated-thread asyncio.run
        # deadlocks against pytest's blocked main event loop (asgiref
        # main-thread executor). Prod (DEBUG=false) is unaffected.
        logger.debug("PUSH_ENABLED=false — dropping push to user_id=%s", user_id)
        return
    if block_if_suppressed("push", title):
        return
    try:
        from utils.queues import Queues

        Queues().default.add(
            _send_push_to_user_sync,
            user_id,
            title=title,
            body=body,
            data=data,
        )
    except Exception as exc:
        logger.warning(
            "push queue unreachable (%s); sending inline to user_id=%s", exc, user_id
        )
        try:
            _send_push_to_user_sync(user_id, title=title, body=body, data=data)
        except Exception:
            # Best-effort, like every other push path in this module:
            # WARNING, not exception — a failed inline fallback must not
            # page the error monitor (the 2026-08 stale-executor-connection
            # bug surfaced here as OperationalError:ambassadors.push:
            # enqueue_push).
            logger.warning(
                "inline push fallback failed for user_id=%s", user_id, exc_info=True
            )


# NOTE: the django-rq future-dated schedulers that used to live here
# (schedule_push_at for the pre-shift checklist + activation reminder, and
# schedule_recap_nudge_at for the recap nudge) have all been REMOVED. They
# scheduled per-shift pushes via `scheduler.enqueue_at(...)`, but there is
# no rqscheduler running in prod, so every future-dated job was silently
# dropped and never fired. All three timed pushes are now wall-clock crons
# that send inline (no worker), each deduped via an AmbassadorEvent.*_sent_at
# stamp:
#   - activation reminder → events/management/commands/send_activation_reminders.py
#       (/internal/cron/activation-reminders)
#   - pre-shift checklist → events/management/commands/send_pre_shift_checklists.py
#       (/internal/cron/pre-shift-checklists)
#   - recap nudge → recaps/management/commands/send_recap_nudges.py
#       (/internal/cron/recap-nudges)
# `enqueue_push` (immediate sends, with an inline fallback when Redis is
# down) remains the live path for shift offers and other event-driven
# pushes. Do NOT re-introduce a future-dated scheduler here — it won't fire.
