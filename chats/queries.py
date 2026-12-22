"""Chat read resolvers.

Tenant-scoped: admins see threads for any ambassador in their tenant;
BAs only see their own. Single helper `_scope_threads_for_caller`
applies the gate so individual fields stay tiny.
"""
from typing import List, Optional

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Count, Q
from graphql import GraphQLError

from chats import models
from chats import types
from chats.services import resolve_caller_context
from utils.graphql.permissions import StrictIsAuthenticated


def _annotate_thread_unreads(qs):
    return qs.annotate(
        _unread_for_admin_count=Count(
            "messages",
            filter=Q(
                messages__sender_is_ambassador=True,
                messages__read_by_admin_at__isnull=True,
            ),
        ),
        _unread_for_ambassador_count=Count(
            "messages",
            filter=Q(
                messages__sender_is_ambassador=False,
                messages__read_by_ambassador_at__isnull=True,
            ),
        ),
    )


@sync_to_async
def _scope_threads_for_caller(
    *, own_user_id: Optional[int], tenant_ids: List[int], include_archived: bool
):
    qs = _annotate_thread_unreads(
        models.ChatThread.objects.select_related(
            "ambassador", "ambassador__user", "job", "tenant"
        ).filter(tenant_id__in=tenant_ids)
    )
    if own_user_id is not None:
        qs = qs.filter(ambassador__user_id=own_user_id)
    if not include_archived:
        qs = qs.filter(archived_at__isnull=True)
    return list(qs.order_by("-last_message_at", "-created_at")[:200])


@sync_to_async
def _accessible_tenant_ids_for_user(user_id: int, is_admin: bool) -> List[int]:
    """Tenants the caller can read threads for. Admins → all tenants
    they belong to via TenantedUser. Ambassadors → tenants where they
    have an Ambassador row OR have accepted an event."""
    from tenants.models import TenantedUser

    if is_admin:
        return list(
            TenantedUser.objects.filter(user_id=user_id, is_active=True).values_list(
                "tenant_id", flat=True
            )
        )
    # Ambassador side: derive from accepted events. We need this so
    # the BA can read job-thread context (the JobChatRoom's tenant
    # matches the Event's tenant, which is where the BA's been).
    from ambassadors.models import Ambassador, AmbassadorEvent

    amb = Ambassador.objects.filter(user_id=user_id).first()
    if amb is None:
        return []
    return list(
        AmbassadorEvent.objects.filter(ambassador_id=amb.id)
        .values_list("event__tenant_id", flat=True)
        .distinct()
    )


@strawberry.type
class ChatQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def chat_threads(
        self,
        info: strawberry.Info,
        include_archived: bool = False,
    ) -> List[types.ChatThread]:
        """All threads the caller can see, newest-first.

        Admins see all threads in their tenants. Ambassadors see only
        their own (their Ambassador row's threads). Empty list if the
        caller has neither role hydrated.
        """
        user, _amb, _is_ba, is_admin, _ = await resolve_caller_context(info)
        if user is None:
            return []
        tenant_ids = await _accessible_tenant_ids_for_user(user.pk, is_admin)
        if not tenant_ids:
            return []
        return await _scope_threads_for_caller(
            # Anyone but Ignite staff reads only threads about themselves.
            own_user_id=None if is_admin else user.pk,
            tenant_ids=tenant_ids,
            include_archived=include_archived,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def chat_thread(
        self,
        info: strawberry.Info,
        uuid: strawberry.ID,
    ) -> Optional[types.ChatThread]:
        """Single thread by uuid. Returns None on cross-tenant or
        cross-ambassador access — same posture as recap(uuid) so we
        don't leak existence of other-tenant rows."""
        user, _amb, _is_ba, is_admin, _ = await resolve_caller_context(info)
        if user is None:
            return None
        tenant_ids = await _accessible_tenant_ids_for_user(user.pk, is_admin)
        own_user_id = None if is_admin else user.pk

        @sync_to_async
        def _load():
            qs = _annotate_thread_unreads(
                models.ChatThread.objects.select_related(
                    "ambassador", "ambassador__user", "job", "tenant"
                ).filter(uuid=str(uuid), tenant_id__in=tenant_ids)
            )
            if own_user_id is not None:
                qs = qs.filter(ambassador__user_id=own_user_id)
            return qs.first()

        return await _load()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def chat_recipient_ambassadors(
        self,
        info: strawberry.Info,
        tenant_id: Optional[strawberry.ID] = None,
        tenant_uuid: Optional[strawberry.ID] = None,
        q: Optional[str] = None,
    ) -> List[types.ChatRecipient]:
        """BAs the admin can message in the active tenant — the recipient
        picker source for the "New / group message" composer.

        Fixes the composer's "No ambassadors found": it previously used
        the generic `ambassadors` query, which scopes BAs by TenantedUser
        membership. BAs are linked to a brand by their worked events, not
        a TenantedUser row, so that query returned nothing. This resolver
        scopes by AmbassadorEvent history in the tenant — the SAME
        reachability rule broadcastChatMessage enforces — so the picker
        lists exactly the BAs a broadcast can actually reach.

        Admin-only (it's the admin composer). Tenant resolution mirrors
        recapEventOptions / broadcastChatMessage: staff/spark-admins pass
        `tenantId`, a client user resolves to their own membership, and
        with NO tenant in scope we return an EMPTY list rather than
        leaking another brand's BAs. `q` filters by name/email.
        """
        user, _amb, _is_ba, is_admin, _ = await resolve_caller_context(info)
        if user is None or not is_admin:
            return []

        from events.queries import EventQueriesService

        service = EventQueriesService()
        try:
            resolved_tenant_id = await service.resolve_tenant_id(
                info, tenant_id=tenant_id, tenant_uuid=tenant_uuid
            )
        except GraphQLError:
            resolved_tenant_id = None
        if not resolved_tenant_id:
            return []

        from chats.services import list_recipient_ambassadors_for_tenant

        rows = await list_recipient_ambassadors_for_tenant(
            tenant_id=resolved_tenant_id, q=q
        )
        return [
            types.ChatRecipient(
                id=r["id"], uuid=r["uuid"], name=r["name"], email=r["email"]
            )
            for r in rows
        ]

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def chat_unread_count(self, info: strawberry.Info) -> int:
        """Total unread messages across all of the caller's threads.
        Powers the nav badge on both mobile and admin web. Admins see
        unread admin-side counts; BAs see unread BA-side counts.
        """
        user, _amb, _is_ba, is_admin, _ = await resolve_caller_context(info)
        if user is None:
            return 0
        tenant_ids = await _accessible_tenant_ids_for_user(user.pk, is_admin)
        if not tenant_ids:
            return 0
        own_user_id = None if is_admin else user.pk

        @sync_to_async
        def _count():
            base = models.ChatMessage.objects.filter(
                thread__tenant_id__in=tenant_ids,
                thread__archived_at__isnull=True,
            )
            if own_user_id is not None:
                base = base.filter(
                    thread__ambassador__user_id=own_user_id,
                    sender_is_ambassador=False,
                    read_by_ambassador_at__isnull=True,
                )
            else:
                base = base.filter(
                    sender_is_ambassador=True,
                    read_by_admin_at__isnull=True,
                )
            return base.count()

        return await _count()
