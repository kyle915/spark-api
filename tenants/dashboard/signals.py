"""
Django signals for dashboard cache invalidation.

This module handles automatic cache invalidation when models change
that affect dashboard queries.
"""
import logging

from django.contrib.auth import get_user_model
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.core.cache import cache

from events import models as event_models
from jobs import models as job_models
from ambassadors import models as ambassador_models
from recaps import models as recap_models
from tenants import models as tenant_models

logger = logging.getLogger(__name__)

# Active dashboard cache namespaces read by tenants/dashboard/queries.py
# and recaps/report_cache.py.
ACTIVE_DASHBOARD_NAMESPACES: tuple[str, ...] = (
    "event_dashboard",
    "event_dashboard_filter_options",
    "recap_dashboard",
    "recap_dashboard_filter_options",
)


def _invalidate_dashboard_cache(
    tenant_id: int | None,
    query_names: list[str] | tuple[str, ...],
) -> None:
    """
    Invalidate dashboard cache for specific queries for BOTH the affected
    tenant AND global tenant ``0`` (used by admin/filter-options cache keys).

    Since Django's default cache doesn't support wildcard deletion,
    we use a version-based approach: increment a version number
    that's part of the cache key.
    """
    target_tids = {0}
    if tenant_id:
        try:
            target_tids.add(int(tenant_id))
        except (TypeError, ValueError):
            pass

    try:
        for tid in target_tids:
            for query_name in query_names:
                version_key = f"dashboard:version:{query_name}:{tid}"
                current_version = cache.get(version_key, 0)
                cache.set(version_key, int(current_version or 0) + 1, timeout=None)
    except Exception:  # noqa: BLE001 — never block model writes on transient cache errors
        logger.warning(
            "Dashboard cache invalidation failed tenant=%s", tenant_id, exc_info=True
        )


def _resolve_recap_tenant_id(instance) -> int | None:
    """Resolve tenant_id for a legacy Recap (tenant lives on instance.event)."""
    direct = getattr(instance, "tenant_id", None)
    if direct:
        return int(direct)
    state = getattr(instance, "_state", None)
    fields_cache = getattr(state, "fields_cache", None)
    if isinstance(fields_cache, dict) and "event" in fields_cache:
        cached_event = fields_cache["event"]
        if cached_event is not None and getattr(cached_event, "tenant_id", None):
            return int(cached_event.tenant_id)
    event_id = getattr(instance, "event_id", None)
    if event_id:
        try:
            tid = (
                event_models.Event.objects.filter(pk=event_id)
                .values_list("tenant_id", flat=True)
                .first()
            )
            if tid:
                return int(tid)
        except Exception:  # noqa: BLE001
            return None
    return None


@receiver([post_save, post_delete], sender=event_models.Event)
def invalidate_cache_on_event_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when Event is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=event_models.Request)
def invalidate_cache_on_request_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when Request is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=job_models.Job)
def invalidate_cache_on_job_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when Job is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=ambassador_models.AmbassadorEvent)
def invalidate_cache_on_ambassador_event_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when AmbassadorEvent is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=job_models.AmbassadorJob)
def invalidate_cache_on_ambassador_job_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when AmbassadorJob is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=recap_models.Recap)
def invalidate_cache_on_recap_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when legacy Recap is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        _resolve_recap_tenant_id(instance),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=recap_models.CustomRecap)
def invalidate_cache_on_custom_recap_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when CustomRecap is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=tenant_models.Goal)
def invalidate_cache_on_goal_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when Goal is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=event_models.RequestStatus)
def invalidate_cache_on_request_status_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when RequestStatus is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver([post_save, post_delete], sender=event_models.EventStatus)
def invalidate_cache_on_event_status_change(sender, instance, **kwargs):
    """Invalidate dashboard caches when EventStatus is created, updated, or deleted."""
    _invalidate_dashboard_cache(
        getattr(instance, "tenant_id", None),
        ACTIVE_DASHBOARD_NAMESPACES,
    )


@receiver(post_save, sender=tenant_models.Tenant)
def link_admins_to_new_tenant(sender, instance, created, raw=False, **kwargs):
    """Grant every spark-admin access to a newly-created tenant.

    Ignite admins are scoped by TenantedUser membership, so a brand-new
    client (e.g. Girl Beer) used to be invisible to existing admins until
    someone re-ran the backfill command — which is how Nevena ended up
    missing Girl Beer. This auto-links all spark-admins the moment a tenant
    is created, so "all admins see all clients" stays true without manual
    steps. Duplicate-safe and best-effort: a failure here must never block
    tenant creation.
    """
    if not created or raw:
        return
    try:
        User = get_user_model()
        admins = User.objects.filter(role__slug=tenant_models.Role.SPARK_ADMIN_SLUG)
        created_count = 0
        for admin in admins:
            existing = tenant_models.TenantedUser.objects.filter(
                user=admin, tenant=instance
            )
            if existing.exists():
                # Reactivate if a stale inactive link exists; never .get()
                # (some (user, tenant) pairs are duplicated in the data).
                existing.filter(is_active=False).update(is_active=True)
            else:
                tenant_models.TenantedUser.objects.create(
                    user=admin, tenant=instance, is_active=True
                )
                created_count += 1
        if created_count:
            logger.info(
                "Auto-linked %s admin(s) to new tenant %s (id=%s)",
                created_count,
                getattr(instance, "name", "?"),
                instance.pk,
            )
    except Exception:
        # Convenience link-up must never break tenant creation.
        logger.exception(
            "Failed to auto-link admins to new tenant id=%s", instance.pk
        )

