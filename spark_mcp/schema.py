"""Brand-facing "Connected AI apps" queries on the clients schema.

A brand user sees and revokes only their own connections. Ignite admins
(same DB-backed rule as the rest of the API) see and can revoke everyone's:
the Django admin is not mounted on this service, so this plus the
``mcp_connections`` management command is how staff manage connections.
"""

from __future__ import annotations

import strawberry
from asgiref.sync import sync_to_async
from django.utils import timezone

from utils.graphql.permissions import StrictIsAuthenticated

from . import conf


@strawberry.type
class AiConnection:
    id: strawberry.ID
    app_name: str
    brand_name: str
    # Only filled in for Ignite admins looking at everyone's connections.
    user_email: str | None
    created_at: str
    last_used_at: str | None
    calls_last_30_days: int


@strawberry.type
class AiToolUsage:
    tool: str
    calls_last_30_days: int
    errors_last_30_days: int
    avg_latency_ms: int | None = None


@strawberry.type
class AiConnectorInfo:
    connector_url: str
    help_url: str
    daily_call_limit: int
    is_admin_view: bool
    connections: list[AiConnection]
    tool_usage_last_30_days: list[AiToolUsage] = strawberry.field(default_factory=list)


@strawberry.type
class ApproveAiSignInResult:
    ok: bool
    message: str
    # Where to send the browser next: the AI connection page on the API.
    # Built on the server; the web app follows nothing else.
    return_url: str | None = None


@strawberry.type
class RevokeAiConnectionResult:
    ok: bool
    message: str


def _user(info):
    user = info.context.request.user
    return user if getattr(user, "is_authenticated", False) else None


def _connections_for(user_id: int, *, everyone: bool) -> list[AiConnection]:
    from datetime import timedelta

    from django.db.models import Count, Q

    from .models import McpConnection

    since = timezone.now() - timedelta(days=30)
    qs = McpConnection.objects.filter(revoked_at__isnull=True)
    if not everyone:
        qs = qs.filter(user_id=user_id)
    rows = (
        qs.select_related("client", "tenant", "user")
        .annotate(recent=Count("calls", filter=Q(calls__created_at__gte=since)))
        .order_by("-created_at")[:100]
    )
    return [
        AiConnection(
            id=strawberry.ID(str(c.uuid)),
            app_name=c.client.display_name,
            brand_name=c.tenant.name,
            user_email=c.user.email if everyone else None,
            created_at=c.created_at.isoformat(),
            last_used_at=c.last_used_at.isoformat() if c.last_used_at else None,
            calls_last_30_days=c.recent,
        )
        for c in rows
    ]


def _tool_usage_for(user_id: int, *, everyone: bool) -> list[AiToolUsage]:
    from datetime import timedelta

    from django.db.models import Avg, Count, Q

    from .models import McpToolCall

    since = timezone.now() - timedelta(days=30)
    qs = McpToolCall.objects.filter(
        created_at__gte=since,
        connection__revoked_at__isnull=True,
    )
    if not everyone:
        qs = qs.filter(connection__user_id=user_id)
    rows = (
        qs.values("tool")
        .annotate(
            calls=Count("id"),
            errors=Count("id", filter=~Q(status=McpToolCall.STATUS_OK)),
            avg_latency=Avg("latency_ms"),
        )
        .order_by("-calls", "tool")[:50]
    )
    return [
        AiToolUsage(
            tool=row["tool"],
            calls_last_30_days=int(row["calls"] or 0),
            errors_last_30_days=int(row["errors"] or 0),
            avg_latency_ms=(
                round(float(row["avg_latency"]))
                if row["avg_latency"] is not None
                else None
            ),
        )
        for row in rows
    ]


@strawberry.type
class AiConnectionQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_ai_connections(self, info: strawberry.Info) -> AiConnectorInfo:
        """The signed-in person's connected AI apps (Claude, ChatGPT, ...)."""
        from .access import is_admin

        user = _user(info)
        admin = await sync_to_async(is_admin, thread_sensitive=True)(user)
        connections = await sync_to_async(_connections_for, thread_sensitive=True)(
            user.pk, everyone=admin
        )
        tool_usage = await sync_to_async(_tool_usage_for, thread_sensitive=True)(
            user.pk, everyone=admin
        )
        return AiConnectorInfo(
            is_admin_view=admin,
            connector_url=conf.resource_url(),
            help_url=f"{conf.frontend_url()}/help/ai-connector",
            daily_call_limit=conf.daily_calls_per_tenant(),
            connections=connections,
            tool_usage_last_30_days=tool_usage,
        )


@strawberry.type
class AiConnectionMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def approve_ai_sign_in(
        self, info: strawberry.Info, handoff: str
    ) -> ApproveAiSignInResult:
        """"Continue with Google" on the AI connection page: the web app calls
        this after its own sign-in, with the one-time code from the link.
        Brand members only (ambassadors and unverified accounts refused)."""
        from .oauth import approve_handoff

        user = _user(info)
        ok, message, url = await sync_to_async(approve_handoff, thread_sensitive=True)(
            user, handoff
        )
        return ApproveAiSignInResult(ok=ok, message=message, return_url=url or None)

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def revoke_ai_connection(
        self, info: strawberry.Info, id: strawberry.ID
    ) -> RevokeAiConnectionResult:
        """Disconnect an AI app (your own; Ignite admins: anyone's). Its tokens
        stop working at once."""
        user = _user(info)

        def _revoke() -> bool:
            from .access import is_admin
            from .models import McpConnection

            qs = McpConnection.objects.filter(uuid=str(id), revoked_at__isnull=True)
            staff = is_admin(user)
            if not staff:
                qs = qs.filter(user_id=user.pk)
            conn = qs.first()
            if conn is None:
                return False
            conn.revoke(
                by=user,
                reason="revoked by Ignite staff in Spark" if staff else "revoked by the user in Spark",
            )
            return True

        try:
            ok = await sync_to_async(_revoke, thread_sensitive=True)()
        except Exception:  # noqa: BLE001 — malformed id etc.
            ok = False
        return RevokeAiConnectionResult(
            ok=ok, message="Disconnected." if ok else "Connection not found."
        )
