"""GraphQL queries & mutations for live .ics / webcal:// feeds and single-event downloads."""

from __future__ import annotations

from uuid import UUID

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from events.models import Event
from tenants.models import Tenant, TenantedUser
from utils import security_log
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated

from .ical import (
    SCOPE_BA,
    SCOPE_TENANT,
    VALID_SCOPES,
    build_calendar_feed_urls,
    build_event_ics_url,
    get_user_ical_token_version,
    make_calendar_feed_token,
    rotate_user_ical_token_version,
    user_authorized_for_tenant_feed,
    user_can_access_event_ics,
)


@strawberry.type
class CalendarFeedInfo:
    ics_url: str
    webcal_url: str
    google_calendar_url: str
    scope: str
    token_version: int


def _resolve_scope(raw_scope: str | None) -> str:
    scope = (raw_scope or SCOPE_TENANT).strip().lower()
    if scope not in VALID_SCOPES:
        raise GraphQLError("Calendar feed scope must be 'tenant' or 'ba'.")
    return scope


def _resolve_tenant_id_for_user(user, raw_tenant_id: strawberry.ID | None) -> int:
    tid: int | None = None
    if raw_tenant_id is not None and str(raw_tenant_id).strip():
        raw_str = str(raw_tenant_id).strip()
        try:
            tid = int(resolve_id_to_int(raw_str))
        except Exception:  # noqa: BLE001
            try:
                parsed_uuid = str(UUID(raw_str))
                tid = (
                    Tenant.objects.filter(uuid=parsed_uuid)
                    .values_list("id", flat=True)
                    .first()
                )
            except (ValueError, TypeError):
                tid = None
    else:
        tid = (
            TenantedUser.objects.filter(user_id=user.pk, is_active=True)
            .order_by("id")
            .values_list("tenant_id", flat=True)
            .first()
        )
        if tid is None:
            from pilot.models import WorkspaceMembership

            tid = (
                WorkspaceMembership.objects.filter(
                    user_id=user.pk, status=WorkspaceMembership.STATUS_ACTIVE
                )
                .order_by("id")
                .values_list("tenant_id", flat=True)
                .first()
            )

    if not tid or not Tenant.active().filter(pk=tid).exists():
        raise GraphQLError("Brand not found for calendar feed.")
    if not user_authorized_for_tenant_feed(user, tid):
        raise GraphQLError("You do not have access to this brand's calendar feed.")
    return int(tid)


def _resolve_event(raw_event_id: strawberry.ID) -> Event | None:
    raw_str = str(raw_event_id or "").strip()
    if not raw_str:
        return None
    qs = Event.objects.select_related("request", "status", "request__status")
    try:
        eid = int(resolve_id_to_int(raw_str))
        return qs.filter(pk=eid).first()
    except Exception:  # noqa: BLE001
        pass
    try:
        parsed_uuid = str(UUID(raw_str))
        return qs.filter(uuid=parsed_uuid).first()
    except (ValueError, TypeError):
        return None


def _build_feed_info(
    user,
    *,
    raw_tenant_id: strawberry.ID | None,
    raw_scope: str,
    rotate: bool,
    request,
) -> CalendarFeedInfo:
    scope = _resolve_scope(raw_scope)
    tid: int | None = None
    if scope == SCOPE_TENANT:
        tid = _resolve_tenant_id_for_user(user, raw_tenant_id)
        security_log.note_brand(tid)
    else:
        assert scope == SCOPE_BA

    version = (
        rotate_user_ical_token_version(user.pk)
        if rotate
        else get_user_ical_token_version(user.pk)
    )
    token = make_calendar_feed_token(
        user.pk,
        scope,
        tenant_id=tid,
        version=version,
    )
    ics_url, webcal_url, google_calendar_url = build_calendar_feed_urls(
        token, request=request
    )
    return CalendarFeedInfo(
        ics_url=ics_url,
        webcal_url=webcal_url,
        google_calendar_url=google_calendar_url,
        scope=scope,
        token_version=version,
    )


class _CalendarAuthHelper(SparkGraphQLMixin):
    pass


@strawberry.type
class CalendarFeedQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def calendar_feed_info(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        scope: str = "tenant",
    ) -> CalendarFeedInfo:
        """Signed live ``.ics`` / ``webcal://`` subscription URLs for the caller."""
        user = await _CalendarAuthHelper().get_user(info)
        request = getattr(info.context, "request", None)
        return await sync_to_async(_build_feed_info, thread_sensitive=True)(
            user,
            raw_tenant_id=tenant_id,
            raw_scope=scope,
            rotate=False,
            request=request,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_ics_url(
        self,
        info: strawberry.Info,
        event_id: strawberry.ID,
    ) -> str | None:
        """Signed single-event ``.ics`` download URL if the caller can access ``event_id``."""
        user = await _CalendarAuthHelper().get_user(info)
        request = getattr(info.context, "request", None)

        def _go() -> str | None:
            event = _resolve_event(event_id)
            if event is None:
                return None
            security_log.note_brand_of(event)
            if not user_can_access_event_ics(user, event):
                security_log.note_no()
                return None
            return build_event_ics_url(event.pk, request=request)

        return await sync_to_async(_go, thread_sensitive=True)()


@strawberry.type
class CalendarFeedMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def rotate_calendar_feed_token(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        scope: str = "tenant",
    ) -> CalendarFeedInfo:
        """Revoke old calendar feed URLs for the caller and mint fresh ones."""
        user = await _CalendarAuthHelper().get_user(info)
        request = getattr(info.context, "request", None)
        return await sync_to_async(_build_feed_info, thread_sensitive=True)(
            user,
            raw_tenant_id=tenant_id,
            raw_scope=scope,
            rotate=True,
            request=request,
        )


__all__ = [
    "CalendarFeedInfo",
    "CalendarFeedMutations",
    "CalendarFeedQueries",
]
