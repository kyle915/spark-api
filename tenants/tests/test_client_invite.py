"""
Client-invite flow: the welcome email, its 7-day token, and the bulk
inviteClientUsers mutation.

Kyle's rules encoded here:
  1. A NEW client gets ONE welcome email offering all three sign-in paths
     (set password / Google SSO / one-click magic link) on a 7-day token —
     not the 30-minute bare magic link that dead-ended invites before.
  2. The invite token works in BOTH loginWithMagicToken (one-click) and
     confirmPasswordReset (set password) — same token, two pages.
  3. Bulk invite NEVER emails someone who already has a Spark account;
     existing users just get the tenant link. Only brand-new accounts get
     the welcome email.
  4. Bulk invite is spark-admin-only.

Envelope tests render the real template (no email is sent, no network).
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core import signing

from tenants.envelopes import ClientInviteMailer
from tenants.mutations import CLIENT_INVITE_SALT, CLIENT_INVITE_TTL_SECONDS
from tenants.models import TenantedUser
from tenants.tests.base import BaseGraphQLTestCase

User = get_user_model()

SET_PW = "https://client.igniteproductions.co/reset-password/tok-invite"
MAGIC = "https://client.igniteproductions.co/magic/tok-invite"
LOGIN = "https://client.igniteproductions.co/login"


@sync_to_async
def _confirmed_client(case, email):
    """A client who signed up and opened the link in the email."""
    from gqlauth.models import UserStatus

    user = case.create_user(username=email, email=email, role=case.roles["client"])
    UserStatus.objects.filter(user=user).update(verified=True)
    return user


def _mailer(user, **overrides):
    kwargs = dict(
        tenant_name="Liquid Death",
        set_password_link=SET_PW,
        magic_link=MAGIC,
        login_url=LOGIN,
        expires_days=7,
    )
    kwargs.update(overrides)
    return ClientInviteMailer(user, **kwargs)


@pytest.mark.django_db
class TestClientInviteEnvelope(BaseGraphQLTestCase):
    """The email Kyle reviews: subject + body must offer all three ways in."""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.client_role = self.create_role(name="Client", slug="client")
        self.user = self.create_user(
            username="pat@brand-mail.test",
            email="pat@brand-mail.test",
            role=self.client_role,
            first_name="Pat",
        )

    def test_subject_names_the_tenant(self):
        assert (
            _mailer(self.user).envelope().subject
            == "You're invited to Liquid Death on Spark"
        )

    def test_subject_falls_back_without_tenant(self):
        assert (
            _mailer(self.user, tenant_name=None).envelope().subject
            == "You're invited to Spark"
        )

    def test_body_offers_all_three_sign_in_paths(self):
        html = _mailer(self.user).envelope().render_template()
        # 1. Set a password (primary lime CTA)
        assert SET_PW in html
        assert "Set your password" in html
        # 2. Google SSO → the login page, keyed to their email
        assert "Continue with Google" in html
        assert LOGIN in html
        assert "pat@brand-mail.test" in html
        # 3. One-click magic link
        assert MAGIC in html
        assert "One-click sign-in" in html
        # 7-day expiry is spelled out
        assert "7 days" in html

    def test_body_is_a_welcome_not_a_welcome_back(self):
        html = _mailer(self.user).envelope().render_template()
        assert "Welcome to Spark, Pat." in html
        assert "Welcome back" not in html

    def test_actor_is_ignite_productions_not_a_person(self):
        """2026-08-21 review: copy reads 'Ignite Productions just set up …'
        — never the inviter's personal name, and never duplicated."""
        html = _mailer(self.user).envelope().render_template()
        assert "Ignite Productions just set up" in html
        assert "Liquid Death's" in html
        assert html.count("Ignite Productions just set up") == 1

    def test_kyle_cut_blocks_stay_cut(self):
        """2026-08-21 review: no personal-note quote, no BA-app button,
        no paste-this-URL fallback in the client invite."""
        html = _mailer(self.user).envelope().render_template()
        assert "&ldquo;" not in html  # personal-note quote block
        assert "Spark BA app" not in html  # BA app deep-link CTA
        assert "paste this URL" not in html  # raw-URL fallback

    def test_header_is_the_wavy_red_ignite_mark(self):
        """Kyle 2026-08-21: header is a thin burn-pattern strip (no
        wordmark); the wavy wordmark mark lives in the signature. Never
        the flat orange legal squircle or the lime Spark wordmark."""
        html = _mailer(self.user).envelope().render_template()
        header = html.split("Hero copy")[0]
        assert "/email/ignite-burn-strip.jpg" in header
        assert "ignite-wavy-mark.jpg" not in header  # wordmark stays out
        assert "/email/ignite-wavy-mark.jpg" in html  # signature keeps it
        assert "ignite-square-orange.png" not in html
        assert "spark-logo-full.png" not in html

    def test_signature_text_is_black_not_orange(self):
        """Kyle 2026-08-21: signature name + email render black."""
        html = _mailer(self.user).envelope().render_template()
        sig = html.split("Ignite signature block")[1]
        assert "#ef5a2a" not in sig.split("Legal footer")[0]


@pytest.mark.django_db(transaction=True)
class TestClientInviteToken(BaseGraphQLTestCase):
    """The 7-day invite token must open BOTH invite paths."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"

    def _invite_token(self, user) -> str:
        return signing.dumps(
            {"u": user.id, "e": user.email, "k": "invite"},
            salt=CLIENT_INVITE_SALT,
        )

    @pytest.mark.asyncio
    async def test_invite_token_logs_in_via_magic_mutation(self):
        user = await sync_to_async(self.create_user)(
            username="new@client.com",
            email="new@client.com",
            role=self.roles["client"],
        )
        # Inviting a client verifies the account (_ensure_verified), and
        # magic-link sign-in requires a verified account.
        from tenants.mutations import _ensure_verified

        await sync_to_async(_ensure_verified)(user)
        token = self._invite_token(user)

        result = await self._execute_mutation(
            """
            mutation Login($input: LoginWithMagicTokenInput!) {
                loginWithMagicToken(input: $input) { success message token email }
            }
            """,
            {"input": {"token": token}},
            self.endpoint_path,
        )

        assert result.errors is None
        payload = result.data["loginWithMagicToken"]
        assert payload["success"] is True
        assert payload["token"]
        # Real gqlauth JWTs are three base64 segments joined by dots —
        # django.core.signing tokens (get_token) use colons and break
        # Authorization: JWT <token> on the front-end.
        assert payload["token"].count(".") == 2, payload["token"][:40]
        assert payload["email"] == "new@client.com"

    @pytest.mark.asyncio
    async def test_invite_token_sets_password_via_reset_mutation(self):
        user = await sync_to_async(self.create_user)(
            username="setpw@client.com",
            email="setpw@client.com",
            role=self.roles["client"],
        )
        token = self._invite_token(user)

        result = await self._execute_mutation(
            """
            mutation SetPw($input: ConfirmPasswordResetInput!) {
                confirmPasswordReset(input: $input) { success message }
            }
            """,
            {
                "input": {
                    "token": token,
                    "password1": "spark-rocks-123",
                    "password2": "spark-rocks-123",
                }
            },
            self.endpoint_path,
        )

        assert result.errors is None
        assert result.data["confirmPasswordReset"]["success"] is True
        await sync_to_async(user.refresh_from_db)()
        assert await sync_to_async(user.check_password)("spark-rocks-123")

    @pytest.mark.asyncio
    async def test_plain_reset_token_still_works(self):
        """The 30-minute forgot-password flow is untouched."""
        user = await sync_to_async(self.create_user)(
            username="reset@client.com",
            email="reset@client.com",
            role=self.roles["client"],
        )
        token = signing.dumps(
            {"u": user.id, "e": user.email, "k": "pwd"},
            salt="spark.password-reset.v1",
        )

        result = await self._execute_mutation(
            """
            mutation SetPw($input: ConfirmPasswordResetInput!) {
                confirmPasswordReset(input: $input) { success message }
            }
            """,
            {
                "input": {
                    "token": token,
                    "password1": "spark-rocks-123",
                    "password2": "spark-rocks-123",
                }
            },
            self.endpoint_path,
        )

        assert result.errors is None
        assert result.data["confirmPasswordReset"]["success"] is True

    @pytest.mark.asyncio
    async def test_garbage_token_is_invalid_not_expired(self):
        result = await self._execute_mutation(
            """
            mutation Login($input: LoginWithMagicTokenInput!) {
                loginWithMagicToken(input: $input) { success message }
            }
            """,
            {"input": {"token": "not-a-real-token"}},
            self.endpoint_path,
        )

        assert result.errors is None
        payload = result.data["loginWithMagicToken"]
        assert payload["success"] is False
        assert payload["message"] == "Invalid sign-in link."


@pytest.mark.django_db(transaction=True)
class TestInviteUserWelcomeEmail(BaseGraphQLTestCase):
    """inviteUser: client accounts get the workspace invite (new or existing);
    admins and BAs keep the plain 30-minute magic link."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"
        self.tenant = None
        # inviteUser is Spark-admin only; invite as an admin.
        self.admin = self.create_user(
            username="invite-admin@test.com",
            email="invite-admin@test.com",
            role=self.roles["spark_admin"],
        )

    async def _tenant(self):
        if self.tenant is None:
            self.tenant = await sync_to_async(self.create_tenant)(
                name="Liquid Death"
            )
        return self.tenant

    @pytest.mark.asyncio
    async def test_new_client_gets_welcome_invite(self):
        tenant = await self._tenant()

        with patch(
            "tenants.mutations.ClientInviteMailer"
        ) as invite_cls, patch(
            "tenants.mutations.MagicLinkMailer"
        ) as magic_cls:
            invite_cls.return_value.send_async_now = AsyncMock()
            magic_cls.return_value.send_async_now = AsyncMock()

            result = await self._execute_mutation(
                """
                mutation Invite($input: InviteUserInput!) {
                    inviteUser(input: $input) { success message }
                }
                """,
                {
                    "input": {
                        "email": "Pat@Brand-Mail.test",
                        "firstName": "Pat",
                        "role": "client",
                        "tenantId": str(tenant.id),
                        "note": "Welcome aboard!",
                    }
                },
                self.endpoint_path,
                user=self.admin,
            )

        assert result.errors is None
        assert result.data["inviteUser"]["success"] is True
        # Welcome invite went out; the bare magic link did NOT.
        invite_cls.return_value.send_async_now.assert_awaited_once()
        magic_cls.return_value.send_async_now.assert_not_awaited()

        # The mailer got the tenant name and all three links on a 7-day
        # token. (No personal note — Kyle cut that block 2026-08-21.)
        _, kwargs = invite_cls.call_args
        assert kwargs["tenant_name"] == "Liquid Death"
        assert "note" not in kwargs
        assert kwargs["expires_days"] == 7
        assert "/reset-password/" in kwargs["set_password_link"]
        assert "/magic/" in kwargs["magic_link"]
        assert kwargs["login_url"].endswith("/login")
        assert kwargs["set_password_link"].startswith("https://client.igniteproductions.co/")
        assert kwargs["magic_link"].startswith("https://client.igniteproductions.co/")
        assert kwargs["login_url"] == "https://client.igniteproductions.co/login"

        user = await sync_to_async(
            lambda: User.objects.filter(email="pat@brand-mail.test").first()
        )()
        assert user is not None
        assert user.is_active is True  # no activation trap
        assert user.role_id == 3
        # gqlauth verified — password login must NOT hit "Please verify
        # your account" after they set a password from the invite.
        from gqlauth.models import UserStatus

        status = await sync_to_async(
            lambda: UserStatus.objects.filter(user=user).first()
        )()
        assert status is not None and status.verified is True
        link = await sync_to_async(
            lambda: TenantedUser.objects.filter(user=user, tenant=tenant).first()
        )()
        assert link is not None and link.is_active is True

        # And the token in the email really is the 7-day invite salt.
        token = kwargs["magic_link"].rsplit("/magic/", 1)[1]
        payload = signing.loads(
            token, salt=CLIENT_INVITE_SALT, max_age=CLIENT_INVITE_TTL_SECONDS
        )
        assert payload == {"u": user.id, "e": user.email, "k": "invite"}

    @pytest.mark.asyncio
    async def test_existing_client_gets_workspace_invite(self):
        tenant = await self._tenant()
        await _confirmed_client(self, "pat@brand-mail.test")

        with patch(
            "tenants.mutations.ClientInviteMailer"
        ) as invite_cls, patch(
            "tenants.mutations.MagicLinkMailer"
        ) as magic_cls:
            invite_cls.return_value.send_async_now = AsyncMock()
            magic_cls.return_value.send_async_now = AsyncMock()

            result = await self._execute_mutation(
                """
                mutation Invite($input: InviteUserInput!) {
                    inviteUser(input: $input) { success message }
                }
                """,
                {
                    "input": {
                        "email": "pat@brand-mail.test",
                        "role": "client",
                        "tenantId": str(tenant.id),
                    }
                },
                self.endpoint_path,
                user=self.admin,
            )

        assert result.errors is None
        assert result.data["inviteUser"]["success"] is True
        assert "sign-in options" in result.data["inviteUser"]["message"]
        # Existing client: full workspace invite, NOT the bare magic link.
        invite_cls.return_value.send_async_now.assert_awaited_once()
        magic_cls.return_value.send_async_now.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
class TestInviteClientUsersBulk(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"

    async def _admin(self):
        return await sync_to_async(self.create_user)(
            username="kyle@igniteproductions.co",
            email="kyle@igniteproductions.co",
            role=self.roles["spark_admin"],
            first_name="Kyle",
        )

    async def _tenant(self):
        return await sync_to_async(self.create_tenant)(name="Liquid Death")

    _MUTATION = """
        mutation BulkInvite($input: InviteClientUsersInput!) {
            inviteClientUsers(input: $input) {
                success
                message
                invited
                existing
                invalid
                results { email status message }
            }
        }
    """

    @pytest.mark.asyncio
    async def test_mixed_batch(self):
        tenant = await self._tenant()
        admin = await self._admin()
        # One seat already taken — must be linked but NOT emailed.
        await _confirmed_client(self, "vet@liquid-death.com")

        with patch(
            "tenants.mutations.ClientInviteMailer"
        ) as invite_cls:
            invite_cls.return_value.send_async_now = AsyncMock()

            result = await self._execute_mutation(
                self._MUTATION,
                {
                    "input": {
                        "tenantId": str(tenant.id),
                        "rows": [
                            {"email": "New@Liquid-Death.com", "firstName": "New"},
                            {"email": "vet@liquid-death.com"},
                            {"email": "not-an-email"},
                            {"email": "new@liquid-death.com"},  # dupe in batch
                        ],
                    }
                },
                self.endpoint_path,
                user=admin,
            )

        assert result.errors is None
        payload = result.data["inviteClientUsers"]
        assert payload["success"] is True
        assert payload["invited"] == 1
        assert payload["existing"] == 1
        assert payload["invalid"] == 2

        by_email = {r["email"]: r for r in payload["results"]}
        assert by_email["New@Liquid-Death.com"]["status"] == "invited"
        assert by_email["vet@liquid-death.com"]["status"] == "existing"
        assert "no email" in by_email["vet@liquid-death.com"]["message"]
        assert by_email["not-an-email"]["status"] == "invalid"
        # In-batch dupe of the first row (case-insensitive) — skipped.
        assert by_email["new@liquid-death.com"]["status"] == "invalid"
        assert "Duplicate" in by_email["new@liquid-death.com"]["message"]

        # Exactly ONE email went out — to the brand-new account only.
        assert invite_cls.return_value.send_async_now.await_count == 1

        # New user is active, verified, client-roled, tenant-linked
        # (no activation trap on any of the three sign-in paths).
        user = await sync_to_async(
            lambda: User.objects.filter(email="new@liquid-death.com").first()
        )()
        assert user is not None
        assert user.is_active is True
        assert user.role_id == 3
        assert not user.has_usable_password()  # forced through a set-password path
        from gqlauth.models import UserStatus

        status = await sync_to_async(
            lambda: UserStatus.objects.filter(user=user).first()
        )()
        assert status is not None and status.verified is True
        link = await sync_to_async(
            lambda: TenantedUser.objects.filter(user=user, tenant=tenant).first()
        )()
        assert link is not None and link.is_active is True

        # Existing user got the tenant link too — silently.
        vet = await sync_to_async(
            lambda: User.objects.get(email="vet@liquid-death.com")
        )()
        vet_link = await sync_to_async(
            lambda: TenantedUser.objects.filter(user=vet, tenant=tenant).first()
        )()
        assert vet_link is not None and vet_link.is_active is True

    @pytest.mark.asyncio
    async def test_non_admin_is_rejected(self):
        tenant = await self._tenant()
        client = await sync_to_async(self.create_user)(
            username="client@liquid-death.com",
            email="client@liquid-death.com",
            role=self.roles["client"],
        )

        with patch(
            "tenants.mutations.ClientInviteMailer"
        ) as invite_cls:
            invite_cls.return_value.send_async_now = AsyncMock()
            result = await self._execute_mutation(
                self._MUTATION,
                {
                    "input": {
                        "tenantId": str(tenant.id),
                        "rows": [{"email": "a@b.com"}],
                    }
                },
                self.endpoint_path,
                user=client,
            )

        assert result.errors is None
        payload = result.data["inviteClientUsers"]
        assert payload["success"] is False
        assert "admin" in payload["message"].lower()
        invite_cls.return_value.send_async_now.assert_not_awaited()
        assert await sync_to_async(
            lambda: User.objects.filter(email="a@b.com").exists()
        )() is False

    @pytest.mark.asyncio
    async def test_anonymous_is_rejected(self):
        tenant = await self._tenant()
        result = await self._execute_mutation(
            self._MUTATION,
            {
                "input": {
                    "tenantId": str(tenant.id),
                    "rows": [{"email": "a@b.com"}],
                }
            },
            self.endpoint_path,
        )
        assert result.errors is None
        assert result.data["inviteClientUsers"]["success"] is False

    @pytest.mark.asyncio
    async def test_over_100_rows_rejected(self):
        tenant = await self._tenant()
        admin = await self._admin()
        result = await self._execute_mutation(
            self._MUTATION,
            {
                "input": {
                    "tenantId": str(tenant.id),
                    "rows": [{"email": f"u{i}@x.com"} for i in range(101)],
                }
            },
            self.endpoint_path,
            user=admin,
        )
        assert result.errors is None
        payload = result.data["inviteClientUsers"]
        assert payload["success"] is False
        assert "100" in payload["message"]

    @pytest.mark.asyncio
    async def test_unknown_tenant_rejected(self):
        admin = await self._admin()
        result = await self._execute_mutation(
            self._MUTATION,
            {
                "input": {
                    "tenantId": "999999",
                    "rows": [{"email": "a@b.com"}],
                }
            },
            self.endpoint_path,
            user=admin,
        )
        assert result.errors is None
        assert result.data["inviteClientUsers"]["success"] is False


@pytest.mark.django_db(transaction=True)
class TestRequestMagicLinkResendForClient(BaseGraphQLTestCase):
    """People page RESEND LINK → requestMagicLink for a tenanted client.

    Regression: ``_resolve_tenant_name_for_invite`` must join via the
    ``tenanted_users`` related name (not ``tenanteduser``), or the
    mutation raises FieldError and the UI shows "Couldn't resend".
    """

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.roles = self.setup_default_roles()
        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"

    @pytest.mark.asyncio
    async def test_resend_sends_client_invite_with_tenant_name(self):
        tenant = await sync_to_async(self.create_tenant)(name="Torch THC")
        user = await sync_to_async(self.create_user)(
            username="liberty@torchdrinks.com",
            email="liberty@torchdrinks.com",
            role=self.roles["client"],
            first_name="Liberty",
            last_name="Flynn",
        )
        await sync_to_async(self.create_tenanted_user)(user=user, tenant=tenant)

        with patch(
            "tenants.mutations.ClientInviteMailer"
        ) as invite_cls, patch(
            "tenants.mutations.MagicLinkMailer"
        ) as magic_cls:
            invite_cls.return_value.send_async_now = AsyncMock()
            magic_cls.return_value.send_async_now = AsyncMock()

            result = await self._execute_mutation(
                """
                mutation RequestMagicLink($input: RequestMagicLinkInput!) {
                    requestMagicLink(input: $input) { success message }
                }
                """,
                {"input": {"email": "liberty@torchdrinks.com", "redirect": "/"}},
                self.endpoint_path,
            )

        assert result.errors is None, result.errors
        payload = result.data["requestMagicLink"]
        assert payload["success"] is True
        invite_cls.return_value.send_async_now.assert_awaited_once()
        magic_cls.return_value.send_async_now.assert_not_awaited()
        _, kwargs = invite_cls.call_args
        assert kwargs["tenant_name"] == "Torch THC"


@pytest.mark.django_db(transaction=True)
class TestAddTenantUserCommandClientInvite(BaseGraphQLTestCase):
    """`add_tenant_user --apply --send-invite --role client` must verify
    `UserStatus` and send the 7-day `ClientInviteMailer` welcome invite on
    `client.igniteproductions.co` (never the 30-minute `MagicLinkMailer`)."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()

    def test_add_tenant_user_client_verifies_status_and_sends_welcome_invite(self):
        import io
        from django.core.management import call_command
        from gqlauth.models import UserStatus

        tenant = self.create_tenant(name="American Ice")
        sent: list[ClientInviteMailer] = []

        with patch.object(
            ClientInviteMailer,
            "send_now",
            autospec=True,
            side_effect=lambda mailer_self: sent.append(mailer_self),
        ):
            out = io.StringIO()
            call_command(
                "add_tenant_user",
                "--tenant-id",
                str(tenant.id),
                "--email",
                "andy@americanice.com",
                "--first-name",
                "Andy",
                "--last-name",
                "Dunham",
                "--role",
                "client",
                "--apply",
                "--send-invite",
                stdout=out,
            )

        user = User.objects.get(email="andy@americanice.com")
        assert user.first_name == "Andy"
        assert user.last_name == "Dunham"
        assert TenantedUser.objects.filter(user=user, tenant=tenant, is_active=True).exists()
        assert UserStatus.objects.get(user=user).verified is True

        assert len(sent) == 1
        env = sent[0].envelope()
        assert env.subject == "You're invited to American Ice on Spark"
        assert "client.igniteproductions.co/reset-password/" in sent[0].set_password_link
        assert "client.igniteproductions.co/magic/" in sent[0].magic_link
        assert sent[0].expires_days == 7


@pytest.mark.django_db(transaction=True)
class TestUsersRosterVisibility(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"

    @pytest.mark.asyncio
    async def test_users_query_exposes_last_login_to_admins_only_and_allows_500(self):
        from django.utils import timezone

        admin = await sync_to_async(self.create_user)(
            username="admin-roster@igniteproductions.co",
            email="admin-roster@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        tenant = await sync_to_async(self.create_tenant)(name="American Ice Roster")
        peer = await sync_to_async(self.create_user)(
            username="peer@americanice.com",
            email="peer@americanice.com",
            role=self.roles["client"],
        )
        active_client = await sync_to_async(self.create_user)(
            username="active@americanice.com",
            email="active@americanice.com",
            role=self.roles["client"],
        )
        active_client.last_login = timezone.now()
        await sync_to_async(active_client.save)(update_fields=["last_login"])
        await sync_to_async(TenantedUser.objects.create)(user=peer, tenant=tenant, is_active=True)
        await sync_to_async(TenantedUser.objects.create)(
            user=active_client, tenant=tenant, is_active=True
        )

        # Create 105 BA accounts on the tenant to verify first:500 is not clamped to 100.
        def _seed_bas():
            bas = [
                User(
                    username=f"ba-{i}@spark-roster.test",
                    email=f"ba-{i}@spark-roster.test",
                    role=self.roles["ambassador"],
                    is_active=True,
                )
                for i in range(105)
            ]
            created_bas = User.objects.bulk_create(bas)
            TenantedUser.objects.bulk_create(
                [TenantedUser(user=u, tenant=tenant, is_active=True) for u in created_bas]
            )

        await sync_to_async(_seed_bas)()

        query = """
            query UsersRoster($filters: UserFiltersInput, $first: Int) {
              users(filters: $filters, first: $first) {
                totalCount
                edges {
                  node {
                    email
                    passwordSet
                    lastLogin
                  }
                }
              }
            }
        """
        admin_res = await self._execute_mutation(
            query,
            {"filters": {"tenantId": str(tenant.id)}, "first": 500},
            self.endpoint_path,
            user=admin,
        )
        assert admin_res.errors is None, admin_res.errors
        edges = admin_res.data["users"]["edges"]
        assert len(edges) >= 107
        by_email = {e["node"]["email"]: e["node"] for e in edges}
        assert by_email["active@americanice.com"]["lastLogin"] is not None

        peer_res = await self._execute_mutation(
            query,
            {"filters": {"tenantId": str(tenant.id)}, "first": 500},
            self.endpoint_path,
            user=peer,
        )
        assert peer_res.errors is None, peer_res.errors
        peer_by_email = {e["node"]["email"]: e["node"] for e in peer_res.data["users"]["edges"]}
        assert peer_by_email["active@americanice.com"]["lastLogin"] is None
        assert peer_by_email["peer@americanice.com"]["lastLogin"] is None
