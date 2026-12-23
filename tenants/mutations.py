import strawberry
from strawberry import relay
from enum import Enum
from datetime import timedelta
from graphql import GraphQLError
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
import hashlib
import hmac
from gqlauth.core.utils import get_token
from gqlauth.jwt.types_ import TokenType
from gqlauth.models import RefreshToken, UserStatus
from asgiref.sync import sync_to_async
import logging
import random
import re
import secrets
import string
from django.utils.text import slugify
from django.utils import timezone
from django.conf import settings
from django.db import transaction

from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.relay import ensure_relay_mutation
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
)
from utils import security_log
from utils.abuse.limiter import hit
from utils.ambassador_sign_in import (
    AMBASSADOR_SAVED_MESSAGE,
    AMBASSADOR_SIGN_IN_OFF_MESSAGE,
    NO_SIGN_IN_EMAIL_MESSAGE,
    memberships_that_count,
    sign_in_refused,
    sign_in_refused_async,
)
from utils.utils import ROLE_ID
from utils.gcs import delete_blob
from utils.stored_links import CATALOG_PICTURE_FOLDERS, USER_PICTURE_FOLDERS
from utils.uploaded_files import file_sender, spare_file_key
from .models import Role, TenantedUser, Tenant, TenantTheme, PasswordResetCode
from .types import TenantType, TenantThemeType
from .inputs import CreateOrUpdateTenantThemeInput
from .invited_logins import start_over_if_unconfirmed
from .social_auth import BaseSocialAuthMutations, SocialAuthResponse
from .envelopes import (
    ClientInviteMailer,
    EmailVerificationMailer,
    ForgotPasswordCodeMailer,
    MagicLinkMailer,
    PasswordResetLinkMailer,
)
from django.core import signing
from urllib.parse import quote
from events.models import EventStatus, EventType, RequestStatus, RequestType
from jobs.models import Status as JobStatus, RateType
from recaps.models import FileRecapCategory, TypeOfGood
from ambassadors.models import AttendanceStatus, Skill

# Tries allowed for one password reset code, and per account per day.
RESET_TRIES_PER_CODE = 5
RESET_TRIES_PER_DAY = 20


async def _spark_admin_refusal(info) -> str | None:
    """Return an error message unless the caller is a signed-in Spark admin.

    Same gate as ``invite_client_users``: the request user is re-read from
    the DB via ``resolve_request_user_access`` (the JWT user's role does not
    hydrate inside async resolvers), then checked with ``_is_admin_access``.
    Returns None when the caller is allowed.
    """
    request = getattr(info.context, "request", None)
    requester = getattr(request, "user", None) or getattr(
        info.context, "user", None
    )
    if not requester or not getattr(requester, "is_authenticated", False):
        return "Authentication required."
    role_slug, is_staff, is_super, req_email = await resolve_request_user_access(
        requester
    )
    if not _is_admin_access(role_slug, is_staff, is_super, req_email):
        return "Only Spark admins can manage users."
    return None

User = get_user_model()
ensure_relay_mutation()

DEFAULT_STATUS_TEMPLATES = [
    {"name": "Pending", "is_default": True},
    {"name": "Approved", "is_default": False},
    {"name": "Declined", "is_default": False},
    {"name": "Archived", "is_default": False},
    {"name": "Suspended", "is_default": False},
]
DEFAULT_JOB_STATUS_TEMPLATES = [
    {"name": "Pending", "slug": "pending"},
    {"name": "Approved", "slug": "approved"},
    {"name": "Declined", "slug": "declined"},
    {"name": "Invited", "slug": "invited"},
    {"name": "Complete", "slug": "complete"},
]
DEFAULT_ATTENDANCE_STATUS_TEMPLATES = [
    {"name": "Pending", "slug": "pending"},
    {"name": "Approved", "slug": "approved"},
    {"name": "Declined", "slug": "declined"},
]

# Stock event types every NEW tenant is seeded with. Kyle standardized these
# (2026-06-13) to the three Ignite actually runs — replacing the old generic
# set (Sampling / Promotion / Launch / Special Event, several of which were
# dead weight carried over from old Spark). Existing tenants are migrated to
# match via the `set_tenant_event_types` command (Jeeter is intentionally
# excluded — it keeps its own list). Retail Sampling is the default.
DEFAULT_EVENT_TYPES = [
    {"name": "Retail Sampling", "slug": "retail-sampling", "is_default": True},
    {"name": "On-Premise Sampling", "slug": "on-premise-sampling", "is_default": False},
    {"name": "Event", "slug": "event", "is_default": False},
]

DEFAULT_REQUEST_TYPES = [
    "Event Activation",
    "On-Premise",
    "Retail Sampling",
    "Bar Sampling",
]

DEFAULT_RATE_TYPES = ["Hour", "Day", "Week"]

DEFAULT_FILE_RECAP_CATEGORIES = [
    "Sampling photos",
    "Table setup",
    "Receipts",
]

DEFAULT_TYPES_OF_GOOD = ["Can", "Pack"]
DEFAULT_SKILLS = [
    "Communication",
    "Teamwork",
    "Leadership",
    "Time Management",
    "Problem Solving",
]


@strawberry.type
class RegisterResponse:
    success: bool
    message: str
    activation_token: str | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class UpdateUserResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class BaseRegisterInput(SparkGraphQLInput):
    first_name: str
    email: str
    password1: str
    password2: str
    # Read by createUser only. A sign-up stores no picture.
    image: str | None = None


@strawberry.enum
class UserRoleEnum(Enum):
    AMBASSADOR = "ambassador"
    CLIENT = "client"
    SPARK = "spark-admin"


@strawberry.input
class ClientRegisterInput(BaseRegisterInput):
    role: UserRoleEnum
    tenant_id: strawberry.ID | None = None


@strawberry.input
class AmbassadorRegisterInput(BaseRegisterInput):
    role: UserRoleEnum
    tenant_id: strawberry.ID | None = None
    # BA referral program: the friend types the referrer's code at signup.
    # Optional and best-effort — a bad/blank code never blocks registration.
    referral_code: str | None = None


@strawberry.input
class CreateUserInput(BaseRegisterInput):
    role: UserRoleEnum
    tenant_id: strawberry.ID | None = None


@strawberry.input
class UpdateUserInput(SparkGraphQLInput):
    id: strawberry.ID | None = None
    uuid: strawberry.ID | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    role: UserRoleEnum | None = None
    tenant_id: strawberry.ID | None = None
    image: str | None = None


@strawberry.input
class ChangeUserPasswordInput(SparkGraphQLInput):
    id: strawberry.ID | None = None
    uuid: strawberry.ID | None = None
    password1: str
    password2: str


@strawberry.input
class ChangeOwnPasswordInput(SparkGraphQLInput):
    password1: str
    password2: str


@strawberry.input
class ForgotPasswordInput(SparkGraphQLInput):
    email: str


@strawberry.input
class ResetPasswordWithCodeInput(SparkGraphQLInput):
    email: str
    code: str
    password1: str
    password2: str


@strawberry.input
class RequestMagicLinkInput(SparkGraphQLInput):
    email: str
    redirect: str | None = None


@strawberry.input
class LoginWithMagicTokenInput(SparkGraphQLInput):
    token: str


@strawberry.input
class RequestPasswordResetInput(SparkGraphQLInput):
    email: str


@strawberry.input
class ConfirmPasswordResetInput(SparkGraphQLInput):
    token: str
    password1: str
    password2: str


@strawberry.input
class InviteUserInput(SparkGraphQLInput):
    email: str
    first_name: str | None = None
    last_name: str | None = None
    role: str  # "admin" | "client" | "ambassador"
    tenant_id: strawberry.ID | None = None  # required for client/ambassador
    # Accepted but UNUSED — the new-client form still posts it. Kyle cut the
    # personal-note block from the invite email (2026-08-21), so nothing
    # reads this anymore. Keep accepting it so old clients don't 400.
    note: str | None = None


@strawberry.input
class ClientInviteRowInput:
    email: str
    first_name: str | None = None
    last_name: str | None = None


@strawberry.input
class InviteClientUsersInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    rows: list[ClientInviteRowInput]


@strawberry.type
class ClientInviteRowResult:
    email: str
    # "invited" (new user, email sent) | "existing" (already had an account —
    # tenant link ensured, NO email) | "invalid" (bad email) | "error"
    # (account created but the invite email failed to send).
    status: str
    message: str


@strawberry.type
class InviteClientUsersResponse:
    success: bool
    message: str
    invited: int
    existing: int
    invalid: int
    results: list[ClientInviteRowResult]
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class DeleteUserInput(SparkGraphQLInput):
    user_id: strawberry.ID


@strawberry.type
class MagicLinkLoginResponse:
    success: bool
    message: str
    token: str | None = None
    refresh_token: str | None = None
    user_id: strawberry.ID | None = None
    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None


@strawberry.input
class GoogleSocialAuthInput(SparkGraphQLInput):
    """Web Google SSO.

    Prefer ``id_token`` (GIS credential / Sign in with Google button).
    ``access_token`` remains for the older implicit popup flow.
    """

    access_token: str | None = None
    id_token: str | None = None


@strawberry.input
class AppleSocialAuthInput(SparkGraphQLInput):
    identity_token: str


@strawberry.input
class ClientAppleSocialAuthInput(AppleSocialAuthInput):
    role_id: strawberry.ID
    tenant_id: strawberry.ID


async def _check_client_or_spark_admin(request_user):
    """Allow spark-admins and clients; return tuple (allowed, is_spark_admin, is_client, error_message)."""
    if not request_user.is_authenticated:
        return False, False, False, "User not authenticated."

    # Shared, email-aware resolver — re-reads role by PK/email and treats any
    # @igniteproductions.co user (and is_staff/superuser) as a platform admin.
    from utils.graphql.permissions import (
        resolve_request_user_access,
        _is_admin_access,
    )

    role_slug, _is_staff, _is_super, _email = await resolve_request_user_access(
        request_user
    )
    is_platform_admin = _is_admin_access(role_slug, _is_staff, _is_super, _email)
    is_spark_admin = role_slug == Role.SPARK_ADMIN_SLUG or is_platform_admin
    is_client = role_slug == Role.CLIENT_SLUG

    if not (is_spark_admin or is_client):
        return (
            False,
            is_spark_admin,
            is_client,
            "You do not have permission to perform this action.",
        )

    return True, is_spark_admin, is_client, None


async def _get_active_tenant_ids(user) -> list[int]:
    return await sync_to_async(list)(
        user.tenanted_users.filter(is_active=True).values_list("tenant_id", flat=True)
    )


async def _register_policy(info, role_slug: str, email: str, tenant_id=None):
    """Who may create which account through the ``register`` mutations.

    Returns ``(error_message_or_None, auto_verify)``.

    - Ignite admins (spark-admin / staff / trusted Ignite domain): any role,
      any email, auto-verified (they vouch for the address).
    - Brand (client) users: client or ambassador accounts, auto-verified (the
      admin "create client" flow, PR #805); never spark-admin.
    - Anyone else, including anonymous callers: client or ambassador only,
      never spark-admin, never an Ignite-domain address, and NOT verified —
      the activation link goes to the inbox and only the inbox owner can
      use it.
    - ``tenant_id`` (brand membership for the new account) is honored only
      for Ignite admins and for brand users who are themselves an active
      member of that brand — otherwise anyone could self-register straight
      into a victim brand.
    """
    from utils.graphql.permissions import reserved_signup_email_error

    requester = getattr(getattr(info.context, "request", None), "user", None)
    is_spark = is_client = False
    if requester is not None and getattr(requester, "is_authenticated", False):
        _allowed, is_spark, is_client, _err = await _check_client_or_spark_admin(
            requester
        )
    if is_spark:
        return None, True
    if tenant_id is not None:
        is_member = bool(is_client) and await sync_to_async(
            TenantedUser.objects.filter(
                user_id=requester.pk, tenant_id=tenant_id, is_active=True
            ).exists
        )()
        if not is_member:
            return "You do not have permission to perform this action.", False
    if role_slug == Role.SPARK_ADMIN_SLUG:
        return "You do not have permission to perform this action.", False
    reserved = reserved_signup_email_error(email)
    if reserved:
        return reserved, False
    return None, bool(is_client)


async def register_user_with_role(
    first_name: str,
    email: str,
    password1: str,
    password2: str,
    role_id: int,
    tenant_id: int | None = None,
    image: str | None = None,
    auto_verify: bool = False,
    client_mutation_id: strawberry.ID | None = None,
    referral_code: str | None = None,
) -> RegisterResponse:
    """Create an account.

    ``image`` is only for a caller who has checked it: somebody who is signing
    up has uploaded nothing yet, and no sign-up page sends a picture.
    """
    if password1 != password2:
        return RegisterResponse(
            success=False,
            message="Passwords do not match.",
            client_mutation_id=client_mutation_id,
        )

    from utils.graphql.permissions import normalize_email

    email = normalize_email(email)
    if await sync_to_async(User.objects.filter(email__iexact=email).exists)():
        return RegisterResponse(
            success=False,
            message="Email already exists.",
            client_mutation_id=client_mutation_id,
        )

    try:
        role: Role = await sync_to_async(Role.objects.get)(pk=role_id)
    except Role.DoesNotExist:
        return RegisterResponse(
            success=False,
            message="Invalid roleId.",
            client_mutation_id=client_mutation_id,
        )

    try:

        @sync_to_async
        def create_user():
            user = User.objects.create(
                first_name=first_name,
                username=email,
                email=email,
                image=image,
                role=role,
                is_active=True,
            )
            user.set_password(password1)
            user.save()
            return user

        user = await create_user()

        # BA referral program — attribute the signup to the referrer when a
        # valid code was supplied. Best-effort by contract: bad codes,
        # self-referrals, and any failure are logged no-ops, never a signup
        # error (see ambassadors.referrals.attribute_signup).
        if user and referral_code:
            from ambassadors.referrals import attribute_signup

            await sync_to_async(attribute_signup)(referral_code, user)

        if user and tenant_id:
            try:
                tenant: Tenant = await sync_to_async(Tenant.objects.get)(pk=tenant_id)

                @sync_to_async
                def create_tenant_user():
                    tenant_user: TenantedUser = TenantedUser.objects.create(
                        user=user, tenant=tenant, is_active=True
                    )
                    tenant_user.save()
                    return tenant_user

                await create_tenant_user()
            except Exception as e:
                return RegisterResponse(
                    success=False,
                    message=f"Error creating tenant-user: {e}",
                    client_mutation_id=client_mutation_id,
                )
    except Exception as e:
        return RegisterResponse(
            success=False,
            message=f"Error creating user: {e}",
            client_mutation_id=client_mutation_id,
        )

    activation_token: str | None = None

    if auto_verify:
        await sync_to_async(UserStatus.objects.update_or_create)(
            user=user, defaults={"verified": True, "archived": False}
        )
    elif await sign_in_refused_async(user):
        # The email's only purpose is to let them sign in.
        return RegisterResponse(
            success=True,
            message=AMBASSADOR_SAVED_MESSAGE,
            client_mutation_id=client_mutation_id,
        )
    else:
        activation_token = await sync_to_async(get_token)(user, "activation")
        frontend_url = {
            "client": settings.CLIENT_FRONTEND_URL,
            "ambassador": settings.AMBASSADOR_FRONTEND_URL,
            "spark-admin": settings.ADMIN_FRONTEND_URL,
        }
        activation_url = (
            f"{frontend_url[role.slug]}/verify-account?token={activation_token}"
        )
        verification_email = EmailVerificationMailer(user, activation_url)
        await verification_email.send_async()
        # The activation token only proves inbox ownership if it travels by
        # email; handing it back to the caller let anyone verify any address.
        activation_token = None

    message = (
        "User registered successfully."
        if auto_verify
        else "User registered successfully. Please verify your email."
    )

    return RegisterResponse(
        success=True,
        message=message,
        activation_token=activation_token,
        client_mutation_id=client_mutation_id,
    )


# Ambassadors - role_id = 1
@strawberry.type
class AmbassadorsCustomRegister:
    @relay.mutation
    async def register(
        self,
        info: strawberry.Info,
        input: AmbassadorRegisterInput,
    ) -> RegisterResponse:
        # Resolve role_id from the enum slug
        try:
            role = await sync_to_async(Role.objects.get)(slug=input.role.value)
            resolved_role_id = role.id
        except Role.DoesNotExist:
            return RegisterResponse(
                success=False,
                message=f"Invalid role: {input.role.value}",
                client_mutation_id=input.client_mutation_id,
            )

        # Handle optional tenant_id
        resolved_tenant_id = (
            resolve_id_to_int(input.tenant_id) if input.tenant_id else None
        )

        error, auto_verify = await _register_policy(
            info, role.slug, input.email, resolved_tenant_id
        )
        if error:
            return RegisterResponse(
                success=False,
                message=error,
                client_mutation_id=input.client_mutation_id,
            )

        return await register_user_with_role(
            first_name=input.first_name,
            email=input.email,
            password1=input.password1,
            password2=input.password2,
            role_id=resolved_role_id,
            tenant_id=resolved_tenant_id,
            auto_verify=auto_verify,
            client_mutation_id=input.client_mutation_id,
            referral_code=input.referral_code,
        )

    @relay.mutation
    async def social_auth_google(
        self,
        info: strawberry.Info,
        input: GoogleSocialAuthInput,
    ) -> SocialAuthResponse:
        return await BaseSocialAuthMutations.social_auth_google(
            access_token=input.access_token,
            id_token=input.id_token,
            role_id=ROLE_ID.Ambassadors,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def social_auth_apple(
        self,
        info: strawberry.Info,
        input: AppleSocialAuthInput,
    ) -> SocialAuthResponse:
        return await BaseSocialAuthMutations.social_auth_apple(
            identity_token=input.identity_token,
            role_id=ROLE_ID.Ambassadors,
            client_mutation_id=input.client_mutation_id,
        )


# Spark Admin - role_id = 2
@strawberry.type
class SparkCustomRegister:
    @relay.mutation
    async def register(
        self,
        info: strawberry.Info,
        input: BaseRegisterInput,
    ) -> RegisterResponse:
        # Creates a spark-admin: Ignite admins only. It was public, and it
        # handed the activation token back, so anyone could mint a verified
        # spark-admin for any address.
        error, auto_verify = await _register_policy(
            info, Role.SPARK_ADMIN_SLUG, input.email
        )
        if error:
            return RegisterResponse(
                success=False,
                message=error,
                client_mutation_id=input.client_mutation_id,
            )
        return await register_user_with_role(
            first_name=input.first_name,
            email=input.email,
            password1=input.password1,
            password2=input.password2,
            role_id=ROLE_ID.SparkAdmin,
            auto_verify=auto_verify,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def social_auth_google(
        self,
        info: strawberry.Info,
        input: GoogleSocialAuthInput,
    ) -> SocialAuthResponse:
        return await BaseSocialAuthMutations.social_auth_google(
            access_token=input.access_token,
            id_token=input.id_token,
            role_id=ROLE_ID.SparkAdmin,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def social_auth_apple(
        self,
        info: strawberry.Info,
        input: AppleSocialAuthInput,
    ) -> SocialAuthResponse:
        return await BaseSocialAuthMutations.social_auth_apple(
            identity_token=input.identity_token,
            role_id=ROLE_ID.SparkAdmin,
            client_mutation_id=input.client_mutation_id,
        )


MAGIC_LINK_SALT = "spark.magic-link.v1"
MAGIC_LINK_TTL_SECONDS = 60 * 30  # 30 min

# Client-invite tokens: same signed-token mechanics as magic links, but a
# separate salt and a 7-DAY life. An invite is often read hours or days
# after it's sent (the contact is at work, in meetings, on a plane); the
# 30-minute magic-link TTL would dead-end them and bounce them into a
# "request a new link" loop before they've ever seen the dashboard. Both
# login_with_magic_token and confirm_password_reset accept this salt, so
# the one token in the invite email powers the one-click sign-in AND the
# set-your-password link.
CLIENT_INVITE_SALT = "spark.client-invite.v1"
CLIENT_INVITE_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days


def _admin_frontend_base() -> str:
    return getattr(
        settings, "ADMIN_FRONTEND_URL", "https://admin.igniteproductions.co",
    ).rstrip("/")


def _client_frontend_base() -> str:
    from utils.deep_links import client_frontend_base_url

    return client_frontend_base_url()


def _resolve_tenant_name_for_invite(user, tenant_id: int | None = None) -> str | None:
    """Best tenant label for a client invite email."""
    if tenant_id:
        name = Tenant.objects.filter(id=tenant_id).values_list("name", flat=True).first()
        if name:
            return name
    return (
        Tenant.objects.filter(
            tenanted_users__user_id=user.id,
            tenanted_users__is_active=True,
        )
        .values_list("name", flat=True)
        .first()
    )


def _client_invite_mailer(user, *, tenant_name: str | None = None) -> ClientInviteMailer:
    """Welcome / workspace invite with set-password, Google SSO, and magic link."""
    base = _client_frontend_base()
    invite_token = signing.dumps(
        {"u": user.id, "e": user.email, "k": "invite"},
        salt=CLIENT_INVITE_SALT,
    )
    return ClientInviteMailer(
        user,
        tenant_name=tenant_name,
        set_password_link=f"{base}/reset-password/{invite_token}",
        magic_link=f"{base}/magic/{invite_token}",
        login_url=f"{base}/login",
        expires_days=CLIENT_INVITE_TTL_SECONDS // (60 * 60 * 24),
    )


def _unsign_with_salts(
    token: str, candidates: list[tuple[str, int]]
) -> tuple[dict | None, str | None]:
    """Try each (salt, max_age) pair in order.

    Returns (payload, None) on success, or (None, "expired" | "invalid").
    "expired" wins over "invalid" when at least one salt verified the
    signature but the token was too old — that distinction decides whether
    the user hears "link expired, request a new one" vs "invalid link".
    """
    saw_expired = False
    for salt, max_age in candidates:
        try:
            return signing.loads(token, salt=salt, max_age=max_age), None
        except signing.SignatureExpired:
            # Signature valid for THIS salt but stale — no point trying the
            # others (a different salt can't verify the same signature).
            saw_expired = True
            break
        except signing.BadSignature:
            continue
    return None, ("expired" if saw_expired else "invalid")


def _sanitize_magic_redirect(redirect: str | None) -> str:
    """Allow only single-slash relative in-app paths for magic-link ``?next=``."""
    raw = (redirect or "").strip()
    if not raw or len(raw) > 500:
        return ""
    if not raw.startswith("/") or raw.startswith("//"):
        return ""
    if "\\" in raw or "\r" in raw or "\n" in raw:
        return ""
    if "://" in raw.split("?", 1)[0]:
        return ""
    return raw


def _build_magic_link(token: str, redirect: str | None) -> str:
    base = getattr(settings, "ADMIN_FRONTEND_URL", "https://admin.igniteproductions.co").rstrip("/")
    clean = _sanitize_magic_redirect(redirect)
    suffix = f"?next={quote(clean, safe='/?=&%-._~')}" if clean else ""
    return f"{base}/magic/{token}{suffix}"


def _password_fingerprint(user) -> str:
    """Short HMAC binding a reset token to the user's current password hash."""
    secret = str(getattr(settings, "SECRET_KEY", "")).encode("utf-8")
    msg = f"pwd-fp:{user.pk}:{user.password or ''}".encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:16]


def _revoke_user_sessions(user_id: int, *, reason: str = "session_revoked") -> None:
    """Revoke all active gqlauth refresh tokens (and MCP connections) for a user."""
    now = timezone.now()
    RefreshToken.objects.filter(user_id=user_id, revoked__isnull=True).update(
        revoked=now
    )
    try:
        from spark_mcp.models import McpConnection, McpToken

        conn_ids = list(
            McpConnection.objects.filter(
                user_id=user_id, revoked_at__isnull=True
            ).values_list("id", flat=True)
        )
        if conn_ids:
            McpConnection.objects.filter(id__in=conn_ids).update(
                revoked_at=now, revoke_reason=reason[:200]
            )
            McpToken.objects.filter(
                connection_id__in=conn_ids, revoked_at__isnull=True
            ).update(revoked_at=now)
    except Exception:  # noqa: BLE001 — optional app / SQLite unit-test safety
        pass
    security_log.emit(
        "sessions.ended",
        place=True,
        target_user_id=user_id,
        reason=reason,
        via=security_log.through(),
        **(security_log.signed_in_person() or {}),
    )


def _link_asked(event: str, email: str, user, sent: bool = True, reason: str | None = None) -> None:
    """Somebody asked for a sign-in or password email. The answer they see never
    says whether the account exists; this line does."""
    security_log.emit(
        event,
        severity="NOTICE" if sent else "WARNING",
        place=True,
        result="sent" if sent else "failed",
        reason=reason,
        who_ref=security_log.who_ref(email),
        target_user_id=getattr(user, "pk", None),
        via=security_log.through(),
        **(security_log.signed_in_person() or {}),
    )


def _password_line(source: str, user_id, reason: str | None = None) -> None:
    """A password was changed, or a try that did not work."""
    security_log.emit(
        "password.changed" if reason is None else "password.refused",
        severity="NOTICE" if reason is None else "WARNING",
        place=True,
        result="ok" if reason is None else "failed",
        reason=reason,
        source=source,
        target_user_id=user_id,
        via=security_log.through(),
        **(security_log.signed_in_person() or {}),
    )


def _ensure_verified(user) -> None:
    """Mark the gqlauth UserStatus verified so password login works.

    gqlauth's tokenAuth gates on ``UserStatus.verified`` — an invited user
    who sets a password from the invite email and then signs in with it
    would otherwise hit "Please verify your account" (the Toni trap the
    verify_user command exists to unwedge). Admin-invited accounts prove
    inbox ownership by clicking the invite link, so they skip the
    email-verification dance — same as admin-created BAs.
    """
    UserStatus.objects.update_or_create(
        user=user, defaults={"verified": True, "archived": False}
    )


def _invited(user, tenant_id, created: bool, *, sent: bool = True) -> None:
    """An invite with a way in was emailed (or could not be)."""
    security_log.emit(
        "invite.sent",
        severity="NOTICE" if sent else "WARNING",
        place=True,
        result="sent" if sent else "failed",
        reason=None if sent else "email_failed",
        kind="new_account" if created else "existing_account",
        target_user_id=user.pk,
        tenant_id=tenant_id,
        via=security_log.through(),
        **(security_log.signed_in_person() or {}),
    )


def _ensure_brand_client(user, tenant, invited_by=None) -> None:
    """Make an ambassador login a client of ``tenant`` as well.

    A login has one role on every brand, and being booked leaves the same
    brand link a client has, so the link cannot say that this person is a
    client here. A brand membership can, with what any client of the brand may
    do. One they already hold keeps what it allows; if it was no reason to sign
    in, it is from now on, because staff gave it.
    """
    from events.distributor_scope import brand_memberships
    from pilot.models import WorkspaceMembership

    if getattr(user.role, "slug", None) != Role.AMBASSADOR_SLUG:
        return
    held = brand_memberships(user).filter(tenant=tenant)
    if held.exists():
        if invited_by is not None:
            held.exclude(pk__in=memberships_that_count().values("pk")).update(
                created_by=invited_by
            )
        return
    WorkspaceMembership.objects.update_or_create(
        tenant=tenant,
        user=user,
        membership_scope="brand",
        defaults={
            "workspace_role": WorkspaceMembership.ROLE_BRAND_REVIEWER,
            "can_approve_recaps": True,
            "can_approve_finance": False,
            "can_approve_spend": True,
            "status": WorkspaceMembership.STATUS_ACTIVE,
            "revoked_at": None,
            "revoked_by": None,
            "created_by_id": getattr(invited_by, "pk", None),
        },
    )


@strawberry.type
class SparkUserMutations:
    @relay.mutation
    async def request_magic_link(
        self,
        info: strawberry.Info,
        input: RequestMagicLinkInput,
    ) -> UpdateUserResponse:
        """Email a one-click sign-in link. Generic success regardless
        of whether the email matches a real user (anti-enumeration)."""
        email = (input.email or "").strip().lower()
        generic = UpdateUserResponse(
            success=True,
            message="If the email exists, we sent a sign-in link.",
            client_mutation_id=input.client_mutation_id,
        )
        if not email:
            return UpdateUserResponse(
                success=False, message="Email is required.",
                client_mutation_id=input.client_mutation_id,
            )

        user = await sync_to_async(
            lambda: User.objects.filter(email__iexact=email).first()
        )()
        off = await sign_in_refused_async(user)
        if not user or off:
            # Generic response — never confirm/deny membership.
            why = "ambassador_off" if off else "unknown_account"
            _link_asked("signin.link_asked", email, user, False, why)
            return generic

        token = signing.dumps(
            {"u": user.id, "e": user.email}, salt=MAGIC_LINK_SALT
        )
        link = _build_magic_link(token, input.redirect)

        if getattr(user, "role_id", None) == ROLE_ID.Client:
            tenant_name = await sync_to_async(
                lambda: _resolve_tenant_name_for_invite(user)
            )()
            try:
                mailer = _client_invite_mailer(user, tenant_name=tenant_name)
                await mailer.send_async_now()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Client workspace invite email failed for user=%s", user.pk,
                )
                _link_asked("signin.link_asked", email, user, False, "email_failed")
                return generic
            _link_asked("signin.link_asked", email, user)
            return generic

        try:
            mailer = MagicLinkMailer(
                user=user,
                link=link,
                expires_minutes=MAGIC_LINK_TTL_SECONDS // 60,
            )
            # send_async_now bypasses the django-rq queue (Redis isn't
            # provisioned on Cloud Run) and dispatches the email
            # synchronously via the Resend driver.
            await mailer.send_async_now()
        except Exception:
            logging.getLogger(__name__).exception(
                "Magic-link email failed for user=%s", user.pk,
            )
            _link_asked("signin.link_asked", email, user, False, "email_failed")
            return generic
        _link_asked("signin.link_asked", email, user)
        return generic

    @relay.mutation
    @security_log.signs_in("email_link")
    async def login_with_magic_token(
        self,
        info: strawberry.Info,
        input: LoginWithMagicTokenInput,
    ) -> MagicLinkLoginResponse:
        """Exchange a magic-link token for a JWT.

        Accepts both the 30-minute sign-in token (requestMagicLink) and the
        7-day client-invite token — the invite email's one-click link mints
        the latter so a contact who reads it days later still gets in."""
        payload, error_kind = _unsign_with_salts(
            input.token,
            [
                (MAGIC_LINK_SALT, MAGIC_LINK_TTL_SECONDS),
                (CLIENT_INVITE_SALT, CLIENT_INVITE_TTL_SECONDS),
            ],
        )
        security_log.attempt(link_ref=security_log.ref(input.token), reason="bad_link")
        if error_kind == "expired":
            security_log.attempt(reason="expired")
            return MagicLinkLoginResponse(success=False, message="Link expired. Request a new one.")
        if payload is None:
            return MagicLinkLoginResponse(success=False, message="Invalid sign-in link.")

        user = await sync_to_async(
            lambda: User.objects.filter(id=payload["u"]).first()
        )()
        security_log.attempt(user=user, reason="unknown_account")
        if not user or user.email != payload.get("e"):
            return MagicLinkLoginResponse(success=False, message="Account not found.")
        if not user.is_active:
            security_log.attempt(reason="turned_off")
            return MagicLinkLoginResponse(success=False, message="Account is inactive.")
        if await sign_in_refused_async(user):
            security_log.attempt(reason="ambassador_off")
            return MagicLinkLoginResponse(
                success=False, message=AMBASSADOR_SIGN_IN_OFF_MESSAGE
            )
        # Same gate as tokenAuth (gqlauth UserStatus.verified). Consuming the
        # link deliberately does NOT verify the account: someone can register
        # an address they don't own with their own password, and if the real
        # owner's link click verified it, that password would then sign in to
        # the owner's account. Unverified people verify through the activation
        # email (or staff run verify_user); invited accounts are verified when
        # they're invited (_ensure_verified), so invite links still work.
        verified = await sync_to_async(
            lambda: UserStatus.objects.filter(user_id=user.id, verified=True).exists()
        )()
        if not verified:
            security_log.attempt(reason="not_verified")
            return MagicLinkLoginResponse(
                success=False,
                message="Please verify your account first. Use the verification email we sent, or ask your Ignite contact.",
            )

        # The link was emailed to this address, so using it proves the inbox:
        # record that (Ignite-domain admin access requires a verified account,
        # so a staffer left unverified regains it just by signing in this way).
        await sync_to_async(_ensure_verified)(user)

        # Mint a real gqlauth JWT (TokenType), same as Google SSO / tokenAuth.
        # django.core.signing get_token() looks similar but Authorization:
        # JWT <signed> fails auth, so magic-link bounced back to /login.
        token = await sync_to_async(TokenType.from_user)(user)
        refresh = await sync_to_async(RefreshToken.from_user)(user)
        return MagicLinkLoginResponse(
            success=True,
            message="Signed in.",
            token=token.token,
            refresh_token=refresh.token,
            user_id=strawberry.ID(str(user.id)),
            email=user.email,
            first_name=user.first_name or None,
            last_name=user.last_name or None,
        )

    @relay.mutation
    async def request_password_reset(
        self,
        info: strawberry.Info,
        input: RequestPasswordResetInput,
    ) -> UpdateUserResponse:
        """Email a one-click password-reset link. Generic success
        regardless of whether the email matches (anti-enumeration)."""
        email = (input.email or "").strip().lower()
        generic = UpdateUserResponse(
            success=True,
            message="If the email exists, we sent a reset link.",
            client_mutation_id=input.client_mutation_id,
        )
        if not email:
            return UpdateUserResponse(
                success=False, message="Email is required.",
                client_mutation_id=input.client_mutation_id,
            )

        user = await sync_to_async(
            lambda: User.objects.filter(email__iexact=email).first()
        )()
        off = bool(user and user.is_active) and await sign_in_refused_async(user)
        if not user or not user.is_active or off:
            why = (
                "ambassador_off" if off else "turned_off" if user else "unknown_account"
            )
            _link_asked("password.reset_asked", email, user, False, why)
            return generic

        token = signing.dumps(
            {
                "u": user.id,
                "e": user.email,
                "k": "pwd",
                "p": _password_fingerprint(user),
            },
            salt="spark.password-reset.v1",
        )
        base = (
            _client_frontend_base()
            if getattr(user, "role_id", None) == ROLE_ID.Client
            else _admin_frontend_base()
        )
        link = f"{base}/reset-password/{token}"

        try:
            mailer = PasswordResetLinkMailer(
                user=user, link=link, expires_minutes=30,
            )
            await mailer.send_async_now()
        except Exception:
            logging.getLogger(__name__).exception(
                "Password-reset email failed for user=%s", user.pk,
            )
            _link_asked("password.reset_asked", email, user, False, "email_failed")
            return generic
        _link_asked("password.reset_asked", email, user)
        return generic

    @relay.mutation
    async def confirm_password_reset(
        self,
        info: strawberry.Info,
        input: ConfirmPasswordResetInput,
    ) -> UpdateUserResponse:
        """Validate a password-reset token + set a new password."""
        if not input.password1 or len(input.password1) < 8:
            return UpdateUserResponse(
                success=False,
                message="Password must be at least 8 characters.",
                client_mutation_id=input.client_mutation_id,
            )
        if input.password1 != input.password2:
            return UpdateUserResponse(
                success=False,
                message="Passwords don't match.",
                client_mutation_id=input.client_mutation_id,
            )

        payload, error_kind = _unsign_with_salts(
            input.token,
            [
                ("spark.password-reset.v1", 60 * 30),  # 30 min
                # The invite email's "Set your password" link carries the
                # 7-day invite token — same page, same mutation.
                (CLIENT_INVITE_SALT, CLIENT_INVITE_TTL_SECONDS),
            ],
        )
        if error_kind == "expired":
            _password_line("reset_link", None, "expired")
            return UpdateUserResponse(
                success=False,
                message="Reset link expired. Request a new one.",
                client_mutation_id=input.client_mutation_id,
            )
        if payload is None:
            _password_line("reset_link", None, "bad_link")
            return UpdateUserResponse(
                success=False,
                message="Invalid reset link.",
                client_mutation_id=input.client_mutation_id,
            )

        user = await sync_to_async(
            lambda: User.objects.filter(id=payload.get("u")).first()
        )()
        # "pwd" = requestPasswordReset token; "invite" = client-invite token.
        # Both prove inbox ownership, so both may set a password.
        if not user or user.email != payload.get("e") or payload.get("k") not in ("pwd", "invite"):
            _password_line("reset_link", getattr(user, "pk", None), "unknown_account")
            return UpdateUserResponse(
                success=False,
                message="Account not found.",
                client_mutation_id=input.client_mutation_id,
            )
        if not user.is_active:
            _password_line("reset_link", user.pk, "turned_off")
            return UpdateUserResponse(
                success=False,
                message="Account is inactive.",
                client_mutation_id=input.client_mutation_id,
            )
        if payload.get("k") == "pwd" and "p" in payload:
            expected_fp = _password_fingerprint(user)
            if not hmac.compare_digest(str(payload.get("p") or ""), expected_fp):
                _password_line("reset_link", user.pk, "used_already")
                return UpdateUserResponse(
                    success=False,
                    message="Reset link has already been used. Request a new one.",
                    client_mutation_id=input.client_mutation_id,
                )
        if await sign_in_refused_async(user):
            _password_line("reset_link", user.pk, "ambassador_off")
            return UpdateUserResponse(
                success=False,
                message=AMBASSADOR_SIGN_IN_OFF_MESSAGE,
                client_mutation_id=input.client_mutation_id,
            )

        try:
            await sync_to_async(validate_password)(input.password1, user=user)
        except DjangoValidationError as exc:
            return UpdateUserResponse(
                success=False,
                message=" ".join(exc.messages) or "Password does not meet security requirements.",
                client_mutation_id=input.client_mutation_id,
            )

        @sync_to_async
        def _save():
            user.set_password(input.password1)
            user.save(update_fields=["password"])
            _revoke_user_sessions(user.id, reason="password_reset")

        await _save()
        _password_line("reset_link", user.pk)
        return UpdateUserResponse(
            success=True,
            message="Password updated.",
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def invite_user(
        self,
        info: strawberry.Info,
        input: InviteUserInput,
    ) -> UpdateUserResponse:
        """
        Admin-triggered user creation. Maps the role name to role_id
        (admin->2, client->3, ambassador->1), creates the user with
        an unusable password, links to the requested tenant (or all
        tenants for admin), then emails a magic-link so the user can
        sign in and set their own password.

        Idempotent: if a user with this email already exists, we
        re-send the magic link without altering their role or tenants.

        Spark-admin only (same gate as invite_client_users).
        """
        refusal = await _spark_admin_refusal(info)
        if refusal:
            return UpdateUserResponse(
                success=False,
                message=refusal,
                client_mutation_id=input.client_mutation_id,
            )
        role_slug = (input.role or "").strip().lower()
        role_map = {"admin": 2, "spark-admin": 2, "client": 3, "ambassador": 1}
        if role_slug not in role_map:
            return UpdateUserResponse(
                success=False,
                message=f"Invalid role '{input.role}'. Must be admin, client, or ambassador.",
                client_mutation_id=input.client_mutation_id,
            )
        role_id = role_map[role_slug]
        inviter = getattr(getattr(info.context, "request", None), "user", None)
        email = (input.email or "").strip().lower()
        if not email:
            return UpdateUserResponse(
                success=False,
                message="Email is required.",
                client_mutation_id=input.client_mutation_id,
            )

        @sync_to_async
        def _create_or_get() -> tuple:
            from django.utils.crypto import get_random_string
            from .models import TenantedUser

            def _ensure_tenant_links(user, role_id):
                """Make sure the user has at least one active tenant link.

                Admins → all tenants. Client/BA → the inviter-specified
                tenant (or no-op when one wasn't provided).

                This runs for both new AND existing users so an admin
                that was created via some other path (seed script,
                manual SQL) without TenantedUser rows can still log in
                after a re-invite. Without this, the existing-user
                branch was a silent dead-end — user got the magic link,
                clicked through, then hit "No companies associated."
                """
                if role_id == 2:
                    tenants_qs = Tenant.objects.all()
                elif input.tenant_id:
                    tid = resolve_id_to_int(input.tenant_id)
                    tenants_qs = Tenant.objects.filter(id=tid)
                else:
                    tenants_qs = Tenant.objects.none()
                for t in tenants_qs:
                    obj, was_created = TenantedUser.objects.get_or_create(
                        user=user, tenant=t, defaults={"is_active": True},
                    )
                    # Re-activate any pre-existing soft-deleted link so
                    # the user can log in again.
                    if not was_created and not obj.is_active:
                        obj.is_active = True
                        obj.save(update_fields=["is_active"])
                    if role_slug == "client":
                        _ensure_brand_client(user, t, inviter)

            existing = User.objects.filter(email__iexact=email).first()
            if existing:
                # Idempotent re-invite: don't touch the user's role
                # (that's intentional — a previously-set role isn't
                # ours to overwrite from an admin button), but ALWAYS
                # backfill tenant links so existing admins with zero
                # TenantedUser rows aren't locked out.
                #
                # Reactivate the user account itself. delete_user soft-
                # deletes by flipping is_active=False, and the magic-link
                # login mutation hard-rejects inactive users with
                # "Account is inactive". Without this, re-inviting a
                # previously-removed user looked successful (email sent)
                # but the magic link landed in a "you can't log in" wall.
                started_over = start_over_if_unconfirmed(
                    existing, input.first_name, input.last_name
                )
                if not existing.is_active:
                    existing.is_active = True
                    existing.save(update_fields=["is_active"])
                _ensure_tenant_links(existing, existing.role_id or role_id)
                _ensure_verified(existing)
                return existing, started_over
            # Match the seed script: unusable password marker so the
            # user is forced through magic-link / password-reset to set
            # their own creds.
            user = User.objects.create(
                username=email,
                email=email,
                first_name=input.first_name or "",
                last_name=input.last_name or "",
                password="!" + get_random_string(40),
                is_active=True,
                is_staff=False,
                is_superuser=False,
                role_id=role_id,
            )
            _ensure_verified(user)
            _ensure_tenant_links(user, role_id)
            return user, True

        try:
            user, created = await _create_or_get()
        except Exception as exc:
            logging.getLogger(__name__).exception("inviteUser failed")
            return UpdateUserResponse(
                success=False,
                message=f"Couldn't create user: {exc}",
                client_mutation_id=input.client_mutation_id,
            )

        # Email the way in. Client accounts always get the full workspace
        # invite (set-password + Google SSO + one-click link on a 7-day
        # token) — new OR existing. Re-inviting someone who already has a
        # Spark login still needs those three paths, not a bare 30-minute
        # "Welcome back" magic link. Admins and BAs keep the plain magic link.
        if getattr(user, "role_id", None) == ROLE_ID.Client:
            tenant_id = resolve_id_to_int(input.tenant_id) if input.tenant_id else None
            tenant_name = await sync_to_async(
                lambda: _resolve_tenant_name_for_invite(user, tenant_id)
            )()
            try:
                mailer = _client_invite_mailer(user, tenant_name=tenant_name)
                await mailer.send_async_now()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Client invite email failed for user=%s", user.pk,
                )
                _invited(user, tenant_id, created, sent=False)
            else:
                _invited(user, tenant_id, created)

            return UpdateUserResponse(
                success=True,
                message=(
                    f"Invite sent — {email} will get a welcome email with three ways to sign in."
                    if created
                    else (
                        f"User exists — re-sent workspace invite with sign-in "
                        f"options to {email}."
                    )
                ),
                client_mutation_id=input.client_mutation_id,
            )

        if await sign_in_refused_async(user):
            return UpdateUserResponse(
                success=True,
                message=(
                    f"{email} was added. {NO_SIGN_IN_EMAIL_MESSAGE}"
                    if created
                    else f"{email} already has an account. {NO_SIGN_IN_EMAIL_MESSAGE}"
                ),
                client_mutation_id=input.client_mutation_id,
            )

        # Email a magic-link so the new user can sign in immediately.
        base = _admin_frontend_base()
        token = signing.dumps(
            {"u": user.id, "e": user.email}, salt="spark.magic-link.v1",
        )
        link = f"{base}/magic/{token}"
        try:
            mailer = MagicLinkMailer(
                user=user,
                link=link,
                expires_minutes=30,
            )
            await mailer.send_async_now()
        except Exception:
            logging.getLogger(__name__).exception(
                "Invite email failed for user=%s", user.pk,
            )
            _invited(user, None, created, sent=False)
        else:
            _invited(user, None, created)

        return UpdateUserResponse(
            success=True,
            message=(
                f"Invite sent — {email} will receive a sign-in link."
                if created
                else f"User exists — re-sent sign-in link to {email}."
            ),
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def invite_client_users(
        self,
        info: strawberry.Info,
        input: InviteClientUsersInput,
    ) -> InviteClientUsersResponse:
        """Bulk version of invite_user for CLIENT accounts only.

        One tenant, many rows. Per row:
          - new email      → create the user (role=client, unusable
                             password, is_active=True), link the tenant,
                             send the full welcome invite (set-password /
                             Google SSO / one-click link, 7-day token).
          - existing email → ensure the tenant link and report it, but
                             send NO email — Kyle's rule: this flow must
                             never spam people who already have a Spark
                             account (the single-invite modal's re-send
                             covers that case deliberately).
          - bad email      → skipped, reported.

        Spark-admin only: unlike invite_user (which predates permission
        checks and is wired into several schemas), this mutation verifies
        the requester is a platform admin before creating anyone.
        """
        request = getattr(info.context, "request", None)
        requester = getattr(request, "user", None) or getattr(
            info.context, "user", None
        )
        if not requester or not getattr(requester, "is_authenticated", False):
            return InviteClientUsersResponse(
                success=False,
                message="Authentication required.",
                invited=0, existing=0, invalid=0, results=[],
                client_mutation_id=input.client_mutation_id,
            )
        role_slug, is_staff, is_super, req_email = (
            await resolve_request_user_access(requester)
        )
        if not _is_admin_access(role_slug, is_staff, is_super, req_email):
            return InviteClientUsersResponse(
                success=False,
                message="Only Spark admins can bulk-invite clients.",
                invited=0, existing=0, invalid=0, results=[],
                client_mutation_id=input.client_mutation_id,
            )

        MAX_ROWS = 100  # one admin action shouldn't burst more than this
        if not input.rows:
            return InviteClientUsersResponse(
                success=False,
                message="No rows to invite.",
                invited=0, existing=0, invalid=0, results=[],
                client_mutation_id=input.client_mutation_id,
            )
        if len(input.rows) > MAX_ROWS:
            return InviteClientUsersResponse(
                success=False,
                message=f"Too many rows — {len(input.rows)} given, max {MAX_ROWS} per batch.",
                invited=0, existing=0, invalid=0, results=[],
                client_mutation_id=input.client_mutation_id,
            )

        tenant = await sync_to_async(
            lambda: Tenant.objects.filter(
                id=resolve_id_to_int(input.tenant_id)
            ).first()
        )()
        if tenant is None:
            return InviteClientUsersResponse(
                success=False,
                message="Couldn't find that brand / tenant.",
                invited=0, existing=0, invalid=0, results=[],
                client_mutation_id=input.client_mutation_id,
            )

        base = _client_frontend_base()
        email_re = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

        @sync_to_async
        def _create_client(email: str, first: str, last: str):
            """Create the user + tenant link, or ensure the link on an
            existing user. Mirrors invite_user's _create_or_get for the
            client role exactly (unusable-password marker, is_active=True,
            soft-deleted accounts/links reactivated)."""
            from django.utils.crypto import get_random_string

            with transaction.atomic():
                user = User.objects.filter(email__iexact=email).first()
                created = False
                if user is None:
                    user = User.objects.create(
                        username=email,
                        email=email,
                        first_name=first,
                        last_name=last,
                        password="!" + get_random_string(40),
                        is_active=True,
                        is_staff=False,
                        is_superuser=False,
                        role_id=ROLE_ID.Client,
                    )
                    created = True
                else:
                    created = start_over_if_unconfirmed(user, first, last)
                    if not user.is_active:
                        # Re-inviting a soft-deleted account must actually
                        # restore it — magic-link login hard-rejects inactive.
                        user.is_active = True
                        user.save(update_fields=["is_active"])
                # Password login gates on gqlauth's verified flag — without
                # this the invitee sets a password and hits "Please verify
                # your account" (see _ensure_verified).
                _ensure_verified(user)
                link, link_created = TenantedUser.objects.get_or_create(
                    user=user, tenant=tenant, defaults={"is_active": True},
                )
                if not link_created and not link.is_active:
                    link.is_active = True
                    link.save(update_fields=["is_active"])
                _ensure_brand_client(user, tenant, requester)
            return user, created

        results: list[ClientInviteRowResult] = []
        invited = existing = invalid = 0
        seen: set[str] = set()

        for row in input.rows:
            raw_email = (row.email or "").strip()
            email = raw_email.lower()
            if not email or not email_re.match(email):
                invalid += 1
                results.append(ClientInviteRowResult(
                    email=raw_email,
                    status="invalid",
                    message="Not a valid email address — skipped.",
                ))
                continue
            if email in seen:
                invalid += 1
                results.append(ClientInviteRowResult(
                    email=raw_email,
                    status="invalid",
                    message="Duplicate row in this batch — skipped.",
                ))
                continue
            seen.add(email)

            first = (row.first_name or "").strip()
            last = (row.last_name or "").strip()
            try:
                user, created = await _create_client(email, first, last)
            except Exception as exc:
                logging.getLogger(__name__).exception("inviteClientUsers: create failed")
                invalid += 1
                results.append(ClientInviteRowResult(
                    email=raw_email,
                    status="error",
                    message=f"Couldn't create: {exc}",
                ))
                continue

            if not created:
                existing += 1
                results.append(ClientInviteRowResult(
                    email=raw_email,
                    status="existing",
                    message=(
                        "Already had a Spark account — linked to "
                        f"{tenant.name}, no email sent."
                    ),
                ))
                continue

            invite_token = signing.dumps(
                {"u": user.id, "e": user.email, "k": "invite"},
                salt=CLIENT_INVITE_SALT,
            )
            try:
                mailer = ClientInviteMailer(
                    user,
                    tenant_name=tenant.name,
                    set_password_link=f"{base}/reset-password/{invite_token}",
                    magic_link=f"{base}/magic/{invite_token}",
                    login_url=f"{base}/login",
                    expires_days=CLIENT_INVITE_TTL_SECONDS // (60 * 60 * 24),
                )
                await mailer.send_async_now()
            except Exception:
                logging.getLogger(__name__).exception(
                    "inviteClientUsers: invite email failed for user=%s", user.pk,
                )
                _invited(user, tenant.pk, True, sent=False)
                invited += 1
                results.append(ClientInviteRowResult(
                    email=raw_email,
                    status="error",
                    message=(
                        "Account created, but the invite email failed — "
                        "use RESEND LINK on the People page."
                    ),
                ))
                continue

            _invited(user, tenant.pk, True)
            invited += 1
            results.append(ClientInviteRowResult(
                email=raw_email,
                status="invited",
                message="Account created — welcome email sent.",
            ))

        return InviteClientUsersResponse(
            success=True,
            message=(
                f"{invited} invited, {existing} already had accounts "
                f"(linked, no email), {invalid} skipped."
            ),
            invited=invited,
            existing=existing,
            invalid=invalid,
            results=results,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def delete_user(
        self,
        info: strawberry.Info,
        input: DeleteUserInput,
    ) -> UpdateUserResponse:
        """Soft-delete by deactivating the user + clearing their tenant
        links. We never hard-delete because foreign keys (requests,
        events, recaps) reference the user; flipping is_active=false is
        enough to revoke access immediately.

        Spark-admin only (same gate as invite_client_users)."""
        refusal = await _spark_admin_refusal(info)
        if refusal:
            return UpdateUserResponse(
                success=False,
                message=refusal,
                client_mutation_id=input.client_mutation_id,
            )
        uid = resolve_id_to_int(input.user_id)
        request = getattr(info.context, "request", None)
        actor = getattr(request, "user", None) or getattr(
            info.context, "user", None
        )
        if actor and getattr(actor, "pk", None) == uid:
            return UpdateUserResponse(
                success=False,
                message="You can't deactivate yourself.",
                client_mutation_id=input.client_mutation_id,
            )

        @sync_to_async
        def _deactivate():
            target = User.objects.filter(id=uid).first()
            if not target:
                return None
            target.is_active = False
            target.save(update_fields=["is_active", "updated_at"])
            # Mark tenant links inactive too — the existing tenant
            # queryset filters on is_active so this hides them from
            # invite lists immediately.
            TenantedUser = __import__("tenants.models", fromlist=["TenantedUser"]).TenantedUser
            TenantedUser.objects.filter(user_id=uid).update(is_active=False)
            # A removed ambassador who comes back to work shifts is not also a
            # client again until somebody invites them as one.
            if getattr(target.role, "slug", None) == Role.AMBASSADOR_SLUG:
                from events.distributor_scope import brand_memberships
                from pilot.models import WorkspaceMembership

                brand_memberships(target).update(
                    status=WorkspaceMembership.STATUS_REVOKED,
                    revoked_at=timezone.now(),
                    revoked_by_id=getattr(actor, "pk", None),
                )
            # If the user is a Brand Ambassador, deactivate the BA profile too
            # so a removed BA drops out of rosters / staffing / eligible lists
            # — not just loses sign-in. No-op for admins/clients (no profile).
            Ambassador = __import__(
                "ambassadors.models", fromlist=["Ambassador"]
            ).Ambassador
            Ambassador.objects.filter(user_id=uid, is_active=True).update(
                is_active=False
            )
            _revoke_user_sessions(uid, reason="user_deactivated")
            return target

        target = await _deactivate()
        if not target:
            return UpdateUserResponse(
                success=False,
                message="User not found.",
                client_mutation_id=input.client_mutation_id,
            )
        return UpdateUserResponse(
            success=True,
            message=f"Deactivated {target.email}.",
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def forgot_password(
        self,
        info: strawberry.Info,
        input: ForgotPasswordInput,
    ) -> UpdateUserResponse:
        email = input.email.strip().lower()
        generic_message = (
            "If the email exists, we have sent a 4-digit verification code."
        )

        if not email:
            return UpdateUserResponse(
                success=False,
                message="Email is required.",
                client_mutation_id=input.client_mutation_id,
            )

        user = await sync_to_async(
            lambda: User.objects.filter(email__iexact=email)
            .select_related("role")
            .first()
        )()
        off = await sign_in_refused_async(user)
        if not user or off:
            why = "ambassador_off" if off else "unknown_account"
            _link_asked("password.reset_asked", email, user, False, why)
            return UpdateUserResponse(
                success=True,
                message=generic_message,
                client_mutation_id=input.client_mutation_id,
            )

        expires_minutes = int(
            getattr(settings, "PASSWORD_RESET_CODE_EXPIRY_MINUTES", 15)
        )
        code = f"{secrets.randbelow(10000):04d}"
        expires_at = timezone.now() + timedelta(minutes=expires_minutes)

        @sync_to_async
        def create_reset_code():
            with transaction.atomic():
                PasswordResetCode.objects.filter(user=user, is_used=False).update(
                    is_used=True,
                    used_at=timezone.now(),
                )
                return PasswordResetCode.objects.create(
                    user=user,
                    code=code,
                    expires_at=expires_at,
                )

        await create_reset_code()

        try:
            forgot_password_mailer = ForgotPasswordCodeMailer(
                user=user,
                code=code,
                expires_minutes=expires_minutes,
            )
            await forgot_password_mailer.send_async()
        except Exception:
            _link_asked("password.reset_asked", email, user, False, "email_failed")
            return UpdateUserResponse(
                success=False,
                message="Unable to send verification code. Please try again.",
                client_mutation_id=input.client_mutation_id,
            )
        _link_asked("password.reset_asked", email, user)

        return UpdateUserResponse(
            success=True,
            message=generic_message,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def reset_password_with_code(
        self,
        info: strawberry.Info,
        input: ResetPasswordWithCodeInput,
    ) -> UpdateUserResponse:
        email = input.email.strip().lower()
        code = input.code.strip()
        if input.password1 != input.password2:
            return UpdateUserResponse(
                success=False,
                message="Passwords do not match.",
                client_mutation_id=input.client_mutation_id,
            )

        if not (len(code) == 4 and code.isdigit()):
            return UpdateUserResponse(
                success=False,
                message="Code must be a 4-digit number.",
                client_mutation_id=input.client_mutation_id,
            )

        @sync_to_async
        def reset_password() -> str | None:
            """What went wrong, or None once the password is changed."""
            invalid = "Invalid code or email."
            user = User.objects.filter(email__iexact=email).first()
            if not user:
                _password_line("reset_code", None, "unknown_account")
                return invalid

            live = PasswordResetCode.objects.filter(
                user=user, is_used=False, expires_at__gt=timezone.now()
            )
            latest = live.order_by("-created_at").first()
            if not latest:
                _password_line("reset_code", user.pk, "no_live_code")
                return invalid
            # Count each try first. Past the limit the code no longer works and
            # the person asks for a new one.
            tries = [
                hit(f"pwreset:code:{latest.pk}", RESET_TRIES_PER_CODE, 86400),
                hit(f"pwreset:user:{user.pk}", RESET_TRIES_PER_DAY, 86400),
            ]
            if any(t.degraded or not t.allowed for t in tries):
                live.update(is_used=True, used_at=timezone.now())
                _password_line("reset_code", user.pk, "too_many")
                return invalid
            reset_code = live.filter(code=code).order_by("-created_at").first()
            if not reset_code:
                _password_line("reset_code", user.pk, "wrong_code")
                return invalid
            if sign_in_refused(user):
                _password_line("reset_code", user.pk, "ambassador_off")
                return AMBASSADOR_SIGN_IN_OFF_MESSAGE

            with transaction.atomic():
                user.set_password(input.password1)
                user.save(update_fields=["password"])
                reset_code.is_used = True
                reset_code.used_at = timezone.now()
                reset_code.save(update_fields=["is_used", "used_at"])
                PasswordResetCode.objects.filter(user=user, is_used=False).exclude(
                    pk=reset_code.pk
                ).update(is_used=True, used_at=timezone.now())
            _password_line("reset_code", user.pk)
            return None

        problem = await reset_password()
        if problem:
            return UpdateUserResponse(
                success=False,
                message=problem,
                client_mutation_id=input.client_mutation_id,
            )

        return UpdateUserResponse(
            success=True,
            message="Password updated successfully.",
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def create_user(
        self,
        info: strawberry.Info,
        input: CreateUserInput,
    ) -> RegisterResponse:
        user = info.context.request.user

        allowed, is_spark_admin, is_client, error = await _check_client_or_spark_admin(
            user
        )
        if not allowed:
            return RegisterResponse(
                success=False,
                message=error,
                client_mutation_id=input.client_mutation_id,
            )

        try:
            role = await sync_to_async(Role.objects.get)(slug=input.role.value)
            resolved_role_id = role.id
        except Role.DoesNotExist:
            return RegisterResponse(
                success=False,
                message=f"Invalid role: {input.role.value}",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            resolved_tenant_id = (
                resolve_id_to_int(input.tenant_id) if input.tenant_id else None
            )
        except (TypeError, ValueError, GraphQLError):
            return RegisterResponse(
                success=False,
                message="Invalid tenantId.",
                client_mutation_id=input.client_mutation_id,
            )

        if is_client and input.role == UserRoleEnum.SPARK:
            return RegisterResponse(
                success=False,
                message="Clients cannot assign spark-admin role.",
                client_mutation_id=input.client_mutation_id,
            )

        from utils.graphql.permissions import reserved_signup_email_error

        # A brand user creating a verified client on Ignite's domain would be
        # minting an Ignite admin. Only Ignite admins may use that domain.
        if not is_spark_admin and reserved_signup_email_error(input.email):
            return RegisterResponse(
                success=False,
                message=reserved_signup_email_error(input.email),
                client_mutation_id=input.client_mutation_id,
            )

        if input.role == UserRoleEnum.CLIENT:
            if not resolved_tenant_id:
                return RegisterResponse(
                    success=False,
                    message="tenantId is required for client users.",
                    client_mutation_id=input.client_mutation_id,
                )

            tenant_exists = await sync_to_async(
                Tenant.objects.filter(pk=resolved_tenant_id).exists
            )()
            if not tenant_exists:
                return RegisterResponse(
                    success=False,
                    message="Tenant not found.",
                    client_mutation_id=input.client_mutation_id,
                )

        if not is_spark_admin:
            if not resolved_tenant_id:
                return RegisterResponse(
                    success=False,
                    message="tenantId is required for client mutations.",
                    client_mutation_id=input.client_mutation_id,
                )
            requester_tenants = await _get_active_tenant_ids(user)
            if resolved_tenant_id not in requester_tenants:
                return RegisterResponse(
                    success=False,
                    message="You do not have permission to manage this tenant.",
                    client_mutation_id=input.client_mutation_id,
                )

        image: str | None = None
        if input.image:
            try:
                image = (await file_sender(info)).file(
                    input.image, USER_PICTURE_FOLDERS
                )
            except GraphQLError as exc:
                return RegisterResponse(
                    success=False,
                    message=str(exc),
                    client_mutation_id=input.client_mutation_id,
                )

        return await register_user_with_role(
            first_name=input.first_name,
            email=input.email,
            password1=input.password1,
            password2=input.password2,
            role_id=resolved_role_id,
            image=image,
            tenant_id=resolved_tenant_id,
            auto_verify=True,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def update_user(
        self,
        info: strawberry.Info,
        input: UpdateUserInput,
    ) -> UpdateUserResponse:
        requester = info.context.request.user

        allowed, is_spark_admin, is_client, error = await _check_client_or_spark_admin(
            requester
        )
        if not allowed:
            return UpdateUserResponse(
                success=False,
                message=error,
                client_mutation_id=input.client_mutation_id,
            )

        if not input.id and not input.uuid:
            return UpdateUserResponse(
                success=False,
                message="Provide id or uuid to update a user.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            target_user_id = resolve_id_to_int(input.id) if input.id else None
            target_user = (
                await sync_to_async(User.objects.select_related("role").get)(
                    pk=target_user_id
                )
                if input.id
                else await sync_to_async(User.objects.select_related("role").get)(
                    uuid=input.uuid
                )
            )
        except (User.DoesNotExist, ValueError, TypeError, GraphQLError):
            return UpdateUserResponse(
                success=False,
                message="User not found.",
                client_mutation_id=input.client_mutation_id,
            )

        from utils.graphql.permissions import (
            _is_admin_access,
            normalize_email,
            reserved_signup_email_error,
            resolve_request_user_access,
        )

        # Hard security invariant: non-admin callers (clients) may NEVER modify
        # an Ignite/Spark admin, staff, superuser, or @igniteproductions.co user
        # — even if that admin holds a TenantedUser row on the client's tenant.
        target_access = await resolve_request_user_access(target_user)
        target_is_admin = _is_admin_access(*target_access)
        if not is_spark_admin and target_is_admin:
            return UpdateUserResponse(
                success=False,
                message="You do not have permission to update this user.",
                client_mutation_id=input.client_mutation_id,
            )

        previous_image_name = target_user.image.name if target_user.image else None

        normalized_input_email: str | None = None
        if input.email:
            normalized_input_email = normalize_email(input.email)
            # Only Ignite admins may put an address on Ignite's own domain on
            # an account: on a verified client account it would confer the
            # domain admin grant.
            if not is_spark_admin and reserved_signup_email_error(input.email):
                return UpdateUserResponse(
                    success=False,
                    message=reserved_signup_email_error(input.email),
                    client_mutation_id=input.client_mutation_id,
                )
            email_exists = await sync_to_async(
                User.objects.exclude(pk=target_user.pk)
                .filter(email__iexact=normalized_input_email)
                .exists
            )()
            if email_exists:
                return UpdateUserResponse(
                    success=False,
                    message="Email already exists.",
                    client_mutation_id=input.client_mutation_id,
                )

        resolved_role = target_user.role
        if input.role:
            try:
                resolved_role = await sync_to_async(Role.objects.get)(
                    slug=input.role.value
                )
            except Role.DoesNotExist:
                return UpdateUserResponse(
                    success=False,
                    message=f"Invalid role: {input.role.value}",
                    client_mutation_id=input.client_mutation_id,
                )

        if not is_spark_admin and resolved_role.slug == UserRoleEnum.SPARK.value:
            return UpdateUserResponse(
                success=False,
                message="Clients cannot assign spark-admin role.",
                client_mutation_id=input.client_mutation_id,
            )

        resolved_tenant_id: int | None = None
        if input.tenant_id:
            try:
                resolved_tenant_id = resolve_id_to_int(input.tenant_id)
            except (TypeError, ValueError, GraphQLError):
                return UpdateUserResponse(
                    success=False,
                    message="Invalid tenantId.",
                    client_mutation_id=input.client_mutation_id,
                )

        if resolved_role.slug == UserRoleEnum.CLIENT.value and not resolved_tenant_id:
            return UpdateUserResponse(
                success=False,
                message="tenantId is required for client users.",
                client_mutation_id=input.client_mutation_id,
            )

        if resolved_tenant_id:
            tenant_exists = await sync_to_async(
                Tenant.objects.filter(pk=resolved_tenant_id).exists
            )()
            if not tenant_exists:
                return UpdateUserResponse(
                    success=False,
                    message="Tenant not found.",
                    client_mutation_id=input.client_mutation_id,
                )

        requester_tenant_ids = await _get_active_tenant_ids(requester)
        target_user_tenant_ids = await sync_to_async(list)(
            target_user.tenanted_users.filter(is_active=True).values_list(
                "tenant_id", flat=True
            )
        )

        if not is_spark_admin:
            if resolved_tenant_id and resolved_tenant_id not in requester_tenant_ids:
                return UpdateUserResponse(
                    success=False,
                    message="You do not have permission to manage this tenant.",
                    client_mutation_id=input.client_mutation_id,
                )

            target_tenant_set = set(target_user_tenant_ids)
            if not target_tenant_set or not target_tenant_set.issubset(
                requester_tenant_ids
            ):
                return UpdateUserResponse(
                    success=False,
                    message="You do not have permission to update this user.",
                    client_mutation_id=input.client_mutation_id,
                )

            # Non-admin callers may only manage their own profile or client
            # teammates strictly scoped to their tenant (never BAs or cross-tenant accounts).
            target_role_slug = (target_access[0] or "").lower()
            if (
                target_user.pk != requester.pk
                and target_role_slug != UserRoleEnum.CLIENT.value
            ):
                return UpdateUserResponse(
                    success=False,
                    message="You do not have permission to update this user.",
                    client_mutation_id=input.client_mutation_id,
                )

        image = input.image
        if image:
            try:
                image = (await file_sender(info)).file(
                    image, USER_PICTURE_FOLDERS, saved=[previous_image_name]
                )
            except GraphQLError as exc:
                return UpdateUserResponse(
                    success=False,
                    message=str(exc),
                    client_mutation_id=input.client_mutation_id,
                )

        try:

            @sync_to_async
            def persist_updates():
                if input.first_name is not None:
                    target_user.first_name = input.first_name
                if input.last_name is not None:
                    target_user.last_name = input.last_name
                if normalized_input_email is not None:
                    target_user.email = normalized_input_email
                    target_user.username = normalized_input_email
                if image is not None:
                    target_user.image = image
                target_user.role = resolved_role
                target_user.save()
                return target_user

            await persist_updates()

            if image is not None:
                old_blob = await sync_to_async(spare_file_key)(
                    previous_image_name, ("users/", "uploads/")
                )
                if old_blob:
                    await sync_to_async(delete_blob)(old_blob)

            if resolved_tenant_id:
                tenant = await sync_to_async(Tenant.objects.get)(pk=resolved_tenant_id)

                @sync_to_async
                def upsert_tenant_user():
                    return TenantedUser.objects.update_or_create(
                        user=target_user,
                        tenant=tenant,
                        defaults={
                            "is_active": True,
                            "created_by": requester,
                            "updated_by": requester,
                        },
                    )

                await upsert_tenant_user()

            return UpdateUserResponse(
                success=True,
                message="User updated successfully.",
                client_mutation_id=input.client_mutation_id,
            )
        except Exception as exc:
            return UpdateUserResponse(
                success=False,
                message=f"Error updating user: {exc}",
                client_mutation_id=input.client_mutation_id,
            )

    @relay.mutation
    async def change_user_password(
        self,
        info: strawberry.Info,
        input: ChangeUserPasswordInput,
    ) -> UpdateUserResponse:
        """Set a user's password.

        Anyone signed in may change their OWN password. Changing someone
        else's password is Spark-admin only (DB-backed gate, all tenants).
        Clients used to be able to reset the password of anyone sharing one
        of their tenants (incl. Ignite staff and BAs on their roster), which
        is an account takeover; that path is gone.
        """
        requester = info.context.request.user

        if not requester or not getattr(requester, "is_authenticated", False):
            return UpdateUserResponse(
                success=False,
                message="User not authenticated.",
                client_mutation_id=input.client_mutation_id,
            )

        if not input.id and not input.uuid:
            return UpdateUserResponse(
                success=False,
                message="Provide id or uuid to change a user's password.",
                client_mutation_id=input.client_mutation_id,
            )

        if input.password1 != input.password2:
            return UpdateUserResponse(
                success=False,
                message="Passwords do not match.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            target_user_id = resolve_id_to_int(input.id) if input.id else None
            target_user = (
                await sync_to_async(User.objects.get)(pk=target_user_id)
                if input.id
                else await sync_to_async(User.objects.get)(uuid=input.uuid)
            )
        except (User.DoesNotExist, ValueError, TypeError, GraphQLError):
            target_user = None

        is_self = target_user is not None and target_user.pk == getattr(
            requester, "pk", None
        )
        if not is_self:
            role_slug, is_staff, is_super, email = (
                await resolve_request_user_access(requester)
            )
            if not _is_admin_access(role_slug, is_staff, is_super, email):
                # Same message whether or not the target exists, so a
                # non-admin can't probe for user ids.
                _password_line("other_person", getattr(target_user, "pk", None), "not_allowed")
                return UpdateUserResponse(
                    success=False,
                    message="You can only change your own password.",
                    client_mutation_id=input.client_mutation_id,
                )
            if target_user is None:
                return UpdateUserResponse(
                    success=False,
                    message="User not found.",
                    client_mutation_id=input.client_mutation_id,
                )

        try:
            await sync_to_async(validate_password)(input.password1, user=target_user)
        except DjangoValidationError as exc:
            return UpdateUserResponse(
                success=False,
                message=" ".join(exc.messages) or "Password does not meet security requirements.",
                client_mutation_id=input.client_mutation_id,
            )

        try:

            @sync_to_async
            def persist_password():
                target_user.set_password(input.password1)
                target_user.save()
                _revoke_user_sessions(target_user.id, reason="password_changed")

            await persist_password()
            _password_line(
                "own" if is_self else "other_person", getattr(target_user, "pk", None)
            )

            return UpdateUserResponse(
                success=True,
                message="Password updated successfully.",
                client_mutation_id=input.client_mutation_id,
            )
        except Exception as exc:
            return UpdateUserResponse(
                success=False,
                message=f"Error updating password: {exc}",
                client_mutation_id=input.client_mutation_id,
            )


@strawberry.type
class AmbassadorUserMutations:
    @relay.mutation
    async def change_user_password(
        self,
        info: strawberry.Info,
        input: ChangeUserPasswordInput,
    ) -> UpdateUserResponse:
        requester = info.context.request.user

        if not requester.is_authenticated:
            return UpdateUserResponse(
                success=False,
                message="User not authenticated.",
                client_mutation_id=input.client_mutation_id,
            )

        if input.password1 != input.password2:
            return UpdateUserResponse(
                success=False,
                message="Passwords do not match.",
                client_mutation_id=input.client_mutation_id,
            )

        if len(input.password1 or "") < 8:
            return UpdateUserResponse(
                success=False,
                message="Password must be at least 8 characters.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            await sync_to_async(validate_password)(input.password1, user=requester)
        except DjangoValidationError as exc:
            return UpdateUserResponse(
                success=False,
                message=" ".join(exc.messages) or "Password does not meet security requirements.",
                client_mutation_id=input.client_mutation_id,
            )

        try:

            @sync_to_async
            def persist_password():
                requester.set_password(input.password1)
                # Clear the force-change flag if it was set (admin-
                # created BA flow). No-op for users who set their own
                # password originally.
                requester.requires_password_change = False
                requester.save(
                    update_fields=["password", "requires_password_change"],
                )
                _revoke_user_sessions(requester.id, reason="password_changed")

            await persist_password()
            _password_line("own", requester.pk)

            return UpdateUserResponse(
                success=True,
                message="Password updated successfully.",
                client_mutation_id=input.client_mutation_id,
            )
        except Exception as exc:
            return UpdateUserResponse(
                success=False,
                message=f"Error updating password: {exc}",
                client_mutation_id=input.client_mutation_id,
            )


# Clients - variable role_id
@strawberry.type
class ClientsCustomRegister:
    @relay.mutation
    async def register(
        self,
        info: strawberry.Info,
        input: ClientRegisterInput,
    ) -> RegisterResponse:
        # Resolve role_id from the enum slug
        try:
            role = await sync_to_async(Role.objects.get)(slug=input.role.value)
            resolved_role_id = role.id
        except Role.DoesNotExist:
            return RegisterResponse(
                success=False,
                message=f"Invalid role: {input.role.value}",
                client_mutation_id=input.client_mutation_id,
            )

        # Handle optional tenant_id
        resolved_tenant_id = (
            resolve_id_to_int(input.tenant_id) if input.tenant_id else None
        )

        # Auto-verify when an authenticated admin (spark-admin or client) is
        # creating this client — in the admin "create client" flow they make
        # AND vouch for the RMM's email, so the activation-email gate only
        # stranded admin-created clients at "Please verify your account"
        # (e.g. Stone House Bread — see verify_user PR #803). Anonymous /
        # self-service registration is NOT auto-verified (still must confirm
        # the email), so this opens no public self-verify hole.
        error, is_admin_caller = await _register_policy(
            info, role.slug, input.email, resolved_tenant_id
        )
        if error:
            return RegisterResponse(
                success=False,
                message=error,
                client_mutation_id=input.client_mutation_id,
            )

        return await register_user_with_role(
            first_name=input.first_name,
            email=input.email,
            password1=input.password1,
            password2=input.password2,
            role_id=resolved_role_id,
            tenant_id=resolved_tenant_id,
            auto_verify=is_admin_caller,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def social_auth_google(
        self,
        info: strawberry.Info,
        input: GoogleSocialAuthInput,
    ) -> SocialAuthResponse:
        return await BaseSocialAuthMutations.social_auth_google(
            access_token=input.access_token,
            id_token=input.id_token,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def social_auth_apple(
        self,
        info: strawberry.Info,
        input: AppleSocialAuthInput,
    ) -> SocialAuthResponse:
        return await BaseSocialAuthMutations.social_auth_apple(
            identity_token=input.identity_token,
            client_mutation_id=input.client_mutation_id,
        )


@strawberry.input
class CreateTenantInput(SparkGraphQLInput):
    name: str
    image: str | None = None


@strawberry.type
class CreateTenantResponse:
    success: bool
    message: str
    tenant: TenantType | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class UpdateTenantInput(SparkGraphQLInput):
    id: strawberry.ID
    name: str | None = None
    image: str | None = None


@strawberry.input
class SetLinkedSheetInput(SparkGraphQLInput):
    """Set or clear the Master-Tracker-linked Google Sheet for a tenant."""

    # Defaults to the active tenant when omitted.
    tenant_id: strawberry.ID | None = None
    # Empty string / null clears the link.
    sheet_url: str | None = None


@strawberry.input
class SetDefaultExternalRmmInput(SparkGraphQLInput):
    """Set or clear the user that ALL external (public-form) requests for
    a tenant route to. Overrides territory routing while set."""

    # Defaults to the active tenant when omitted.
    tenant_id: strawberry.ID | None = None
    # The recipient. Null / empty clears it (back to territory routing).
    user_id: strawberry.ID | None = None


@strawberry.type
class UpdateTenantResponse:
    success: bool
    message: str
    tenant: TenantType | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class TenantThemeResponse:
    success: bool
    message: str
    theme: TenantThemeType | None = None
    client_mutation_id: strawberry.ID | None = None


# Tiny mixin so the linked-sheet mutation can be exposed on BOTH the spark
# (admin) schema AND the clients schema. The current admin frontend talks to
# the clients GraphQL endpoint, so without this split the mutation was
# unreachable from the actual production UI ("Cannot query field setLinkedSheet
# on type 'Mutation'"). Per-tenant scoping is already enforced inside the
# resolver — auth check + tenant lookup happen on every call.
@strawberry.type
class LinkedSheetMutations:
    @relay.mutation
    async def set_linked_sheet(
        self,
        info: strawberry.Info,
        input: SetLinkedSheetInput,
    ) -> UpdateTenantResponse:
        """Set or clear the tenant's linked Master-Tracker Google Sheet.

        Stored on Tenant.linked_sheet_url. Front-end LinkedSheetChip
        and per-page deep-link buttons read it from the tenant query
        instead of localStorage so every teammate sees the same link
        from every device. Phase-2 sync workers also use this URL.

        Auth: any signed-in user in the tenant can set/clear. Tenant
        membership is verified via user.get_tenant() — a client user
        can only update their own tenant's linked sheet.
        """
        from urllib.parse import urlparse

        user = info.context.request.user
        allowed, is_spark_admin, _is_client, error = await _check_client_or_spark_admin(
            user
        )
        if not allowed:
            return UpdateTenantResponse(
                success=False,
                message=error or "You do not have permission to manage linked sheets.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            if input.tenant_id:
                tenant_id = resolve_id_to_int(input.tenant_id)
            else:
                bound = await sync_to_async(user.get_tenant)()
                tenant_id = bound.id if bound else None
            if not tenant_id:
                return UpdateTenantResponse(
                    success=False,
                    message="No tenant in scope.",
                    client_mutation_id=input.client_mutation_id,
                )
            if not is_spark_admin:
                allowed_tenant_ids = await _get_active_tenant_ids(user)
                if tenant_id not in allowed_tenant_ids:
                    return UpdateTenantResponse(
                        success=False,
                        message="You do not have permission to manage this tenant.",
                        client_mutation_id=input.client_mutation_id,
                    )
            tenant = await sync_to_async(Tenant.objects.get)(pk=tenant_id)
        except (Tenant.DoesNotExist, GraphQLError, ValueError, TypeError):
            return UpdateTenantResponse(
                success=False,
                message="Tenant not found.",
                client_mutation_id=input.client_mutation_id,
            )

        url = (input.sheet_url or "").strip()
        if url:
            parsed = urlparse(url)
            if parsed.scheme != "https":
                return UpdateTenantResponse(
                    success=False,
                    message="Sheet URL must start with https://.",
                    client_mutation_id=input.client_mutation_id,
                )
            if (parsed.hostname or "").lower() != "docs.google.com":
                return UpdateTenantResponse(
                    success=False,
                    message="That doesn't look like a Google Sheets URL.",
                    client_mutation_id=input.client_mutation_id,
                )

        @sync_to_async
        def save():
            tenant.linked_sheet_url = url or None
            tenant.updated_by = user
            tenant.save(
                update_fields=["linked_sheet_url", "updated_by", "updated_at"]
            )
            return tenant

        try:
            saved = await save()
        except Exception as exc:
            return UpdateTenantResponse(
                success=False,
                message=f"Could not save: {exc}",
                client_mutation_id=input.client_mutation_id,
            )

        return UpdateTenantResponse(
            success=True,
            message="Linked sheet cleared." if not url else "Linked sheet saved.",
            tenant=saved,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation
    async def set_default_external_rmm(
        self,
        info: strawberry.Info,
        input: SetDefaultExternalRmmInput,
    ) -> UpdateTenantResponse:
        """Set / clear the user all external (public-form) requests route to.

        When set, `assign_rmm_for_request` assigns this user as the RMM on
        every public-form request for the tenant, overriding territory
        logic. Null user_id clears it. Exposed on the clients schema (the
        admin UI's endpoint); tenant membership verified via get_tenant.
        """
        from tenants.models import TenantedUser
        from django.core.exceptions import MultipleObjectsReturned

        user = info.context.request.user
        allowed, is_spark_admin, _is_client, error = await _check_client_or_spark_admin(
            user
        )
        if not allowed:
            return UpdateTenantResponse(
                success=False,
                message=error or "You do not have permission to manage tenant routing.",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            if input.tenant_id:
                tenant_id = resolve_id_to_int(input.tenant_id)
            else:
                bound = await sync_to_async(user.get_tenant)()
                tenant_id = bound.id if bound else None
            if not tenant_id:
                return UpdateTenantResponse(
                    success=False,
                    message="No tenant in scope.",
                    client_mutation_id=input.client_mutation_id,
                )
            if not is_spark_admin:
                allowed_tenant_ids = await _get_active_tenant_ids(user)
                if tenant_id not in allowed_tenant_ids:
                    return UpdateTenantResponse(
                        success=False,
                        message="You do not have permission to manage this tenant.",
                        client_mutation_id=input.client_mutation_id,
                    )
            tenant = await sync_to_async(Tenant.objects.get)(pk=tenant_id)
        except MultipleObjectsReturned:
            # Multi-tenant admin (e.g. Ignite) with no tenant_id passed — the
            # user.get_tenant() fallback can't disambiguate among their many
            # memberships. The UI sends tenantId; this just turns any caller
            # that doesn't into a clean error instead of a 500.
            return UpdateTenantResponse(
                success=False,
                message=(
                    "Couldn't determine which workspace to update — "
                    "reload the page and try again."
                ),
                client_mutation_id=input.client_mutation_id,
            )
        except (Tenant.DoesNotExist, GraphQLError, ValueError, TypeError):
            return UpdateTenantResponse(
                success=False,
                message="Tenant not found.",
                client_mutation_id=input.client_mutation_id,
            )

        target_id: int | None = None
        if input.user_id not in (None, ""):
            try:
                target_id = resolve_id_to_int(input.user_id)
            except (GraphQLError, ValueError, TypeError):
                return UpdateTenantResponse(
                    success=False,
                    message="Invalid user id.",
                    client_mutation_id=input.client_mutation_id,
                )
            is_member = await sync_to_async(
                lambda: TenantedUser.objects.filter(
                    tenant_id=tenant_id, user_id=target_id, is_active=True
                ).exists()
            )()
            if not is_member:
                return UpdateTenantResponse(
                    success=False,
                    message="That user isn't an active member of this tenant.",
                    client_mutation_id=input.client_mutation_id,
                )

        @sync_to_async
        def save():
            tenant.default_external_rmm_id = target_id
            tenant.updated_by = user
            tenant.save(
                update_fields=[
                    "default_external_rmm_id",
                    "updated_by",
                    "updated_at",
                ]
            )
            return tenant

        try:
            saved = await save()
        except Exception as exc:
            return UpdateTenantResponse(
                success=False,
                message=f"Could not save: {exc}",
                client_mutation_id=input.client_mutation_id,
            )

        return UpdateTenantResponse(
            success=True,
            message=(
                "External-request routing cleared."
                if target_id is None
                else "External-request routing updated."
            ),
            tenant=saved,
            client_mutation_id=input.client_mutation_id,
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_tenant_recap_recipient_emails(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        emails: str,
    ) -> TenantType | None:
        """Set the brand's explicit recap-approval recipient list.

        Stored verbatim on Tenant.recap_recipient_emails (free text:
        comma/newline/semicolon-separated). When a recap is approved,
        recaps.mutations parses this list and emails each address on top
        of the RMM, the tenant's client-role users, and the requestor —
        so brands without a client-role user still receive their recaps.
        Pass "" to clear. Returns the updated Tenant.

        Auth: platform admins (staff/superuser/spark-admin/
        @igniteproductions.co) may set ANY tenant; a client-role user may
        set ONLY a tenant they actively belong to. Mirrors the posture of
        the other tenant mutations on the clients schema.
        """
        request_user = info.context.request.user
        (
            allowed,
            is_spark_admin,
            is_client,
            error_message,
        ) = await _check_client_or_spark_admin(request_user)
        if not allowed:
            raise GraphQLError(error_message)

        try:
            resolved_tenant_id = resolve_id_to_int(tenant_id)
        except (GraphQLError, ValueError, TypeError):
            raise GraphQLError("Invalid tenant ID.")

        # Clients are confined to their own tenant(s); platform admins are not.
        if is_client and not is_spark_admin:
            tenant_ids = await _get_active_tenant_ids(request_user)
            if resolved_tenant_id not in tenant_ids:
                raise GraphQLError(
                    "You do not have permission to update this tenant."
                )

        try:
            tenant = await sync_to_async(Tenant.objects.get)(pk=resolved_tenant_id)
        except Tenant.DoesNotExist:
            raise GraphQLError("Tenant not found.")

        @sync_to_async
        def save():
            tenant.recap_recipient_emails = emails or ""
            tenant.updated_by = request_user
            tenant.save(
                update_fields=[
                    "recap_recipient_emails",
                    "updated_by",
                    "updated_at",
                ]
            )
            return tenant

        return await save()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_tenant_recap_skip_emails(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        emails: str,
    ) -> TenantType | None:
        """Set who is left off this brand's approved-recap email.

        Stored verbatim on Tenant.recap_skip_emails. The people listed keep
        their login and everything they can see; they just stop getting this
        brand's approved recaps by email. Pass "" to clear.

        Staff only: this takes mail away from a named person, so a client
        cannot do it to a colleague.
        """
        request_user = info.context.request.user
        allowed, is_spark_admin, _is_client, error_message = (
            await _check_client_or_spark_admin(request_user)
        )
        if not allowed:
            raise GraphQLError(error_message)
        if not is_spark_admin:
            raise GraphQLError("Only Ignite staff can change who is skipped.")

        try:
            resolved_tenant_id = resolve_id_to_int(tenant_id)
        except (GraphQLError, ValueError, TypeError):
            raise GraphQLError("Invalid tenant ID.")

        try:
            tenant = await sync_to_async(Tenant.objects.get)(pk=resolved_tenant_id)
        except Tenant.DoesNotExist:
            raise GraphQLError("Tenant not found.")

        @sync_to_async
        def save():
            tenant.recap_skip_emails = emails or ""
            tenant.updated_by = request_user
            tenant.save(
                update_fields=["recap_skip_emails", "updated_by", "updated_at"]
            )
            return tenant

        return await save()


@strawberry.type
class SparkTenantMutations(LinkedSheetMutations):
    @relay.mutation
    async def create_tenant(
        self,
        info: strawberry.Info,
        input: CreateTenantInput,
    ) -> CreateTenantResponse:
        user = info.context.request.user

        if not user.is_authenticated:
            return CreateTenantResponse(
                success=False,
                message="User not authenticated.",
                client_mutation_id=input.client_mutation_id,
            )

        # Check if user is spark-admin
        try:
            from utils.graphql.permissions import IGNITE_ADMIN_EXCLUDE
            _excluded = (
                getattr(user, "email", "") or ""
            ).lower() in IGNITE_ADMIN_EXCLUDE
            is_spark_admin = (
                False if _excluded else await user.role.is_spark_admin
            )
            if not is_spark_admin:
                return CreateTenantResponse(
                    success=False,
                    message="You do not have permission to perform this action.",
                    client_mutation_id=input.client_mutation_id,
                )
        except Exception as e:
            return CreateTenantResponse(
                success=False,
                message=f"Error checking permissions: {e}",
                client_mutation_id=input.client_mutation_id,
            )

        random_chars = "".join(
            random.choices(string.ascii_letters + string.digits, k=4)
        )
        slugified_name = slugify(input.name).replace("_", "-").strip("-")
        request_url_name = f"{random_chars}-{slugified_name}".lower()

        image = input.image
        try:
            if image:
                image = (await file_sender(info)).file(image, CATALOG_PICTURE_FOLDERS)

            @sync_to_async
            def create_tenant_record():
                with transaction.atomic():
                    tenant = Tenant.objects.create(
                        name=input.name,
                        slug=slugified_name,
                        request_url_name=request_url_name,
                        image=image,
                        created_by=user,
                    )

                    def create_statuses(
                        model_cls,
                        include_default_flag: bool,
                        templates=DEFAULT_STATUS_TEMPLATES,
                    ):
                        for status in templates:
                            status_slug = status.get("slug") or slugify(status["name"])
                            payload = {
                                "name": status["name"],
                                "slug": status_slug,
                                "tenant": tenant,
                                "created_by": user,
                            }
                            if include_default_flag:
                                payload["is_default"] = status["is_default"]
                            model_cls.objects.create(**payload)

                    # Status templates
                    create_statuses(RequestStatus, include_default_flag=True)
                    create_statuses(EventStatus, include_default_flag=True)
                    create_statuses(
                        JobStatus,
                        include_default_flag=False,
                        templates=DEFAULT_JOB_STATUS_TEMPLATES,
                    )
                    create_statuses(
                        AttendanceStatus,
                        include_default_flag=False,
                        templates=DEFAULT_ATTENDANCE_STATUS_TEMPLATES,
                    )

                    # Event types
                    for event_type in DEFAULT_EVENT_TYPES:
                        EventType.objects.create(
                            name=event_type["name"],
                            slug=event_type.get("slug") or slugify(event_type["name"]),
                            tenant=tenant,
                            created_by=user,
                            is_default=event_type["is_default"],
                        )

                    # Request types
                    for request_type in DEFAULT_REQUEST_TYPES:
                        RequestType.objects.create(
                            name=request_type,
                            tenant=tenant,
                            created_by=user,
                        )

                    # Rate types
                    for rate_type in DEFAULT_RATE_TYPES:
                        RateType.objects.create(
                            name=rate_type,
                            tenant=tenant,
                            created_by=user,
                        )

                    # Recap categories
                    for recap_category in DEFAULT_FILE_RECAP_CATEGORIES:
                        FileRecapCategory.objects.create(
                            name=recap_category,
                            tenant=tenant,
                            created_by=user,
                        )

                    # Types of good
                    for type_of_good in DEFAULT_TYPES_OF_GOOD:
                        TypeOfGood.objects.create(
                            name=type_of_good,
                            tenant=tenant,
                            created_by=user,
                        )

                    # Skills (Skill model is global, no tenant FK) — create
                    # only the ones that don't exist yet. Skill.name has no
                    # unique constraint, so an unconditional create() here
                    # duplicated the whole default list on EVERY tenant
                    # creation. filter().exists() (not get_or_create) so
                    # pre-existing duplicates can't raise MultipleObjects.
                    for skill in DEFAULT_SKILLS:
                        if not Skill.objects.filter(name__iexact=skill).exists():
                            Skill.objects.create(
                                name=skill,
                                created_by=user,
                            )

                return tenant

            tenant = await create_tenant_record()

            return CreateTenantResponse(
                success=True,
                message="Tenant created successfully.",
                tenant=tenant,
                client_mutation_id=input.client_mutation_id,
            )

        except Exception as e:
            return CreateTenantResponse(
                success=False,
                message=f"Error creating tenant: {e}",
                client_mutation_id=input.client_mutation_id,
            )

    @relay.mutation
    async def update_tenant(
        self,
        info: strawberry.Info,
        input: UpdateTenantInput,
    ) -> UpdateTenantResponse:
        user = info.context.request.user

        if not user.is_authenticated:
            return UpdateTenantResponse(
                success=False,
                message="User not authenticated.",
                client_mutation_id=input.client_mutation_id,
            )

        # Check if user is spark-admin
        try:
            from utils.graphql.permissions import IGNITE_ADMIN_EXCLUDE
            _excluded = (
                getattr(user, "email", "") or ""
            ).lower() in IGNITE_ADMIN_EXCLUDE
            is_spark_admin = (
                False if _excluded else await user.role.is_spark_admin
            )
            if not is_spark_admin:
                return UpdateTenantResponse(
                    success=False,
                    message="You do not have permission to perform this action.",
                    client_mutation_id=input.client_mutation_id,
                )
        except Exception as e:
            return UpdateTenantResponse(
                success=False,
                message=f"Error checking permissions: {e}",
                client_mutation_id=input.client_mutation_id,
            )

        try:
            tenant_id = resolve_id_to_int(input.id)
            tenant = await sync_to_async(Tenant.objects.get)(pk=tenant_id)
        except Tenant.DoesNotExist:
            return UpdateTenantResponse(
                success=False,
                message="Tenant not found.",
                client_mutation_id=input.client_mutation_id,
            )

        previous_image_name = tenant.image.name if tenant.image else None

        image = input.image
        try:
            if image:
                image = (await file_sender(info)).file(
                    image, CATALOG_PICTURE_FOLDERS, saved=[previous_image_name]
                )

            @sync_to_async
            def update_tenant_record():
                if input.name:
                    tenant.name = input.name
                    # Generate new request_url_name when name is updated
                    random_chars = "".join(
                        random.choices(string.ascii_letters + string.digits, k=4)
                    )
                    slugified_name = slugify(input.name)
                    tenant.request_url_name = f"{slugified_name}-{random_chars}".lower()
                if image is not None:
                    tenant.image = image

                tenant.updated_by = user
                tenant.save()
                return tenant

            updated_tenant = await update_tenant_record()

            if image is not None:
                old_blob = await sync_to_async(spare_file_key)(
                    previous_image_name, CATALOG_PICTURE_FOLDERS
                )
                if old_blob:
                    await sync_to_async(delete_blob)(old_blob)

            return UpdateTenantResponse(
                success=True,
                message="Tenant updated successfully.",
                tenant=updated_tenant,
                client_mutation_id=input.client_mutation_id,
            )
        except Exception as e:
            return UpdateTenantResponse(
                success=False,
                message=f"Error updating tenant: {e}",
                client_mutation_id=input.client_mutation_id,
            )



@strawberry.type
class TenantThemeMutations:
    @relay.mutation
    async def upsert_tenant_theme(
        self,
        info: strawberry.Info,
        input: CreateOrUpdateTenantThemeInput,
    ) -> TenantThemeResponse:
        """
        Create or update a TenantTheme for a given tenant and color scheme.

        Spark-admins can manage any tenant theme. Clients can manage themes for their own tenant(s).
        """
        user = info.context.request.user

        if not user.is_authenticated:
            return TenantThemeResponse(
                success=False,
                message="User not authenticated.",
                client_mutation_id=input.client_mutation_id,
                theme=None,
            )

        # Check if user is spark-admin or client
        try:
            is_spark_admin = await user.role.is_spark_admin
            is_client = await user.role.is_client
            if not (is_spark_admin or is_client):
                return TenantThemeResponse(
                    success=False,
                    message="You do not have permission to manage tenant themes.",
                    client_mutation_id=input.client_mutation_id,
                    theme=None,
                )
        except Exception as e:
            return TenantThemeResponse(
                success=False,
                message=f"Error checking permissions: {e}",
                client_mutation_id=input.client_mutation_id,
                theme=None,
            )

        try:
            resolved_tenant_id = resolve_id_to_int(input.tenant_id)
        except (TypeError, ValueError, GraphQLError):
            return TenantThemeResponse(
                success=False,
                message="Invalid tenantId.",
                client_mutation_id=input.client_mutation_id,
                theme=None,
            )

        if is_client:
            active_tenant_ids = await _get_active_tenant_ids(user)
            if resolved_tenant_id not in active_tenant_ids:
                return TenantThemeResponse(
                    success=False,
                    message="You do not have permission to manage this tenant theme.",
                    client_mutation_id=input.client_mutation_id,
                    theme=None,
                )

        # Resolve target tenant
        try:
            tenant = await sync_to_async(Tenant.objects.get)(pk=resolved_tenant_id)
        except Tenant.DoesNotExist:
            return TenantThemeResponse(
                success=False,
                message="Tenant not found.",
                client_mutation_id=input.client_mutation_id,
                theme=None,
            )

        # Upsert theme by (tenant, color_scheme)
        def _upsert_theme():
            defaults = {
                "name": input.name if input.name is not None else "default",
                "updated_by": user,
            }
            if input.css_variables is not None:
                defaults["css_variables"] = input.css_variables

            theme, created = TenantTheme.objects.update_or_create(
                tenant=tenant,
                color_scheme=input.color_scheme.value,
                defaults=defaults,
            )
            if created and theme.created_by_id is None:
                theme.created_by = user
                theme.save(update_fields=["created_by"])
            return theme

        try:
            theme = await sync_to_async(_upsert_theme)()
        except Exception as e:
            return TenantThemeResponse(
                success=False,
                message=f"Error saving tenant theme: {e}",
                client_mutation_id=input.client_mutation_id,
                theme=None,
            )

        return TenantThemeResponse(
            success=True,
            message="Tenant theme saved successfully.",
            client_mutation_id=input.client_mutation_id,
            theme=theme,
        )
