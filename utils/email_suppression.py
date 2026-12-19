"""Durable email bounce & complaint suppression list (zero DB migrations).

Resend sends ``email.bounced`` and ``email.complained`` webhooks via Svix.
Hard/permanent bounces and spam complaints are recorded in
``utils.abuse.models.AuditLogEntry`` (``tenant_id=None``,
``kind="email_suppression"``) and cached in Django's default cache under
``email_suppressed:<sha256>`` so outbound mail hot paths incur zero extra DB
queries during bursts.

All read checks fail OPEN (``False``) on cache or database errors so a
transient infrastructure blip never breaks transactional mail delivery.
"""

from __future__ import annotations

import hashlib
import logging
from email.utils import parseaddr
from typing import Any

from django.core.cache import cache

logger = logging.getLogger(__name__)

SUPPRESSION_KIND = "email_suppression"
EVENT_BOUNCED = "email.bounced"
EVENT_COMPLAINED = "email.complained"
EVENT_UNSUPPRESSED = "email.unsuppressed"

_SUPPRESSING_EVENTS = frozenset({EVENT_BOUNCED, EVENT_COMPLAINED})
_SOFT_BOUNCE_TYPES = frozenset({"transient", "soft", "soft_bounce", "temporary"})

_CACHE_TTL_SUPPRESSED = 3600
_CACHE_TTL_ALLOWED = 300


def normalize_email(email: str | None) -> str:
    """Return a normalized lowercase address, or ``""`` if invalid/blank."""
    raw = (email or "").strip()
    if not raw:
        return ""
    addr = parseaddr(raw)[1] if "<" in raw else raw
    addr = (addr or "").strip().lower()
    if "@" not in addr:
        return ""
    local, _, domain = addr.rpartition("@")
    if not local or not domain:
        return ""
    return addr[:254]


def _email_domain(normalized_email: str) -> str:
    if "@" not in normalized_email:
        return ""
    return normalized_email.rsplit("@", 1)[-1]


def suppression_cache_key(email: str) -> str:
    """Deterministic cache key ``email_suppressed:<sha256>``."""
    normalized = normalize_email(email) or (email or "").strip().lower()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"email_suppressed:{digest}"


def _cache_get_suppressed(cache_key: str) -> bool | None:
    try:
        val = cache.get(cache_key)
    except Exception:
        return None
    if val is None:
        return None
    return bool(val)


def _cache_set_suppressed(cache_key: str, suppressed: bool) -> None:
    try:
        cache.set(
            cache_key,
            bool(suppressed),
            timeout=_CACHE_TTL_SUPPRESSED if suppressed else _CACHE_TTL_ALLOWED,
        )
    except Exception:
        logger.warning(
            "Failed caching email suppression state for key=%s",
            cache_key,
            exc_info=True,
        )


def is_email_suppressed(email: str) -> bool:
    """True when ``email`` is currently suppressed due to hard bounce/complaint.

    Checks Django's cache first, then falls back to the latest
    ``AuditLogEntry`` for that address. Fails OPEN (``False``) on any DB/cache
    error so outbound mail never crashes.
    """
    normalized = normalize_email(email)
    if not normalized:
        return False

    cache_key = suppression_cache_key(normalized)
    cached = _cache_get_suppressed(cache_key)
    if cached is not None:
        return cached

    try:
        from utils.abuse.models import AuditLogEntry

        latest_op = (
            AuditLogEntry.objects.filter(
                kind=SUPPRESSION_KIND,
                user_email=normalized,
            )
            .order_by("-created_at", "-id")
            .values_list("operation", flat=True)
            .first()
        )
    except Exception as exc:
        logger.debug(
            "Email suppression lookup failed open for domain=%s: %s",
            _email_domain(normalized),
            exc,
        )
        return False

    suppressed = latest_op in _SUPPRESSING_EVENTS
    _cache_set_suppressed(cache_key, suppressed)
    return suppressed


def record_email_suppression(
    email: str,
    *,
    event_type: str,
    reason: str = "",
    bounce_type: str = "",
    svix_id: str = "",
) -> bool:
    """Durably suppress an email address for a hard bounce or complaint.

    Skips transient/soft bounces (when ``bounce_type`` is ``"Transient"`` or
    ``"Soft"``) and returns ``False``. Returns ``True`` when the address is
    suppressed.
    """
    normalized = normalize_email(email)
    if not normalized:
        return False

    event = (event_type or "").strip().lower()
    if event not in _SUPPRESSING_EVENTS:
        return False

    btype = (bounce_type or "").strip()
    if event == EVENT_BOUNCED and btype.lower() in _SOFT_BOUNCE_TYPES:
        logger.info(
            "Resend soft/transient bounce ignored (not suppressed) domain=%s bounce_type=%s",
            _email_domain(normalized),
            btype,
        )
        return False

    clean_reason = (reason or "").strip()[:500]
    clean_svix_id = (svix_id or "").strip()[:128]
    cache_key = suppression_cache_key(normalized)

    from utils.abuse.models import AuditLogEntry

    if clean_svix_id:
        latest = (
            AuditLogEntry.objects.filter(
                kind=SUPPRESSION_KIND,
                user_email=normalized,
            )
            .order_by("-created_at", "-id")
            .only("operation", "params")
            .first()
        )
        if (
            latest is not None
            and latest.operation == event
            and isinstance(latest.params, dict)
            and latest.params.get("svix_id") == clean_svix_id
        ):
            _cache_set_suppressed(cache_key, True)
            return True

    AuditLogEntry.objects.create(
        tenant_id=None,
        user=None,
        user_email=normalized,
        is_admin=False,
        kind=SUPPRESSION_KIND,
        operation=event,
        params={
            "email": normalized,
            "reason": clean_reason,
            "bounce_type": btype[:64],
            "svix_id": clean_svix_id,
        },
        success=True,
        detail=(clean_reason or btype or event)[:500],
    )
    _cache_set_suppressed(cache_key, True)
    logger.info(
        "Email suppressed event=%s domain=%s bounce_type=%s",
        event,
        _email_domain(normalized),
        btype or "-",
    )
    return True


def unsuppress_email(email: str, *, actor: Any = None) -> bool:
    """Clear suppression for ``email`` and record an audit trail entry."""
    normalized = normalize_email(email)
    if not normalized:
        return False

    from utils.abuse.models import AuditLogEntry

    actor_user = actor if getattr(actor, "pk", None) else None
    actor_email = (getattr(actor, "email", "") or "").strip().lower()[:254]
    is_admin = bool(
        getattr(actor, "is_staff", False) or getattr(actor, "is_superuser", False)
    )

    AuditLogEntry.objects.create(
        tenant_id=None,
        user=actor_user,
        user_email=normalized,
        is_admin=is_admin,
        kind=SUPPRESSION_KIND,
        operation=EVENT_UNSUPPRESSED,
        params={
            "email": normalized,
            "actor_id": getattr(actor_user, "pk", None),
            "actor_email": actor_email,
        },
        success=True,
        detail="Unsuppressed",
    )
    _cache_set_suppressed(suppression_cache_key(normalized), False)
    logger.info(
        "Email unsuppressed domain=%s actor_id=%s",
        _email_domain(normalized),
        getattr(actor_user, "pk", None),
    )
    return True


def filter_suppressed_recipients(
    emails: list[str] | None,
) -> tuple[list[str], list[str]]:
    """Split ``emails`` into ``(kept, dropped)`` preserving input order.

    Uses a single batched cache lookup plus at most one batched DB query for
    cache misses, failing OPEN on any DB/cache error.
    """
    if not emails:
        return [], []

    normalized_pairs: list[tuple[str, str]] = [
        (raw, normalize_email(raw)) for raw in emails
    ]
    unique_norm = list({norm for _, norm in normalized_pairs if norm})
    if not unique_norm:
        return list(emails), []

    key_by_norm = {norm: suppression_cache_key(norm) for norm in unique_norm}
    status_by_norm: dict[str, bool] = {}

    try:
        cached_map = cache.get_many(list(key_by_norm.values()))
    except Exception:
        cached_map = {}

    misses: list[str] = []
    for norm, ckey in key_by_norm.items():
        if ckey in cached_map and cached_map[ckey] is not None:
            status_by_norm[norm] = bool(cached_map[ckey])
        else:
            misses.append(norm)

    if misses:
        try:
            from utils.abuse.models import AuditLogEntry

            latest_by_email: dict[str, str] = {}
            for row_email, row_op in (
                AuditLogEntry.objects.filter(
                    kind=SUPPRESSION_KIND,
                    user_email__in=misses,
                )
                .order_by("-created_at", "-id")
                .values_list("user_email", "operation")
            ):
                latest_by_email.setdefault(row_email, row_op)

            for norm in misses:
                suppressed = latest_by_email.get(norm) in _SUPPRESSING_EVENTS
                status_by_norm[norm] = suppressed
                _cache_set_suppressed(key_by_norm[norm], suppressed)
        except Exception as exc:
            logger.debug(
                "Batch email suppression lookup failed open count=%s: %s",
                len(misses),
                exc,
            )
            for norm in misses:
                status_by_norm[norm] = False

    kept: list[str] = []
    dropped: list[str] = []
    for raw, norm in normalized_pairs:
        if norm and status_by_norm.get(norm, False):
            dropped.append(raw)
        else:
            kept.append(raw)
    return kept, dropped


def list_suppressed_emails(limit: int = 100) -> list[dict[str, Any]]:
    """Return currently-suppressed addresses ordered newest first.

    Reads the latest ``AuditLogEntry(kind="email_suppression")`` per normalized
    address and returns only addresses whose newest status is a bounce or
    complaint (unsuppressed addresses are omitted).
    """
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 100
    if cap <= 0:
        return []
    cap = min(cap, 500)

    try:
        from utils.abuse.models import AuditLogEntry

        rows = (
            AuditLogEntry.objects.filter(kind=SUPPRESSION_KIND)
            .order_by("-created_at", "-id")
            .only("id", "user_email", "operation", "params", "detail", "created_at")
        )
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for row in rows:
            params = row.params if isinstance(row.params, dict) else {}
            addr = normalize_email(row.user_email or params.get("email"))
            if not addr or addr in seen:
                continue
            seen.add(addr)
            if row.operation not in _SUPPRESSING_EVENTS:
                continue
            created_at = getattr(row, "created_at", None)
            suppressed_at = (
                created_at.isoformat()
                if hasattr(created_at, "isoformat")
                else (str(created_at) if created_at else "")
            )
            results.append(
                {
                    "email": addr,
                    "event_type": str(row.operation or ""),
                    "reason": str(params.get("reason") or row.detail or ""),
                    "bounce_type": str(params.get("bounce_type") or ""),
                    "suppressed_at": suppressed_at,
                    "svix_id": str(params.get("svix_id") or ""),
                }
            )
            if len(results) >= cap:
                break
        return results
    except Exception as exc:
        logger.debug("list_suppressed_emails failed open: %s", exc)
        return []


def count_suppressed_emails() -> int:
    """Return the total count of currently-suppressed email addresses."""
    try:
        from utils.abuse.models import AuditLogEntry

        seen: set[str] = set()
        count = 0
        for row_email, row_op in (
            AuditLogEntry.objects.filter(kind=SUPPRESSION_KIND)
            .order_by("-created_at", "-id")
            .values_list("user_email", "operation")
        ):
            addr = normalize_email(row_email)
            if not addr or addr in seen:
                continue
            seen.add(addr)
            if row_op in _SUPPRESSING_EVENTS:
                count += 1
        return count
    except Exception as exc:
        logger.debug("count_suppressed_emails failed open: %s", exc)
        return 0
