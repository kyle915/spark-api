"""Announcement GraphQL queries.

Admin side (Spark/web): announcementsAdmin returns the tenant's
announcements (newest-first) for the manage UI.

Mobile side (BA): myAnnouncements returns published announcements for
every tenant the caller belongs to (derived via AmbassadorEvent, the
same membership idiom chats uses). myAnnouncementsUnreadCount powers
the unread badge — it counts announcements published after a `since`
ISO timestamp the client passes (its locally-stored last-seen mark).
"""
from __future__ import annotations

from typing import List, Optional

import strawberry
from asgiref.sync import sync_to_async
from django.utils.dateparse import parse_datetime

from utils.graphql.permissions import StrictIsAuthenticated

from . import models, types
from .announcement_scope import AnnouncementScope
from .inputs import AnnouncementFiltersInput


@sync_to_async
def _tenant_ids_for_ba(user_id: int) -> List[int]:
    """Tenants a BA belongs to, via accepted/any AmbassadorEvent rows."""
    from ambassadors.models import Ambassador, AmbassadorEvent

    amb = Ambassador.objects.filter(user_id=user_id).only("id").first()
    if amb is None:
        return []
    return list(
        AmbassadorEvent.objects.filter(ambassador_id=amb.id)
        .values_list("tenant_id", flat=True)
        .distinct()
    )


@strawberry.type
class AnnouncementQueries:
    """Admin-side: all announcements for a tenant (manage UI)."""

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def announcements_admin(
        self,
        info: strawberry.Info,
        filters: AnnouncementFiltersInput | None = None,
    ) -> List[types.Announcement]:
        """List a tenant's announcements (newest first) for the manage UI.

        Tenant-scoped: clients see only their OWN tenant's announcements (the
        ``tenant_id`` filter is overridden to their tenant); admins see the
        requested tenant's announcements. Never raises past the auth gate —
        returns ``[]`` for an out-of-scope/garbage request or on error.
        """
        requested_tenant_id = (
            filters.tenant_id if filters and filters.tenant_id not in (None, "")
            else None
        )
        try:
            tenant_id = await AnnouncementScope().resolve_target_tenant_id(
                info, requested_tenant_id
            )
        except Exception:  # noqa: BLE001
            return []
        # Clients always resolve to their own tenant; an admin with no usable
        # tenant in scope sees nothing rather than every tenant's announcements.
        if not tenant_id:
            return []

        @sync_to_async
        def _load():
            qs = models.Announcement.objects.select_related("created_by").filter(
                tenant_id=tenant_id
            )
            return list(qs.order_by("-published_at", "-created_at")[:200])

        return await _load()


ALLOWED_WEB_AUDIENCES = ("all_clients", "all")
ALLOWED_BA_AUDIENCES = ("all_bas", "all")


def _resolve_int_tenant(raw: Optional[strawberry.ID]) -> Optional[int]:
    if raw in (None, ""):
        return None
    from utils.graphql.mixins import resolve_id_to_int

    try:
        return int(resolve_id_to_int(str(raw)))
    except Exception:  # noqa: BLE001
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None


@sync_to_async
def _announcement_scope_for_user(
    user, requested_tenant_id: Optional[strawberry.ID] = None
) -> tuple[List[int], Optional[tuple[str, ...]]]:
    """Return ``(tenant_ids, audience_filter_or_None)`` for BAs, clients, or admins."""
    from brand_chat.help_knowledge import is_ignite_admin_user
    from tenants.models import TenantedUser

    req_tid = _resolve_int_tenant(requested_tenant_id)
    if is_ignite_admin_user(user):
        if req_tid:
            return [req_tid], None
        tids = list(
            TenantedUser.objects.filter(user_id=user.pk, is_active=True)
            .values_list("tenant_id", flat=True)
            .distinct()
        )
        return tids, None

    # Check active web client tenant membership first
    client_tids = list(
        TenantedUser.objects.filter(user_id=user.pk, is_active=True)
        .values_list("tenant_id", flat=True)
        .distinct()
    )
    if client_tids:
        if req_tid and req_tid in client_tids:
            return [req_tid], ALLOWED_WEB_AUDIENCES
        return client_tids, ALLOWED_WEB_AUDIENCES

    # Fallback: Field Brand Ambassador tenants via AmbassadorEvent
    from ambassadors.models import Ambassador, AmbassadorEvent

    amb = Ambassador.objects.filter(user_id=user.pk).only("id").first()
    if amb is None:
        return [], None
    ba_tids = list(
        AmbassadorEvent.objects.filter(ambassador_id=amb.id)
        .values_list("tenant_id", flat=True)
        .distinct()
    )
    if req_tid and req_tid in ba_tids:
        return [req_tid], ALLOWED_BA_AUDIENCES
    return ba_tids, ALLOWED_BA_AUDIENCES


@strawberry.type
class AnnouncementMobileQueries:
    """Published announcements across the caller's tenants (BA, web client, and admin)."""

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_announcements(
        self,
        info: strawberry.Info,
        tenant_id: Optional[strawberry.ID] = None,
    ) -> List[types.Announcement]:
        user = getattr(getattr(info.context, "request", None), "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return []
        tenant_ids, audiences = await _announcement_scope_for_user(user, tenant_id)
        if not tenant_ids:
            return []

        @sync_to_async
        def _load():
            qs = models.Announcement.objects.select_related("created_by").filter(
                tenant_id__in=tenant_ids,
                published_at__isnull=False,
            )
            if audiences is not None:
                qs = qs.filter(audience__in=audiences)
            return list(qs.order_by("-published_at", "-created_at")[:100])

        return await _load()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_announcements_unread_count(
        self,
        info: strawberry.Info,
        since: Optional[str] = None,
        tenant_id: Optional[strawberry.ID] = None,
    ) -> int:
        """Count of published announcements newer than `since` (ISO
        datetime). When `since` is None/empty, returns the total
        published count (first-run: everything is 'unread')."""
        user = getattr(getattr(info.context, "request", None), "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return 0
        tenant_ids, audiences = await _announcement_scope_for_user(user, tenant_id)
        if not tenant_ids:
            return 0

        since_dt = parse_datetime(since) if since else None

        @sync_to_async
        def _count():
            qs = models.Announcement.objects.filter(
                tenant_id__in=tenant_ids,
                published_at__isnull=False,
            )
            if audiences is not None:
                qs = qs.filter(audience__in=audiences)
            if since_dt is not None:
                qs = qs.filter(published_at__gt=since_dt)
            return qs.count()

        return await _count()
