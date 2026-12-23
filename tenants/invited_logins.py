"""What an invite does with a login that is already on the invited address.

An invite marks the login confirmed, because the person opens it from their own
inbox. That holds for the invite link, not for a password somebody chose before
the address was ever confirmed. So a login nobody confirmed, on no brand, starts
again as a new account: the invite is the way in. A workspace anyone can open
for themselves is not such a brand. Every other login keeps its password and
stays signed in.
"""

from typing import Any

from django.db import transaction
from django.utils.crypto import get_random_string

from .models import GoogleCalendarConnection, TenantedUser


def _confirmed(user) -> bool:
    from gqlauth.models import UserStatus

    return UserStatus.objects.filter(user=user, verified=True).exists()


def _known_to_a_brand(user) -> bool:
    """Whether any brand has had this login, now or before. A workspace anyone
    can open for themselves does not count, whoever opened it: nobody else
    vouched for the login. Nor does a brand the login created, or a shift nobody
    approved yet: anyone with the event link can start one."""
    from ambassadors.models import AmbassadorEvent
    from pilot.models import WorkspaceMembership, WorkspaceProfile

    self_started = {
        "tenant__workspace_profile__mode": WorkspaceProfile.MODE_SELF_SERVE
    }
    return (
        TenantedUser.objects.filter(user=user)
        .exclude(tenant__created_by=user)
        .exclude(**self_started)
        .exists()
        or WorkspaceMembership.objects.filter(user=user)
        .exclude(tenant__created_by=user)
        .exclude(**self_started)
        .exists()
        or AmbassadorEvent.objects.filter(ambassador__user=user, is_approved=True)
        .exclude(**self_started)
        .exists()
    )


@transaction.atomic
def start_over_if_unconfirmed(
    user: Any, first_name: str | None = "", last_name: str | None = ""
) -> bool:
    """Make an unconfirmed login on no brand a new account for the person
    invited. Call it before the invite links or confirms the login. True when it
    did, and then the caller sends the invite a new account gets.

    An access token names the username, so a new one ends those already issued.
    Signing in goes by email and is not affected.
    """
    if user.is_staff or user.is_superuser or _confirmed(user) or _known_to_a_brand(user):
        return False

    from ambassadors.models import PushDevice

    from .mutations import _revoke_user_sessions

    user.password = "!" + get_random_string(40)
    user.username = f"{user.email[:130]}+{get_random_string(12).lower()}"
    first_name, last_name = (first_name or "").strip(), (last_name or "").strip()
    if first_name or last_name:
        user.first_name, user.last_name = first_name, last_name
    else:
        # The name stays on record, but whoever signed up with this address typed
        # it, so the invite email does not greet with it (tenants.envelopes).
        user.name_not_confirmed = True
    user.is_active = True
    user.save(
        update_fields=[
            "password", "username", "first_name", "last_name", "is_active", "updated_at",
        ]
    )
    _revoke_user_sessions(user.pk, reason="invited_again")
    PushDevice.objects.filter(user=user).update(is_active=False)
    GoogleCalendarConnection.objects.filter(user=user).update(is_active=False)
    return True
