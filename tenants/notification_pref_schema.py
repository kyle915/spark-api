"""GraphQL for a person's own email preferences (clients schema).

Read and write only ever touch the CALLER's rows. Brand clients only ever
receive and toggle client-facing categories; Ignite staff receive internal
ops categories by default and can pass ``audience="client"`` when previewing
Client view. See ``utils.notification_prefs`` for the categories and how
sending honours them.
"""

from __future__ import annotations

import logging

import strawberry
from asgiref.sync import sync_to_async

from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.permissions import StrictIsAuthenticated, user_grants_ignite_admin
from utils.notification_prefs import (
    AUDIENCE_CLIENT,
    AUDIENCE_STAFF,
    CATEGORY_BY_KEY,
    categories_for_audience,
)

logger = logging.getLogger(__name__)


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
