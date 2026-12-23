"""An invite to an address whose sign-up was never confirmed starts that login
again as a new account. Every other login keeps its password."""

import io
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import authenticate, get_user_model
from django.core.management import call_command
from django.test import RequestFactory
from django.utils import timezone
from gqlauth.core.middlewares import USER_OR_ERROR_KEY
from gqlauth.jwt.types_ import TokenType
from gqlauth.models import RefreshToken, UserStatus

from ambassadors.models import PushDevice
from pilot.models import WorkspaceMembership, WorkspaceProfile
from pilot.permissions import resolve_workspace_access
from pilot.workspaces import invite_workspace_member
from tenants.envelopes import ClientInviteMailer, MagicLinkMailer
from tenants.models import TenantedUser
from tenants.tests.base import BaseGraphQLTestCase
from utils.jwt_middleware import _get_user_or_error_resilient

User = get_user_model()
EMAIL = "robin@shop-mail.test"
OLD = "first-password-1"

INVITE_ONE = """
mutation($input: InviteUserInput!) { inviteUser(input: $input) { success message } }
"""
INVITE_MANY = """
mutation($input: InviteClientUsersInput!) {
  inviteClientUsers(input: $input) {
    success invited existing invalid results { email status message }
  }
}
"""
RESET = """
mutation($input: ConfirmPasswordResetInput!) {
  confirmPasswordReset(input: $input) { success message }
}
"""
MAGIC = """
mutation($input: LoginWithMagicTokenInput!) {
  loginWithMagicToken(input: $input) { success message token email }
}
"""


@pytest.mark.django_db(transaction=True)
class TestInviteUnconfirmedLogin(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_spark import schema_spark

        self.schema = schema_spark
        self.endpoint_path = "/api/v1/graphql/spark"
        self.roles = self.setup_default_roles()
        self.admin = self.create_user(
            username="staff@agency-mail.test",
            email="staff@agency-mail.test",
            role=self.roles["spark_admin"],
        )
        UserStatus.objects.update_or_create(
            user=self.admin, defaults={"verified": True}
        )
        self.brand = self.create_tenant(name="Sample Soda")
        self.other = self.create_tenant(name="Sample Tea")
        self.mails = []

    def _login(self, *, verified=False, role="client"):
        user = self.create_user(
            username=EMAIL,
            email=EMAIL,
            role=self.roles[role],
            first_name="Typed name",
        )
        user.set_password(OLD)
        user.save()
        UserStatus.objects.update_or_create(user=user, defaults={"verified": verified})
        return user

    def _run(self, query, data, user=None):
        from asgiref.sync import async_to_sync

        async def keep(mailer):
            self.mails.append(mailer)

        with (
            patch.object(ClientInviteMailer, "send_async_now", keep),
            patch.object(MagicLinkMailer, "send_async_now", keep),
        ):
            result = async_to_sync(self._execute_mutation)(
                query, {"input": data}, self.endpoint_path, user=user
            )
        assert result.errors is None, result.errors
        return next(iter(result.data.values()))

    def _invite(self, how, name="Robin") -> Any:
        if how == "one":
            return self._run(
                INVITE_ONE,
                {
                    "email": EMAIL,
                    "role": "client",
                    "firstName": name,
                    "tenantId": str(self.brand.id),
                },
                self.admin,
            )
        if how == "many":
            return self._run(
                INVITE_MANY,
                {
                    "tenantId": str(self.brand.id),
                    "rows": [{"email": EMAIL, "firstName": name}],
                },
                self.admin,
            )
        with (
            patch.object(ClientInviteMailer, "send_now", self._keep_now),
            patch.object(MagicLinkMailer, "send_now", self._keep_now),
        ):
            call_command(
                "add_tenant_user",
                f"--tenant-id={self.brand.id}",
                f"--email={EMAIL}",
                f"--first-name={name}",
                "--role=client",
                "--apply",
                "--send-invite",
                stdout=io.StringIO(),
            )

    @staticmethod
    def _self_start(tenant):
        WorkspaceProfile.objects.update_or_create(
            tenant=tenant, defaults={"mode": WorkspaceProfile.MODE_SELF_SERVE}
        )

    def _book(self, user, tenant, approved=True):
        from ambassadors.models import Ambassador, AmbassadorEvent
        from events.models import Event

        now = timezone.now()
        event = Event.objects.create(
            name="Shift",
            tenant=tenant,
            address="1 Road",
            date=now,
            start_time=now,
            end_time=now,
            coordinates=[],
            created_by=self.admin,
        )
        AmbassadorEvent.objects.create(
            ambassador=Ambassador.objects.create(
                user=user, coordinates=[], created_by=user, updated_by=user
            ),
            event=event,
            tenant=tenant,
            is_approved=approved,
            created_by=self.admin,
        )

    @property
    def _keep_now(self):
        return lambda mailer: self.mails.append(mailer)

    @staticmethod
    def _who(token):
        request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"JWT {token}")
        assert not hasattr(request, USER_OR_ERROR_KEY)
        return _get_user_or_error_resilient(request).user

    def _password_works(self):
        return authenticate(username=EMAIL, password=OLD) is not None

    @pytest.mark.parametrize("how", ["one", "many", "command"])
    @pytest.mark.parametrize("role", ["client", "ambassador"])
    def test_it_starts_again_as_a_new_account(self, how, role):
        user = self._login(role=role)
        access = TokenType.from_user(user).token
        refresh = RefreshToken.from_user(user)
        device = PushDevice.objects.create(user=user, token="tok-1", platform="ios")
        assert self._password_works()
        assert self._who(access) == user

        self._invite(how)

        assert not self._password_works()
        assert not self._who(access).is_authenticated
        refresh.refresh_from_db()
        device.refresh_from_db()
        assert refresh.revoked is not None
        assert device.is_active is False
        user.refresh_from_db()
        assert user.first_name == "Robin"
        assert user.email == EMAIL
        assert TenantedUser.objects.filter(user=user, tenant=self.brand).exists()
        assert [mail.user for mail in self.mails] == [user]

    @pytest.mark.parametrize("how", ["one", "many", "command"])
    @pytest.mark.parametrize("role", ["client", "ambassador"])
    @pytest.mark.parametrize("name", ["Robin", ""])
    def test_the_email_greets_with_a_name_the_invite_gave(self, how, role, name):
        user = self._login(role=role)
        self._invite(how, name)
        user.refresh_from_db()
        assert user.first_name == (name or "Typed name")
        (mail,) = self.mails
        letter = mail.envelope()
        assert letter.context["first_name"] == (name or EMAIL.split("@")[0])
        assert "Typed" not in f"{letter.subject} {letter.render_template()}"

    def test_a_confirmed_person_is_greeted_by_name(self):
        self._login(verified=True)
        self._invite("one", "")
        assert self.mails[0].envelope().context["first_name"] == "Typed name"

    @pytest.mark.parametrize("path", ["one-click", "password"])
    def test_the_invite_is_the_way_in(self, path):
        user = self._login()
        row = self._invite("many")["results"][0]
        assert row["status"] == "invited"
        token = self.mails[0].magic_link.rsplit("/magic/", 1)[1]
        if path == "one-click":
            answer = self._run(MAGIC, {"token": token})
            assert answer["success"] is True, answer
            assert self._who(answer["token"]) == user
        else:
            answer = self._run(
                RESET,
                {"token": token, "password1": "Second-pass-2", "password2": "Second-pass-2"},
            )
            assert answer["success"] is True, answer
            assert authenticate(username=EMAIL, password="Second-pass-2") == user
        assert not self._password_works()

    @pytest.mark.parametrize("how", ["one", "many", "command"])
    @pytest.mark.parametrize(
        "kind", ["confirmed", "on another brand", "off another brand", "booked"]
    )
    def test_a_known_login_keeps_its_password_and_sign_ins(self, how, kind):
        user = self._login(
            verified=kind == "confirmed",
            role="ambassador" if kind == "booked" else "client",
        )
        if kind.endswith("another brand"):
            TenantedUser.objects.create(
                user=user, tenant=self.other, is_active=kind.startswith("on")
            )
        if kind == "booked":
            self._book(user, self.other)
        access = TokenType.from_user(user).token
        refresh = RefreshToken.from_user(user)

        answer = self._invite(how)

        assert self._password_works()
        assert self._who(access) == user
        refresh.refresh_from_db()
        assert refresh.revoked is None
        user.refresh_from_db()
        assert (user.username, user.first_name) == (EMAIL, "Typed name")
        assert TenantedUser.objects.filter(user=user, tenant=self.brand).exists()
        if how == "many":
            assert answer["results"][0]["status"] == "existing"
            assert self.mails == []

    def test_a_workspace_of_its_own_does_not_confirm_an_address(self):
        user = self._login()
        own = self.create_tenant(name="Own Brand")
        own.created_by = user
        own.save(update_fields=["created_by"])
        TenantedUser.objects.create(user=user, tenant=own)
        WorkspaceMembership.objects.create(
            tenant=own,
            user=user,
            membership_scope="brand",
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
            created_by=user,
        )
        self._invite("many")
        assert not self._password_works()

    @pytest.mark.parametrize("how", ["one", "many", "command"])
    @pytest.mark.parametrize("link", ["member", "workspace role", "booking"])
    def test_a_self_started_workspace_does_not_confirm_an_address(self, link, how):
        user = self._login(role="ambassador" if link == "booking" else "client")
        self._self_start(self.other)
        if link == "member":
            TenantedUser.objects.create(user=user, tenant=self.other)
        elif link == "workspace role":
            WorkspaceMembership.objects.create(
                tenant=self.other,
                user=user,
                membership_scope="brand",
                workspace_role=WorkspaceMembership.ROLE_BRAND_REVIEWER,
                created_by=self.admin,
            )
        else:
            self._book(user, self.other)
        self._invite(how)
        assert not self._password_works()
        assert TenantedUser.objects.filter(user=user, tenant=self.brand).exists()

    def test_a_managed_brand_still_counts_beside_a_self_started_one(self):
        user = self._login()
        self._self_start(self.other)
        TenantedUser.objects.create(user=user, tenant=self.other)
        managed = self.create_tenant(name="Sample Juice")
        TenantedUser.objects.create(user=user, tenant=managed)
        self._invite("many")
        assert self._password_works()

    def _workspace_invite(self, email=EMAIL):
        owner = User.objects.filter(email="owner@brand-mail.test").first()
        if owner is None:
            owner = self.create_user(
                username="owner@brand-mail.test",
                email="owner@brand-mail.test",
                role=self.roles["client"],
            )
            UserStatus.objects.update_or_create(
                user=owner, defaults={"verified": True}
            )
            self.create_tenanted_user(user=owner, tenant=self.brand)
            WorkspaceMembership.objects.create(
                tenant=self.brand,
                user=owner,
                membership_scope="brand",
                workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
                created_by=owner,
            )
        with patch.object(ClientInviteMailer, "send", self._keep_now):
            invite_workspace_member(
                resolve_workspace_access(owner, tenant=self.brand),
                email=email,
                workspace_role=WorkspaceMembership.ROLE_BRAND_REVIEWER,
            )

    @pytest.mark.parametrize("verified", [False, True])
    @pytest.mark.parametrize("self_started", [False, True])
    def test_workspace_invites(self, self_started, verified):
        user = self._login(verified=verified)
        if self_started:
            self._self_start(self.brand)
        self._workspace_invite()
        assert WorkspaceMembership.objects.filter(user=user, tenant=self.brand).exists()
        assert UserStatus.objects.get(user=user).verified is True
        assert self._password_works() is verified
        # Somebody with a working password only gets the access, as before.
        assert [mail.user for mail in self.mails] == ([] if verified else [user])

    def test_an_invite_without_a_name_keeps_the_one_there_is(self):
        user = self._login(role="ambassador")
        user.last_name = "Kept"
        user.save()
        self._workspace_invite()
        user.refresh_from_db()
        assert (user.first_name, user.last_name) == ("Typed name", "Kept")
        assert not self._password_works()

    @pytest.mark.parametrize("how", ["one", "many", "command"])
    def test_a_shift_nobody_approved_does_not_confirm_an_address(self, how):
        user = self._login(role="ambassador")
        self._book(user, self.other, approved=False)
        self._invite(how)
        assert not self._password_works()

    @pytest.mark.parametrize("mode", ["managed", "pilot", "self_serve"])
    def test_only_a_brand_ignite_set_up_is_named_in_the_workspace_email(self, mode):
        user = self._login()
        user.last_name = "Typed surname"
        user.save(update_fields=["last_name"])
        WorkspaceProfile.objects.update_or_create(
            tenant=self.brand, defaults={"mode": mode}
        )
        self._workspace_invite()
        letter = self.mails[0].envelope()
        body = letter.render_template()
        words = f"{letter.subject} {body}"
        assert (self.brand.name in words) is (mode != "self_serve")
        assert "Typed" not in words
        assert self.mails[0].magic_link in body
