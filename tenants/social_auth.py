import logging

import strawberry
from django.conf import settings
from django.contrib.auth import get_user_model
from gqlauth.core.utils import get_token
from asgiref.sync import sync_to_async
from .models import Role, TenantedUser, Tenant
from utils.ambassador_sign_in import (
    AMBASSADOR_SIGN_IN_OFF_MESSAGE,
    sign_in_refused_async,
)
from gqlauth.models import RefreshToken
from utils import security_log
from utils.utils import ROLE_ID

from gqlauth.jwt.types_ import TokenType

logger = logging.getLogger(__name__)
User = get_user_model()


@strawberry.type
class SocialAuthResponse:
    success: bool
    message: str
    token: str | None = None
    refresh_token: str | None = None
    client_mutation_id: strawberry.ID | None = None


async def authenticate_or_create_social_user(
    email: str,
    first_name: str = "",
    last_name: str = "",
    provider: str = "google",
    role_id: int | None = None,
    tenant_id: int | None = None,
) -> tuple[User, bool]:
    """
    Authenticate existing user or create new one from social auth.
    Returns (user, is_new_user)

    This is based on the original one that was created for the authentication backend.
    The one located in the .mutations.py file.

    @TODO: Probably it would be better to use the same function for both authentication and social auth in the near future.
    """
    existing = await sync_to_async(
        User.objects.filter(email__iexact=(email or "").strip()).order_by("pk").first
    )()

    if existing is not None:
        return existing, False
    else:
        # Create new user
        @sync_to_async
        def create_user():
            default_role_id = role_id or ROLE_ID.Ambassadors
            role = Role.objects.get(pk=default_role_id)

            user = User.objects.create(
                first_name=first_name,
                last_name=last_name,
                username=email,
                email=email,
                role=role,
                is_active=True,
            )
            return user

        user = await create_user()

        # Handle tenant association if needed
        if tenant_id:
            try:
                tenant = await sync_to_async(Tenant.objects.get)(pk=tenant_id)

                @sync_to_async
                def create_tenant_user():
                    return TenantedUser.objects.create(
                        user=user,
                        tenant=tenant,
                        is_active=True
                    )
                await create_tenant_user()
            except Exception:
                logger.warning(
                    "Failed creating TenantedUser for user=%s tenant_id=%s",
                    getattr(user, "id", None),
                    tenant_id,
                    exc_info=True,
                )

        return user, True


class BaseSocialAuthMutations:
    @staticmethod
    @security_log.signs_in("google")
    async def social_auth_google(
        access_token: str | None = None,
        id_token: str | None = None,
        role_id: int | None = None,
        tenant_id: int | None = None,
        client_mutation_id: strawberry.ID | None = None,
    ) -> SocialAuthResponse:
        """Authenticate with a Google GIS id_token (preferred) or access token.

        Web Sign-in-with-Google should send the GIS credential JWT
        (``id_token``). The older implicit popup still sends
        ``access_token`` and we resolve email via Google's userinfo API.
        """
        try:
            email = ""
            first_name = ""
            last_name = ""
            email_verified = False

            id_tok = (id_token or "").strip()
            access = (access_token or "").strip()

            if id_tok:
                from tenants.oauth import (
                    OAuthVerificationError,
                    verify_google_id_token,
                )

                try:
                    identity = await sync_to_async(verify_google_id_token)(id_tok)
                except OAuthVerificationError as exc:
                    security_log.attempt(reason="bad_proof")
                    return SocialAuthResponse(
                        success=False,
                        message=str(exc) or "Invalid Google id token",
                        client_mutation_id=client_mutation_id,
                    )
                email = identity.email
                email_verified = bool(identity.email_verified)
                first_name = identity.first_name or ""
                last_name = identity.last_name or ""
            elif access:
                import httpx

                allowed_audiences = set(getattr(settings, "GOOGLE_OAUTH_AUDIENCES", []) or [])
                async with httpx.AsyncClient(timeout=10.0) as client:
                    tokeninfo_resp = await client.get(
                        "https://oauth2.googleapis.com/tokeninfo",
                        params={"access_token": access},
                    )
                    if tokeninfo_resp.status_code != 200:
                        return SocialAuthResponse(
                            success=False,
                            message="Invalid Google access token",
                            client_mutation_id=client_mutation_id,
                        )
                    token_info = tokeninfo_resp.json()
                    token_aud = (
                        (token_info.get("aud") or token_info.get("azp") or "").strip()
                    )
                    if not allowed_audiences or token_aud not in allowed_audiences:
                        return SocialAuthResponse(
                            success=False,
                            message="Invalid Google access token",
                            client_mutation_id=client_mutation_id,
                        )

                    response = await client.get(
                        "https://www.googleapis.com/oauth2/v2/userinfo",
                        headers={"Authorization": f"Bearer {access}"},
                    )

                    if response.status_code != 200:
                        return SocialAuthResponse(
                            success=False,
                            message="Invalid Google access token",
                            client_mutation_id=client_mutation_id,
                        )

                    user_info = response.json()

                email = (user_info.get("email") or "").strip()
                email_verified = bool(user_info.get("verified_email"))
                first_name = user_info.get("given_name", "") or ""
                last_name = user_info.get("family_name", "") or ""
            else:
                return SocialAuthResponse(
                    success=False,
                    message="Missing Google credential",
                    client_mutation_id=client_mutation_id,
                )

            if not email:
                return SocialAuthResponse(
                    success=False,
                    message="Unable to get email from Google",
                    client_mutation_id=client_mutation_id,
                )

            security_log.attempt(who=email)
            if not email_verified:
                security_log.attempt(reason="not_verified")
                return SocialAuthResponse(
                    success=False,
                    message="Google hasn't verified this email address.",
                    client_mutation_id=client_mutation_id,
                )

            existing_user = await sync_to_async(
                User.objects.filter(email__iexact=email).order_by("pk").first
            )()
            security_log.attempt(user=existing_user)
            if existing_user is None or not existing_user.is_active:
                security_log.attempt(reason="turned_off" if existing_user else "unknown_account")
                return SocialAuthResponse(
                    success=False,
                    message="Unable to sign in with this account. Ask your Ignite contact for an invite.",
                    client_mutation_id=client_mutation_id,
                )
            if await sign_in_refused_async(existing_user):
                return SocialAuthResponse(
                    success=False,
                    message=AMBASSADOR_SIGN_IN_OFF_MESSAGE,
                    client_mutation_id=client_mutation_id,
                )

            user, is_new = await authenticate_or_create_social_user(
                email=email,
                first_name=first_name,
                last_name=last_name,
                provider="google",
                role_id=role_id,
                tenant_id=tenant_id,
            )

            # Google vouched for this inbox (email_verified above): record it,
            # so a staffer left unverified regains Ignite-domain access.
            from gqlauth.models import UserStatus

            await sync_to_async(UserStatus.objects.update_or_create)(
                user=user, defaults={"verified": True, "archived": False}
            )

            token = TokenType.from_user(user)
            refresh_token_obj = await sync_to_async(RefreshToken.from_user)(user)
            refresh_token = refresh_token_obj.token

            message = "Google authentication successful"
            if is_new:
                message += " - Account created"

            return SocialAuthResponse(
                success=True,
                message=message,
                token=token.token,
                refresh_token=refresh_token,
                client_mutation_id=client_mutation_id,
            )

        except Exception as e:
            return SocialAuthResponse(
                success=False,
                message=f"Error during Google authentication: {str(e)}",
                client_mutation_id=client_mutation_id,
            )

    @staticmethod
    @security_log.signs_in("apple")
    async def social_auth_apple(
        identity_token: str,
        role_id: int | None = None,
        tenant_id: int | None = None,
        client_mutation_id: strawberry.ID | None = None,
    ) -> SocialAuthResponse:
        """
        Authenticate with Apple Sign In identity token.
        Returns JWT tokens compatible with strawberry-django-auth.
        """
        try:
            # The signature was never checked here, so a hand-made token
            # carrying any email logged in as that user (or created one with
            # this schema's role, e.g. spark-admin). Verify against Apple's
            # keys and, like the Google path, only sign in EXISTING accounts.
            from tenants.oauth import OAuthVerificationError, verify_apple_id_token

            try:
                identity = await sync_to_async(verify_apple_id_token)(
                    identity_token
                )
            except OAuthVerificationError as exc:
                security_log.attempt(reason="bad_proof")
                return SocialAuthResponse(
                    success=False,
                    message=str(exc) or "Invalid Apple identity token",
                    client_mutation_id=client_mutation_id,
                )

            email = identity.email
            security_log.attempt(who=email)
            if not email or not identity.email_verified:
                security_log.attempt(reason="not_verified")
                return SocialAuthResponse(
                    success=False,
                    message="Unable to get a verified email from Apple token",
                    client_mutation_id=client_mutation_id,
                )
            existing_user = await sync_to_async(
                User.objects.filter(email__iexact=email).order_by("pk").first
            )()
            security_log.attempt(user=existing_user)
            if existing_user is None or not existing_user.is_active:
                security_log.attempt(reason="turned_off" if existing_user else "unknown_account")
                return SocialAuthResponse(
                    success=False,
                    message="Unable to sign in with this account. Ask your Ignite contact for an invite.",
                    client_mutation_id=client_mutation_id,
                )
            if await sign_in_refused_async(existing_user):
                return SocialAuthResponse(
                    success=False,
                    message=AMBASSADOR_SIGN_IN_OFF_MESSAGE,
                    client_mutation_id=client_mutation_id,
                )
            first_name = identity.first_name or ""
            last_name = identity.last_name or ""

            # Authenticate or create user
            user, is_new = await authenticate_or_create_social_user(
                email=email,
                first_name=first_name,
                last_name=last_name,
                provider='apple',
                role_id=role_id,
                tenant_id=tenant_id,
            )

            # Generate JWT tokens using gqlauth
            token = await sync_to_async(get_token)(user, "authentication")
            refresh_token = await sync_to_async(get_token)(user, "refresh")

            message = "Apple authentication successful"
            if is_new:
                message += " - Account created"

            return SocialAuthResponse(
                success=True,
                message=message,
                token=token,
                refresh_token=refresh_token,
                client_mutation_id=client_mutation_id,
            )

        except Exception as e:
            return SocialAuthResponse(
                success=False,
                message=f"Error during Apple authentication: {str(e)}",
                client_mutation_id=client_mutation_id,
            )
