"""Sign-in is off for people who are only brand ambassadors.

They check in and file recaps on the link for their event, with no login, and
the phone app is retired. Accounts and history stay as they are:
``AMBASSADOR_SIGN_IN_ENABLED=true`` lets everyone back in. Bringing back the
phone app needs this setting on as well as its own.

``ambassador_only_login`` is the one rule for who that is. Every way in asks
``sign_in_refused``; new ones must too.
"""

from __future__ import annotations

import re
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone
from gqlauth.core.types_ import GQLAuthError, GQLAuthErrors
from strawberry.extensions import SchemaExtension

from utils.db import run_offthread
from utils.graphql.permissions import _is_admin_access, trusted_ignite_domain_users

SUPPORT_TEXT_NUMBER = "775-406-0435"
# Shown as it is on the sign-in screens, and only after a correct password or a
# valid token or link: before that it would tell a stranger who has an account.
AMBASSADOR_SIGN_IN_OFF_MESSAGE = (
    "Ambassadors no longer sign in to Spark. Check in and send your recap in "
    "your web browser, using the link for your event. Questions? Text "
    f"{SUPPORT_TEXT_NUMBER}."
)
# For someone who still holds a session. The web app signs a person out when an
# error starts with these words.
AMBASSADOR_SIGNED_IN_MESSAGE = (
    f"Authentication required. {AMBASSADOR_SIGN_IN_OFF_MESSAGE}"
)
# After a sign-up that still saves the person, where "verify your email" was.
AMBASSADOR_SAVED_MESSAGE = f"Your details are saved. {AMBASSADOR_SIGN_IN_OFF_MESSAGE}"
# What staff see where an invite used to go out.
NO_SIGN_IN_EMAIL_MESSAGE = (
    "No email was sent, because ambassadors no longer sign in. Send them the "
    "link for their event."
)
# Ends a reminder about paperwork, where "do it in Spark" used to be.
PAPERWORK_HELP = f"Text {SUPPORT_TEXT_NUMBER} and we'll help you finish."

_REFUSED = "_spark_ambassador_sign_in_refused"
# How the schemas say it, including a ``me`` that cannot return nobody.
_NOBODY_SIGNED_IN = re.compile(
    r"^authentication required|not authenticated|AnonymousUser", re.IGNORECASE
)


def ambassador_sign_in_enabled() -> bool:
    return bool(getattr(settings, "AMBASSADOR_SIGN_IN_ENABLED", False))


def ambassador_only_login(user: Any) -> bool:
    """True when being an ambassador is this person's only reason to sign in.

    Staff, admins and clients are told apart by what is already in memory; only
    an ambassador login costs a query. Reads the database, so call it from sync
    code (``sign_in_refused_async`` elsewhere).
    """
    from tenants.models import Role

    if user is None or getattr(user, "pk", None) is None:
        return False
    if user.is_superuser or user.is_staff:
        return False
    slug = getattr(user.role, "slug", None)
    if slug != Role.AMBASSADOR_SLUG or _is_admin_access(slug, False, False, user.email):
        return False
    return not people_with_another_reason().filter(pk=user.pk).exists()


def _really_given(added_by: str) -> Q:
    """Which places in a workspace, or invitations to one, are a reason to sign in.

    Anyone can open a free workspace for a new brand and add any address to it,
    with nothing for that person to accept. A place there counts once Ignite
    staff gave it (``added_by`` is the column that says who did) or the brand
    pays. Every other brand was set up with us, so its places count as they are.
    """
    from pilot.models import WorkspaceProfile
    from tenants.models import Role

    return (
        ~Q(tenant__workspace_profile__mode=WorkspaceProfile.MODE_SELF_SERVE)
        | (
            # Test-mode checkout changes the plan without a payment.
            Q(tenant__brand_subscription__stripe_mode="live")
            & ~Q(tenant__workspace_profile__plan_tier=WorkspaceProfile.PLAN_FREE)
        )
        | Q(**{f"{added_by}__is_staff": True})
        | Q(**{f"{added_by}__is_superuser": True})
        | Q(**{f"{added_by}__role__slug": Role.SPARK_ADMIN_SLUG})
        | Q(**{f"{added_by}__in": trusted_ignite_domain_users()})
    )


def memberships_that_count() -> QuerySet:
    """Active places in a brand or partner agency workspace that are a reason to
    sign in, with the ones people have in a workspace they opened themselves."""
    from pilot.models import WorkspaceMembership

    return WorkspaceMembership.objects.filter(
        _really_given("created_by") | Q(created_by=F("user")),
        status=WorkspaceMembership.STATUS_ACTIVE,
    )


def people_with_another_reason() -> QuerySet:
    """A place in a brand or partner agency workspace, an open invitation to
    one, a distributor's view of a brand, or the comparison page staff gave them
    for a group of brands. ``TenantedUser`` is not one: being booked on a shift
    creates that row."""
    from events.models import UserDistributor
    from pilot.models import WorkspaceInvitation
    from tenants.models import BrandGroupAccess

    this_person = OuterRef("pk")
    return get_user_model()._base_manager.filter(
        Q(Exists(memberships_that_count().filter(user=this_person)))
        | Q(Exists(UserDistributor.objects.filter(user=this_person)))
        | Q(Exists(BrandGroupAccess.objects.filter(user=this_person)))
        | Q(
            Exists(
                WorkspaceInvitation.objects.filter(
                    _really_given("invited_by"),
                    email__iexact=OuterRef("email"),
                    status=WorkspaceInvitation.STATUS_PENDING,
                    expires_at__gt=timezone.now(),
                )
            )
        )
    )


def ambassadors_who_sign_in() -> QuerySet:
    """Logins with the ambassador role that ``ambassador_only_login`` lets in."""
    from tenants.models import Role

    User = get_user_model()
    return User.objects.filter(
        Q(is_staff=True)
        | Q(is_superuser=True)
        | Q(pk__in=people_with_another_reason().values("pk")),
        role__slug=Role.AMBASSADOR_SLUG,
        is_active=True,
    )


def sign_in_refused(user: Any) -> bool:
    return not ambassador_sign_in_enabled() and ambassador_only_login(user)


async def sign_in_refused_async(user: Any) -> bool:
    if ambassador_sign_in_enabled():
        return False
    return await run_offthread(ambassador_only_login, user)


def note_password_sign_in(request: Any, *, refused: bool) -> None:
    """``authenticate`` can only answer with a user or nothing, so the reason
    for "nothing" travels on the request."""
    if request is not None:
        setattr(request, _REFUSED, refused)


def password_sign_in_refused(request: Any) -> bool:
    return bool(getattr(request, _REFUSED, False))


def sign_in_off_errors() -> list[dict[str, str]]:
    """The shape gqlauth uses, so the sign-in form shows the text."""
    return [
        {
            "message": AMBASSADOR_SIGN_IN_OFF_MESSAGE,
            "code": "ambassador_sign_in_off",
        }
    ]


class AmbassadorSignInOff(GQLAuthError):
    """Why a request with a good token is treated as signed out."""

    def __init__(self) -> None:
        super().__init__(code=GQLAuthErrors.INVALID_TOKEN)
        self.message = AMBASSADOR_SIGNED_IN_MESSAGE


class ExplainAmbassadorSignInOff(SchemaExtension):
    """Say why, where a held session would only hear that nobody is signed in."""

    def on_execute(self):
        yield
        request = getattr(self.execution_context.context, "request", None)
        held = getattr(getattr(request, "UserOrError", None), "error", None)
        if not isinstance(held, AmbassadorSignInOff):
            return
        result = self.execution_context.result
        for error in getattr(result, "errors", None) or []:
            if _NOBODY_SIGNED_IN.search(error.message):
                error.message = AMBASSADOR_SIGNED_IN_MESSAGE
