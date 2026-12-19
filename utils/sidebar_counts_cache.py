"""Short-TTL shared cache for SidebarCountsQuery resolvers.

Stores entries and versioned invalidation counters in Django ``CACHES["default"]``
(shared Redis/Memorystore when ``CACHE_REDIS_URL``/``REDIS_URL`` is configured,
with ``LocMemCache`` fallback locally and in tests). Cloud Run scales from zero
(``--min-instances 0``) with ``WEB_CONCURRENCY=2`` Hypercorn workers, so moving
values off an in-process dict avoids split-brain badge counts across workers.

Correctness guarantee:
  Any ``post_save`` or ``post_delete`` on relevant sidebar models bumps the
  scoped tenant/admin epoch counter in both memory and ``CACHES["default"]``,
  immediately invalidating cached entries so post-mutation refreshes and unit
  tests always read fresh counts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from typing import Any, Callable, TypeVar

from django.conf import settings
from django.core.cache import cache
from django.db.models.signals import post_delete, post_save

logger = logging.getLogger(__name__)
T = TypeVar("T")

_CACHE_PREFIX = "sidebar_counts:v1"
_GLOBAL_EPOCH_KEY = f"{_CACHE_PREFIX}:epoch:global"
_GLOBAL_ADMIN_EPOCH_KEY = f"{_CACHE_PREFIX}:epoch:admin"
_MISS = object()

_LOCK = threading.Lock()
_EPOCH = 0
_GLOBAL_ADMIN_EPOCH = 0
_TENANT_EPOCH: dict[int, int] = {}
_SIGNALS_CONNECTED = False


_IGNORED_SIGNAL_MODELS = frozenset(
    {
        "CronRun",
        "BackendErrorEvent",
        "UsageBucket",
        "AuditLogEntry",
        "RateLimitCounter",
        "Session",
        "WorkspaceAuditLog",
        "LocationPing",
        "PushNotification",
        "WebhookDelivery",
        "McpToolCall",
        "McpThrottle",
        "WalkupRecapDraft",
        "ShiftSms",
        "RegionalAlertDelivery",
        "CheckinFieldIssue",
        "BrandChatTurn",
        "AmbassadorReadLog",
    }
)

# Only models that actually affect sidebar badge counts / tracker status counts
# invalidate sidebar caches. Unrelated saves (User.last_login, RefreshToken,
# PushNotification, AuditLogEntry, AbuseAuditEvent, etc.) are completely ignored.
_SIDEBAR_RELEVANT_MODELS = frozenset(
    {
        "Recap",
        "CustomRecap",
        "CustomFieldValue",
        "CustomRecapFile",
        "RecapFile",
        "RecapFlag",
        "RecapDismissal",
        "Request",
        "RequestStatus",
        "RequestType",
        "Event",
        "EventStatus",
        "EventType",
        "Ambassador",
        "AmbassadorEvent",
        "HoursFlagReview",
        "IgniteStaffingRequest",
        "BrandKitProposal",
        "Invoice",
        "AmbassadorDocument",
        "UserDocument",
        "Tenant",
        "Retailer",
        "State",
        "Location",
    }
)

_SINGLE_TENANT_KEY_PREFIXES = frozenset(
    {
        "tracker_status_counts",
        "sidebar_request_counts",
        "sidebar_alert_candidates",
        "recaps_needs_review",
    }
)


def _ttl_seconds() -> float:
    return float(getattr(settings, "SIDEBAR_COUNTS_CACHE_TTL_SECONDS", 15.0))


def _cached_rel(obj: Any, attr: str) -> Any:
    if obj is None:
        return None
    state = getattr(obj, "_state", None)
    if state is not None:
        fields_cache = getattr(state, "fields_cache", None)
        return fields_cache.get(attr) if fields_cache else None
    return getattr(obj, attr, None)


def _resolve_instance_tenant_id(sender: Any, instance: Any) -> int | None:
    if instance is None:
        return None
    sender_name = (
        getattr(sender, "__name__", "")
        if sender is not None
        else type(instance).__name__
    )
    if sender_name == "Tenant":
        pk = getattr(instance, "pk", None) or getattr(instance, "id", None)
        return int(pk) if pk else None

    tid = getattr(instance, "tenant_id", None)
    if tid:
        return int(tid)

    tenant = _cached_rel(instance, "tenant")
    if tenant is not None:
        pk = getattr(tenant, "pk", None) or getattr(tenant, "id", None)
        if pk:
            return int(pk)

    for rel_name in ("custom_recap", "event", "request"):
        parent = _cached_rel(instance, rel_name)
        if parent is not None and getattr(parent, "tenant_id", None):
            return int(parent.tenant_id)

    recap = _cached_rel(instance, "recap")
    if recap is not None:
        ev = _cached_rel(recap, "event")
        if ev is not None and getattr(ev, "tenant_id", None):
            return int(ev.tenant_id)

    return None


def _key_tenant_scope(key: tuple[Any, ...]) -> frozenset[int] | None:
    """Return the tenant IDs this cache key depends on, or ``None`` for global/admin keys."""
    if not key:
        return None
    prefix = key[0]
    if prefix in _SINGLE_TENANT_KEY_PREFIXES and len(key) >= 2:
        tid = key[1]
        return frozenset((int(tid),)) if tid is not None else None
    if prefix == "pending_walkup_count" and len(key) >= 2 and isinstance(key[1], tuple):
        scope_kind = key[1][0] if len(key[1]) >= 2 else None
        scope_val = key[1][1] if len(key[1]) >= 2 else None
        if scope_kind == "admin":
            return frozenset((int(scope_val),)) if scope_val is not None else None
        if scope_kind == "allowed" and isinstance(scope_val, (tuple, list, set, frozenset)):
            return frozenset(int(t) for t in scope_val if t is not None)
    return None


def _tenant_epoch_key(tid: int) -> str:
    return f"{_CACHE_PREFIX}:epoch:tenant:{tid}"


def _bump_shared_epoch(cache_key: str) -> None:
    try:
        cache.add(cache_key, 0, timeout=None)
        cache.incr(cache_key)
    except ValueError:
        try:
            current = int(cache.get(cache_key, 0) or 0)
            cache.set(cache_key, current + 1, timeout=None)
        except Exception:  # noqa: BLE001
            logger.debug("sidebar_counts_cache epoch bump skipped key=%s", cache_key)
    except Exception:  # noqa: BLE001
        logger.debug("sidebar_counts_cache epoch bump skipped key=%s", cache_key)


def _read_shared_epoch(cache_key: str) -> int:
    try:
        return int(cache.get(cache_key, 0) or 0)
    except Exception:  # noqa: BLE001
        return 0


def _epoch_snapshot(scope: frozenset[int] | None) -> tuple[Any, ...]:
    with _LOCK:
        local_global = _EPOCH
        local_admin = _GLOBAL_ADMIN_EPOCH
        local_tenants = (
            tuple((tid, _TENANT_EPOCH.get(tid, 0)) for tid in sorted(scope))
            if scope is not None
            else ()
        )
    shared_global = _read_shared_epoch(_GLOBAL_EPOCH_KEY)
    if scope is None:
        shared_admin = _read_shared_epoch(_GLOBAL_ADMIN_EPOCH_KEY)
        return (local_global, shared_global, local_admin, shared_admin)
    shared_tenants = tuple(
        (tid, _read_shared_epoch(_tenant_epoch_key(tid))) for tid in sorted(scope)
    )
    return (local_global, shared_global, local_tenants, shared_tenants)


def _build_cache_key(key: tuple[Any, ...], epoch: tuple[Any, ...]) -> str:
    payload = json.dumps({"k": key, "e": epoch}, sort_keys=True, default=str)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:28]
    prefix = str(key[0]) if key else "default"
    return f"{_CACHE_PREFIX}:val:{prefix}:{digest}"


def invalidate_sidebar_counts(
    *_args: Any, tenant_id: int | None = None, **kwargs: Any
) -> None:
    """Invalidate sidebar counts, scoped to ``tenant_id`` + global admin keys when known."""
    sender = kwargs.get("sender")
    if sender is not None:
        sender_name = getattr(sender, "__name__", "")
        if (
            sender_name in _IGNORED_SIGNAL_MODELS
            or sender_name not in _SIDEBAR_RELEVANT_MODELS
        ):
            return
        tid = (
            int(tenant_id)
            if tenant_id is not None
            else _resolve_instance_tenant_id(sender, kwargs.get("instance"))
        )
    else:
        tid = int(tenant_id) if tenant_id is not None else None

    global _EPOCH, _GLOBAL_ADMIN_EPOCH
    with _LOCK:
        if tid is not None:
            _TENANT_EPOCH[tid] = _TENANT_EPOCH.get(tid, 0) + 1
            _GLOBAL_ADMIN_EPOCH += 1
        else:
            _EPOCH += 1
            _GLOBAL_ADMIN_EPOCH += 1

    if tid is not None:
        _bump_shared_epoch(_tenant_epoch_key(tid))
        _bump_shared_epoch(_GLOBAL_ADMIN_EPOCH_KEY)
    else:
        _bump_shared_epoch(_GLOBAL_EPOCH_KEY)
        _bump_shared_epoch(_GLOBAL_ADMIN_EPOCH_KEY)


def _ensure_signals_connected() -> None:
    global _SIGNALS_CONNECTED
    if _SIGNALS_CONNECTED:
        return
    with _LOCK:
        if _SIGNALS_CONNECTED:
            return
        post_save.connect(
            invalidate_sidebar_counts,
            dispatch_uid="sidebar_counts_invalidate_any_save",
        )
        post_delete.connect(
            invalidate_sidebar_counts,
            dispatch_uid="sidebar_counts_invalidate_any_delete",
        )
        _SIGNALS_CONNECTED = True


def cached_sidebar_value(key: tuple[Any, ...], compute: Callable[[], T]) -> T:
    """Return cached ``compute()`` value if fresh and un-invalidated."""
    _ensure_signals_connected()
    ttl = _ttl_seconds()
    if ttl <= 0:
        return compute()

    scope = _key_tenant_scope(key)
    epoch = _epoch_snapshot(scope)
    cache_key = _build_cache_key(key, epoch)
    try:
        hit = cache.get(cache_key, _MISS)
    except Exception:  # noqa: BLE001
        hit = _MISS
    if hit is not _MISS:
        return hit  # type: ignore[return-value]

    val = compute()
    if _epoch_snapshot(scope) == epoch:
        try:
            cache.set(cache_key, val, timeout=ttl)
        except Exception:  # noqa: BLE001
            logger.debug("sidebar_counts_cache write skipped key=%s", cache_key)
    return val
