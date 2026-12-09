"""GraphQL for a person's own email preferences (clients schema).

Read and write only ever touch the CALLER's rows. Brand clients only ever
receive and toggle client-facing categories; Ignite staff receive internal
ops categories by default and can pass ``audience="client"`` when previewing
Client view. See ``utils.notification_prefs`` for the categories and how
sending honours them.
"""

from __future__ import annotations

import logging
from urllib.parse import urlparse
from uuid import UUID

import strawberry
from asgiref.sync import sync_to_async
from django.utils import timezone

from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated, user_grants_ignite_admin
from utils.notification_prefs import (
    AUDIENCE_CLIENT,
    AUDIENCE_STAFF,
    CATEGORY_BY_KEY,
    categories_for_audience,
    get_user_digest_territory_scope,
    set_user_digest_territory_scope,
)

logger = logging.getLogger(__name__)

DEFAULT_CLIENT_CHANNEL_EVENTS: tuple[str, ...] = (
    "recap.approved",
    "request.created",
    "shelf.oos_detected",
)


@strawberry.type
class NotificationPreferenceItem:
    category: str
    label: str
    description: str
    email_enabled: bool


@strawberry.input
class SetMyNotificationPreferenceInput(SparkGraphQLInput):
    category: str
    email_enabled: bool


@strawberry.type
class SetMyNotificationPreferenceResponse:
    success: bool
    message: str
    category: str
    # Authoritative only when ``success`` is true.
    email_enabled: bool
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class DigestTerritoryScope:
    states: list[str]
    retailers: list[str]


@strawberry.input
class SetMyDigestTerritoryScopeInput(SparkGraphQLInput):
    states: list[str] = strawberry.field(default_factory=list)
    retailers: list[str] = strawberry.field(default_factory=list)


@strawberry.type
class DigestTerritoryScopeResponse:
    success: bool
    message: str
    scope: DigestTerritoryScope
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class ClientChannelWebhook:
    uuid: str
    name: str
    provider: str
    url: str
    url_preview: str
    events: list[str]
    is_active: bool
    last_delivery_at: str | None
    last_status_code: int | None
    consecutive_failures: int


@strawberry.input
class UpsertClientChannelWebhookInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    name: str
    webhook_uuid: str | None = None
    url: str | None = None
    events: list[str] | None = None
    is_active: bool | None = None


@strawberry.type
class ClientChannelWebhookResponse:
    success: bool
    message: str
    webhook: ClientChannelWebhook | None = None
    http_status: int | None = None
    client_mutation_id: strawberry.ID | None = None


def _request_user(info: strawberry.Info):
    user = getattr(info.context.request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user


def _effective_audience(*, is_staff: bool, requested: str | None) -> str:
    """Non-staff callers are strictly clamped to client categories. Staff
    default to staff categories unless explicitly previewing client view."""
    if not is_staff:
        return AUDIENCE_CLIENT
    if (requested or "").strip().lower() == AUDIENCE_CLIENT:
        return AUDIENCE_CLIENT
    return AUDIENCE_STAFF


def _channel_provider(url: str | None) -> str:
    """Map ``pilot.webhook_cards`` provider detection onto ``slack | teams | webhook``."""
    from pilot.webhook_cards import (
        PROVIDER_SLACK,
        PROVIDER_TEAMS,
        detect_webhook_provider,
    )

    detected = detect_webhook_provider(url)
    if detected in (PROVIDER_SLACK, PROVIDER_TEAMS):
        return detected
    return "webhook"


def _mask_webhook_url(url: str | None) -> str:
    """Readable preview that obscures incoming webhook secret path tokens."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    host = parsed.netloc
    path = parsed.path or ""
    if not host:
        return raw[:32]
    if len(path) <= 18:
        return f"{parsed.scheme}://{host}{path}"
    return f"{parsed.scheme}://{host}{path[:12]}…••••{path[-4:]}"


def _serialize_channel_webhook(endpoint) -> ClientChannelWebhook:
    return ClientChannelWebhook(
        uuid=str(endpoint.uuid),
        name=endpoint.name or "",
        provider=_channel_provider(endpoint.url),
        url=endpoint.url or "",
        url_preview=_mask_webhook_url(endpoint.url),
        events=[str(e) for e in (endpoint.events or [])],
        is_active=bool(endpoint.is_active),
        last_delivery_at=(
            endpoint.last_delivery_at.isoformat() if endpoint.last_delivery_at else None
        ),
        last_status_code=endpoint.last_status_code,
        consecutive_failures=int(endpoint.consecutive_failures or 0),
    )


def _resolve_tenant_for_channel_webhooks(raw_tenant_id: strawberry.ID):
    from tenants.models import Tenant

    raw_str = str(raw_tenant_id or "").strip()
    if not raw_str:
        return None
    try:
        tid = int(resolve_id_to_int(raw_str))
        return Tenant.active().filter(pk=tid).first()
    except Exception:  # noqa: BLE001
        pass
    try:
        parsed_uuid = str(UUID(raw_str))
        return Tenant.active().filter(uuid=parsed_uuid).first()
    except (ValueError, TypeError):
        return None


def _resolve_channel_webhook_access(user, raw_tenant_id: strawberry.ID, request=None):
    """Resolve and verify brand-admin or Ignite-admin access for channel webhooks."""
    from pilot.permissions import resolve_workspace_access

    tenant = _resolve_tenant_for_channel_webhooks(raw_tenant_id)
    if tenant is None:
        raise ValueError("Brand workspace not found.")
    access = resolve_workspace_access(user, tenant=tenant, request=request)
    if not (access.is_brand_admin or access.is_legacy_managed_member):
        raise PermissionError(
            "Only brand administrators or Ignite staff can manage channel webhooks."
        )
    return access


def _validate_client_channel_events(
    raw_events: list[str] | None, *, default_if_empty: bool
) -> list[str]:
    from pilot.models import WebhookEndpoint

    allowed = set(WebhookEndpoint.SUPPORTED_EVENTS)
    if raw_events is None or (default_if_empty and len(raw_events) == 0):
        return list(DEFAULT_CLIENT_CHANNEL_EVENTS)
    clean: list[str] = []
    seen: set[str] = set()
    for raw in raw_events:
        ev = str(raw or "").strip()
        if not ev:
            continue
        if ev not in allowed:
            raise ValueError(f"Unsupported channel event: {ev!r}")
        if ev not in seen:
            seen.add(ev)
            clean.append(ev)
    if not clean:
        raise ValueError("Select at least one event to subscribe to.")
    return clean


@strawberry.type
class NotificationPreferenceQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_notification_preferences(
        self,
        info: strawberry.Info,
        audience: str | None = None,
    ) -> list[NotificationPreferenceItem]:
        """Optional email categories for the caller's role (or client preview)
        with their current choice. Unset means on. Never raises; on a read
        failure everything shows on, which matches what would actually be sent."""
        user = _request_user(info)

        def _read() -> tuple[bool, dict[str, bool]]:
            from tenants.models import NotificationPreference

            staff = user_grants_ignite_admin(user)
            prefs = dict(
                NotificationPreference.objects.filter(user_id=user.pk).values_list(
                    "category", "email_enabled"
                )
            )
            return staff, prefs

        is_staff = False
        chosen: dict[str, bool] = {}
        if user is not None:
            try:
                is_staff, chosen = await sync_to_async(
                    _read, thread_sensitive=True
                )()
            except Exception as exc:  # noqa: BLE001
                logger.warning("myNotificationPreferences read failed: %s", exc)
        resolved_audience = _effective_audience(
            is_staff=is_staff, requested=audience
        )
        visible = categories_for_audience(resolved_audience)
        return [
            NotificationPreferenceItem(
                category=c.key,
                label=c.label_for(resolved_audience),
                description=c.description_for(resolved_audience),
                email_enabled=bool(chosen.get(c.key, True)),
            )
            for c in visible
        ]

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_digest_territory_scope(
        self,
        info: strawberry.Info,
    ) -> DigestTerritoryScope:
        """The caller's personal state & retailer filter for digest/recap emails."""
        user = _request_user(info)
        if user is None:
            return DigestTerritoryScope(states=[], retailers=[])
        scope = await sync_to_async(
            get_user_digest_territory_scope, thread_sensitive=True
        )(user.pk)
        return DigestTerritoryScope(
            states=list(scope.get("states") or []),
            retailers=list(scope.get("retailers") or []),
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client_channel_webhooks(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> list[ClientChannelWebhook]:
        """Tenant-scoped Slack / Microsoft Teams / HTTPS channel webhooks (brand/Ignite admins)."""
        user = _request_user(info)
        if user is None:
            return []
        request = getattr(info.context, "request", None)

        def _load() -> list[ClientChannelWebhook]:
            from pilot.webhooks import list_webhook_endpoints

            try:
                access = _resolve_channel_webhook_access(user, tenant_id, request=request)
            except (PermissionError, ValueError):
                return []
            return [
                _serialize_channel_webhook(ep)
                for ep in list_webhook_endpoints(access)
            ]

        return await sync_to_async(_load, thread_sensitive=True)()


@strawberry.type
class NotificationPreferenceMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_my_notification_preference(
        self,
        info: strawberry.Info,
        input: SetMyNotificationPreferenceInput,
    ) -> SetMyNotificationPreferenceResponse:
        """Turn one optional email category on or off for the caller only."""
        key = (input.category or "").strip()
        desired = bool(input.email_enabled)

        def _fail(message: str) -> SetMyNotificationPreferenceResponse:
            return SetMyNotificationPreferenceResponse(
                success=False,
                message=message,
                category=key,
                email_enabled=desired,
                client_mutation_id=input.client_mutation_id,
            )

        user = _request_user(info)
        if user is None:
            return _fail("Sign in to change your email preferences.")
        category = CATEGORY_BY_KEY.get(key)
        if category is None:
            return _fail("Unknown email category.")

        def _write() -> tuple[bool, bool | None]:
            from tenants.models import NotificationPreference

            staff = user_grants_ignite_admin(user)
            if not staff and AUDIENCE_CLIENT not in category.audiences:
                return False, None
            pref, _created = NotificationPreference.objects.get_or_create(
                user_id=user.pk,
                category=key,
                defaults={"email_enabled": desired},
            )
            if pref.email_enabled != desired:
                pref.email_enabled = desired
                pref.save(update_fields=["email_enabled", "updated_at"])
            return staff, pref.email_enabled

        try:
            is_staff, state = await sync_to_async(
                _write, thread_sensitive=True
            )()
        except Exception as exc:  # noqa: BLE001
            logger.exception("setMyNotificationPreference failed: %s", exc)
            return _fail("Could not update your email preferences.")

        if state is None:
            return _fail("Unknown email category.")

        label_audience = (
            AUDIENCE_STAFF
            if is_staff and AUDIENCE_STAFF in category.audiences
            else AUDIENCE_CLIENT
        )
        display_label = category.label_for(label_audience)

        return SetMyNotificationPreferenceResponse(
            success=True,
            message=(
                f"{display_label}: emails on."
                if state
                else f"{display_label}: emails off."
            ),
            category=key,
            email_enabled=state,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_my_digest_territory_scope(
        self,
        info: strawberry.Info,
        input: SetMyDigestTerritoryScopeInput,
    ) -> DigestTerritoryScopeResponse:
        """Save the caller's personal territory filter for digests & recap emails."""
        user = _request_user(info)
        if user is None:
            return DigestTerritoryScopeResponse(
                success=False,
                message="Sign in to update your territory digest filter.",
                scope=DigestTerritoryScope(states=[], retailers=[]),
                client_mutation_id=input.client_mutation_id,
            )

        def _save() -> dict[str, list[str]]:
            return set_user_digest_territory_scope(
                user.pk,
                states=input.states,
                retailers=input.retailers,
            )

        try:
            saved = await sync_to_async(_save, thread_sensitive=True)()
        except Exception as exc:  # noqa: BLE001
            logger.exception("setMyDigestTerritoryScope failed: %s", exc)
            return DigestTerritoryScopeResponse(
                success=False,
                message="Could not save territory digest filter.",
                scope=DigestTerritoryScope(states=[], retailers=[]),
                client_mutation_id=input.client_mutation_id,
            )

        scope_obj = DigestTerritoryScope(
            states=list(saved["states"]),
            retailers=list(saved["retailers"]),
        )
        if not scope_obj.states and not scope_obj.retailers:
            msg = "Territory filter cleared — receiving emails for all markets."
        else:
            parts: list[str] = []
            if scope_obj.states:
                parts.append(f"states: {', '.join(scope_obj.states)}")
            if scope_obj.retailers:
                parts.append(f"retailers: {', '.join(scope_obj.retailers)}")
            msg = f"Territory digest filter saved ({'; '.join(parts)})."

        return DigestTerritoryScopeResponse(
            success=True,
            message=msg,
            scope=scope_obj,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def upsert_client_channel_webhook(
        self,
        info: strawberry.Info,
        input: UpsertClientChannelWebhookInput,
    ) -> ClientChannelWebhookResponse:
        """Create or update a Slack / Teams / HTTPS channel webhook for ``tenant_id``."""
        user = _request_user(info)
        if user is None:
            return ClientChannelWebhookResponse(
                success=False,
                message="Sign in to manage channel webhooks.",
                client_mutation_id=input.client_mutation_id,
            )
        request = getattr(info.context, "request", None)

        def _upsert() -> tuple[bool, str, ClientChannelWebhook | None]:
            from pilot.webhooks import (
                create_webhook_endpoint,
                update_webhook_endpoint,
                validate_webhook_url,
            )

            access = _resolve_channel_webhook_access(
                user, input.tenant_id, request=request
            )
            webhook_uuid = (input.webhook_uuid or "").strip() or None
            if webhook_uuid is None:
                clean_url = validate_webhook_url(input.url or "")
                events = _validate_client_channel_events(
                    input.events, default_if_empty=True
                )
                endpoint, _secret = create_webhook_endpoint(
                    access,
                    name=input.name,
                    url=clean_url,
                    events=events,
                )
                if input.is_active is False:
                    endpoint = update_webhook_endpoint(
                        access,
                        endpoint_uuid=str(endpoint.uuid),
                        is_active=False,
                    )
                provider = _channel_provider(endpoint.url)
                label = (
                    "Slack"
                    if provider == "slack"
                    else ("Microsoft Teams" if provider == "teams" else "Webhook")
                )
                return (
                    True,
                    f"{label} channel webhook '{endpoint.name}' connected.",
                    _serialize_channel_webhook(endpoint),
                )

            new_url = (input.url or "").strip() or None
            if new_url is not None:
                new_url = validate_webhook_url(new_url)
            events = (
                _validate_client_channel_events(input.events, default_if_empty=False)
                if input.events is not None
                else None
            )
            endpoint = update_webhook_endpoint(
                access,
                endpoint_uuid=webhook_uuid,
                name=input.name,
                url=new_url,
                events=events,
                is_active=input.is_active,
            )
            return (
                True,
                f"Channel webhook '{endpoint.name}' updated.",
                _serialize_channel_webhook(endpoint),
            )

        try:
            ok, msg, webhook = await sync_to_async(_upsert, thread_sensitive=True)()
            return ClientChannelWebhookResponse(
                success=ok,
                message=msg,
                webhook=webhook,
                client_mutation_id=input.client_mutation_id,
            )
        except (PermissionError, ValueError) as exc:
            return ClientChannelWebhookResponse(
                success=False,
                message=str(exc),
                client_mutation_id=input.client_mutation_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("upsertClientChannelWebhook failed: %s", exc)
            return ClientChannelWebhookResponse(
                success=False,
                message="Could not save channel webhook.",
                client_mutation_id=input.client_mutation_id,
            )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_client_channel_webhook(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        webhook_uuid: str,
    ) -> ClientChannelWebhookResponse:
        """Delete a tenant's Slack / Teams / HTTPS channel webhook."""
        user = _request_user(info)
        if user is None:
            return ClientChannelWebhookResponse(
                success=False, message="Sign in to manage channel webhooks."
            )
        request = getattr(info.context, "request", None)

        def _delete() -> tuple[bool, str]:
            from pilot.webhooks import delete_webhook_endpoint

            access = _resolve_channel_webhook_access(user, tenant_id, request=request)
            removed = delete_webhook_endpoint(
                access, endpoint_uuid=(webhook_uuid or "").strip()
            )
            if not removed:
                return False, "Channel webhook not found."
            return True, "Channel webhook deleted."

        try:
            ok, msg = await sync_to_async(_delete, thread_sensitive=True)()
            return ClientChannelWebhookResponse(success=ok, message=msg)
        except (PermissionError, ValueError) as exc:
            return ClientChannelWebhookResponse(success=False, message=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("deleteClientChannelWebhook failed: %s", exc)
            return ClientChannelWebhookResponse(
                success=False, message="Could not delete channel webhook."
            )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def test_client_channel_webhook(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        webhook_uuid: str,
    ) -> ClientChannelWebhookResponse:
        """Send a sample recap card (Slack Block Kit / Teams Adaptive Card) to verify delivery."""
        user = _request_user(info)
        if user is None:
            return ClientChannelWebhookResponse(
                success=False, message="Sign in to test channel webhooks."
            )
        request = getattr(info.context, "request", None)

        def _test() -> ClientChannelWebhookResponse:
            from pilot.models import WebhookDelivery, WebhookEndpoint
            from pilot.webhooks import _deliver_once

            access = _resolve_channel_webhook_access(user, tenant_id, request=request)
            endpoint = (
                WebhookEndpoint.objects.select_related("tenant")
                .filter(
                    tenant=access.tenant,
                    uuid=(webhook_uuid or "").strip(),
                )
                .first()
            )
            if endpoint is None:
                return ClientChannelWebhookResponse(
                    success=False, message="Channel webhook not found."
                )

            sample_event = (endpoint.events or list(DEFAULT_CLIENT_CHANNEL_EVENTS))[0]
            delivery = _deliver_once(
                endpoint,
                event_type="webhook.test",
                data={
                    "message": "Sample recap alert from Spark by Ignite.",
                    "storeName": "Whole Foods Market #104",
                    "stateCode": "TX",
                    "eventDate": timezone.localdate().isoformat(),
                    "consumersSampled": 84,
                    "unitsSold": 22,
                    "summary": "High shopper traffic and strong trial conversion.",
                    "endpointName": endpoint.name,
                    "sampleSubscribedEvent": sample_event,
                    "actionLabel": "Open in Spark",
                },
            )
            provider = _channel_provider(endpoint.url)
            provider_label = (
                "Slack"
                if provider == "slack"
                else ("Microsoft Teams" if provider == "teams" else "webhook")
            )
            ok = delivery.status == WebhookDelivery.STATUS_DELIVERED
            if ok:
                msg = (
                    f"Sample recap card delivered to {provider_label} "
                    f"(HTTP {delivery.http_status or 200})."
                )
            else:
                detail = delivery.error_message or f"HTTP {delivery.http_status or 'error'}"
                msg = f"Test delivery to {provider_label} failed: {detail}"
            return ClientChannelWebhookResponse(
                success=ok,
                message=msg,
                webhook=_serialize_channel_webhook(endpoint),
                http_status=delivery.http_status,
            )

        try:
            return await sync_to_async(_test, thread_sensitive=True)()
        except (PermissionError, ValueError) as exc:
            return ClientChannelWebhookResponse(success=False, message=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("testClientChannelWebhook failed: %s", exc)
            return ClientChannelWebhookResponse(
                success=False, message="Could not send test channel webhook."
            )
