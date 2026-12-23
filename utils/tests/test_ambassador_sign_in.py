"""Sign-in is off for people who are only brand ambassadors, at every way in.

Each way in runs with the setting off and on, and for everyone who also has
another reason to sign in. The emails and the no-login check-in have their own
files next to this one.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import authenticate
from django.core import signing
from django.core.cache import cache
from django.db import connection
from django.test import AsyncClient, Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from gqlauth.jwt.types_ import TokenType
from gqlauth.models import RefreshToken, UserStatus

from events.models import Distributor, UserDistributor
from pilot.models import (
    BrandSubscription,
    ProviderOrganization,
    WorkspaceInvitation,
    WorkspaceMembership,
    WorkspaceProfile,
)
from tenants.auth_backends import CustomAuthenticationBackend
from tenants.models import (
    BrandGroup,
    BrandGroupAccess,
    PasswordResetCode,
    Tenant,
    TenantedUser,
    User,
)
from tenants.mutations import CLIENT_INVITE_SALT, MAGIC_LINK_SALT, _password_fingerprint
from tenants.oauth import OAuthIdentity
from tenants.tests.base import ensure_role
from utils.ambassador_sign_in import (
    AMBASSADOR_SAVED_MESSAGE,
    AMBASSADOR_SIGN_IN_OFF_MESSAGE,
    AMBASSADOR_SIGNED_IN_MESSAGE,
    ambassador_only_login,
)
from utils.jwt_middleware import _get_user_or_error_resilient

AMBASSADORS = "/api/v839471/graphql/ambassadors"
CLIENTS = "/api/v615204/graphql/clients"
SPARK = "/api/v483927/graphql/spark"
MOBILE = "/api/v270986/graphql/mobile"
SCHEMAS = [AMBASSADORS, CLIENTS, SPARK, MOBILE]
PASSWORD = "Correct-horse-9"
NEW_PASSWORD = "Another-horse-9"

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _start(settings, monkeypatch):
    cache.clear()
    settings.AMBASSADOR_SIGN_IN_ENABLED = False

    def identity(provider):
        # Google's and Apple's own checks: the "token" is the email it proves.
        return lambda token, **_: OAuthIdentity(
            provider=provider, subject=token, email=token, email_verified=True
        )

    monkeypatch.setattr("tenants.oauth.verify_google_id_token", identity("google"))
    monkeypatch.setattr("tenants.oauth.verify_apple_id_token", identity("apple"))


# ─── People ────────────────────────────────────────────────────────


def person(role="Ambassador", **fields) -> User:
    slug, pk = {
        "Ambassador": ("ambassador", 1),
        "Spark Admin": ("spark-admin", 2),
        "Client": ("client", 3),
    }[role]
    email = fields.pop("email", f"{slug}-{uuid.uuid4().hex[:8]}@example.test")
    user = User.objects.create_user(
        username=email,
        email=email,
        password=PASSWORD,
        role=ensure_role(role, slug=slug, pk=pk),
        **fields,
    )
    UserStatus.objects.update_or_create(user=user, defaults={"verified": True})
    return user


def brand(owner: User) -> Tenant:
    return Tenant.objects.create(name=f"Brand {uuid.uuid4().hex[:8]}", created_by=owner)


def member(workspace_role, **fields) -> User:
    user = person()
    WorkspaceMembership.objects.create(
        tenant=brand(user), user=user, workspace_role=workspace_role, **fields
    )
    return user


def agency_manager() -> User:
    provider = ProviderOrganization.objects.create(name="Agency", slug=uuid.uuid4().hex)
    return member(
        WorkspaceMembership.ROLE_PROVIDER_MANAGER,
        provider=provider,
        membership_scope=f"provider:{provider.pk}",
    )


def invited(status=WorkspaceInvitation.STATUS_PENDING, days=7) -> User:
    user = person()
    WorkspaceInvitation.objects.create(
        tenant=brand(user),
        email=user.email.upper(),
        token=uuid.uuid4().hex,
        status=status,
        expires_at=timezone.now() + timedelta(days=days),
    )
    return user


def distributor_user() -> User:
    user = person()
    distributor = Distributor.objects.create(
        name=f"Distributor {uuid.uuid4().hex[:8]}", tenant=brand(user), created_by=user
    )
    UserDistributor.objects.create(
        name="link", distributor=distributor, user=user, created_by=user
    )
    return user


def group_comparison_user() -> User:
    """Staff gave this person the page that compares a group of brands."""
    user = person()
    group = BrandGroup.objects.create(name="Group", slug=uuid.uuid4().hex)
    BrandGroupAccess.objects.create(brand_group=group, user=user)
    return user


def booked_ambassador() -> User:
    """A booking links an ambassador to the brand; it is not a login for it."""
    user = person()
    TenantedUser.objects.create(user=user, tenant=brand(user), created_by=user)
    return user


KEEP = {
    "superuser": lambda: person(is_superuser=True),
    "staff": lambda: person(is_staff=True),
    "spark admin": lambda: person("Spark Admin"),
    "client": lambda: person("Client"),
    "brand admin": lambda: member(WorkspaceMembership.ROLE_BRAND_ADMIN),
    "client of a brand": lambda: member(WorkspaceMembership.ROLE_BRAND_REVIEWER),
    "brand viewer": lambda: member(WorkspaceMembership.ROLE_VIEWER),
    "agency manager": agency_manager,
    "agency contributor": lambda: member(WorkspaceMembership.ROLE_FIELD_CONTRIBUTOR),
    "invited to a brand": invited,
    "distributor": distributor_user,
    "brand group comparison": group_comparison_user,
}
REFUSE = {
    "ambassador": person,
    "booked ambassador": booked_ambassador,
    "membership ended": lambda: member(
        WorkspaceMembership.ROLE_BRAND_REVIEWER,
        status=WorkspaceMembership.STATUS_REVOKED,
    ),
    "invitation withdrawn": lambda: invited(WorkspaceInvitation.STATUS_REVOKED),
    "invitation expired": lambda: invited(days=-1),
    # The repo's own rule: the company address does not make an ambassador staff.
    "ambassador on the company domain": lambda: person(
        email=f"{uuid.uuid4().hex[:8]}@igniteproductions.co"
    ),
}


@pytest.mark.parametrize("who", KEEP)
def test_who_keeps_their_sign_in(who):
    assert ambassador_only_login(KEEP[who]()) is False


@pytest.mark.parametrize("who", REFUSE)
def test_who_is_only_an_ambassador(who):
    assert ambassador_only_login(REFUSE[who]()) is True


def test_nobody_is_not_an_ambassador():
    from django.contrib.auth.models import AnonymousUser

    assert ambassador_only_login(None) is False
    assert ambassador_only_login(AnonymousUser()) is False


# ─── Ways in ───────────────────────────────────────────────────────


def token_of(user) -> str:
    """An access token this person already holds."""
    return TokenType.from_user(user).token


def gql(path, query, variables=None, token=None) -> dict:
    response = Client().post(
        path,
        data=json.dumps({"query": query, "variables": variables or {}}),
        content_type="application/json",
        headers={"authorization": f"JWT {token}"} if token else None,
    )
    assert response.status_code == 200, response.content
    return response.json()


def mutate(path, name, input_type, fields, **values) -> dict:
    body = gql(
        path,
        f"mutation M($input: {input_type}!) {{ {name}(input: $input) {{ {fields} }} }}",
        {"input": values},
    )
    assert "errors" not in body, body
    return body["data"][name]


def token_auth(path, username, password) -> dict:
    return mutate(
        path,
        "tokenAuth",
        "ObtainJSONWebTokenInput",
        "success errors token { token } refreshToken { token }",
        username=username,
        password=password,
    )


def _errors(result) -> tuple[bool, str]:
    errors = (result["errors"] or {}).get("nonFieldErrors") or [{"message": ""}]
    assert bool(result.get("token")) is result["success"]
    return result["success"], errors[0]["message"]


def _message(result) -> tuple[bool, str]:
    if "token" in result:
        assert bool(result["token"]) is result["success"]
    return result["success"], result["message"]


def password(path):
    return lambda user: _errors(token_auth(path, user.email, PASSWORD))


def refresh(path):
    def door(user):
        held = RefreshToken.from_user(user)
        result = mutate(
            path,
            "refreshToken",
            "RefreshTokenInput",
            "success errors token { token }",
            refreshToken=held.token,
            revokeRefreshToken=False,
        )
        held.refresh_from_db()
        assert held.revoked is None  # works again once the setting is back on
        return _errors(result)

    return door


def verify_token(user):
    result = mutate(
        CLIENTS,
        "verifyToken",
        "VerifyTokenInput",
        "success errors user { email }",
        token=token_of(user),
    )
    assert bool(result["user"]) is result["success"]
    errors = (result["errors"] or {}).get("nonFieldErrors") or [{"message": ""}]
    return result["success"], errors[0]["message"]


def access_token(path):
    def door(user):
        body = gql(path, "{ me { email } }", token=token_of(user))
        if body.get("data"):
            assert body["data"]["me"]["email"] == user.email
            return True, ""
        message = body["errors"][0]["message"]
        # What makes the web app sign the person out.
        assert message.lower().startswith("authentication required")
        return False, message

    return door


def web_social(path, name, input_type, field):
    return lambda user: _message(
        mutate(path, name, input_type, "success message token", **{field: user.email})
    )


def phone_social(name, input_type):
    return lambda user: _message(
        mutate(
            MOBILE,
            name,
            input_type,
            "success message token { token } newAccountRequired",
            idToken=user.email,
        )
    )


def _link(user, kind, salt, **more):
    return signing.dumps({"u": user.id, "e": user.email, "k": kind, **more}, salt=salt)


def emailed_link(salt):
    return lambda user: _message(
        mutate(
            CLIENTS,
            "loginWithMagicToken",
            "LoginWithMagicTokenInput",
            "success message token",
            token=_link(user, "invite", salt),
        )
    )


def reset_link(user):
    link = _link(
        user, "pwd", "spark.password-reset.v1", p=_password_fingerprint(user)
    )
    result = mutate(
        CLIENTS,
        "confirmPasswordReset",
        "ConfirmPasswordResetInput",
        "success message",
        token=link,
        password1=NEW_PASSWORD,
        password2=NEW_PASSWORD,
    )
    return _password_changed(user, result)


def reset_code(user, code="4821"):
    PasswordResetCode.objects.create(
        user=user, code="4821", expires_at=timezone.now() + timedelta(minutes=10)
    )
    result = mutate(
        CLIENTS,
        "resetPasswordWithCode",
        "ResetPasswordWithCodeInput",
        "success message",
        email=user.email,
        code=code,
        password1=NEW_PASSWORD,
        password2=NEW_PASSWORD,
    )
    return _password_changed(user, result)


def _password_changed(user, result):
    user.refresh_from_db()
    assert user.check_password(NEW_PASSWORD) is result["success"]
    return result["success"], result["message"]


def brand_sign_up(user):
    """The brand workspace page signs an existing account in by password."""
    body = gql(
        CLIENTS,
        "mutation S($e: String!, $p: String!) { startSelfServeOnboarding("
        "email: $e, password: $p, firstName: \"Pat\", lastName: \"Example\", "
        "brandName: \"Example Beverage\") { ok error token refreshToken } }",
        {"e": user.email, "p": PASSWORD},
    )["data"]["startSelfServeOnboarding"]
    assert bool(body["token"]) is bool(body["refreshToken"]) is body["ok"]
    return body["ok"], body["error"] or ""


DOORS = {
    **{f"password {path}": password(path) for path in SCHEMAS},
    **{f"refresh token {path}": refresh(path) for path in SCHEMAS},
    **{f"access token {path}": access_token(path) for path in SCHEMAS},
    "verify token": verify_token,
    "google, web": web_social(
        CLIENTS, "socialAuthGoogle", "GoogleSocialAuthInput", "idToken"
    ),
    "google, ambassador site": web_social(
        AMBASSADORS, "socialAuthGoogle", "GoogleSocialAuthInput", "idToken"
    ),
    "apple, web": web_social(
        CLIENTS, "socialAuthApple", "AppleSocialAuthInput", "identityToken"
    ),
    "apple, ambassador site": web_social(
        AMBASSADORS, "socialAuthApple", "AppleSocialAuthInput", "identityToken"
    ),
    "google, phone": phone_social("googleSignIn", "GoogleSignInInput"),
    "apple, phone": phone_social("appleSignIn", "AppleSignInInput"),
    "emailed sign-in link": emailed_link(MAGIC_LINK_SALT),
    "invite link": emailed_link(CLIENT_INVITE_SALT),
    "password reset link": reset_link,
    "password reset code": reset_code,
    "brand sign-up": brand_sign_up,
}


@pytest.mark.parametrize("door", DOORS)
def test_an_ambassador_is_turned_away_and_told_why(door):
    let_in, message = DOORS[door](booked_ambassador())
    assert let_in is False
    assert AMBASSADOR_SIGN_IN_OFF_MESSAGE in message


@pytest.mark.parametrize("door", DOORS)
def test_the_setting_lets_ambassadors_back_in(door, settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    let_in, message = DOORS[door](booked_ambassador())
    assert let_in is True, message


@pytest.mark.parametrize("who", KEEP)
def test_everyone_else_still_gets_in_every_way(who):
    for name, door in DOORS.items():
        cache.clear()
        let_in, message = door(KEEP[who]())
        assert let_in is True, (name, message)


def test_the_message_says_where_to_go():
    assert "link for your event" in AMBASSADOR_SIGN_IN_OFF_MESSAGE
    assert "775-406-0435" in AMBASSADOR_SIGN_IN_OFF_MESSAGE
    # On the sign-in form these words would make the web app try to refresh a
    # session instead of showing the text.
    assert "authentication required" not in AMBASSADOR_SIGN_IN_OFF_MESSAGE.lower()


# ─── A free brand workspace is open to anyone ──────────────────────


def free_brand() -> str:
    """Someone opens a free workspace for a new brand. Their access token."""
    ensure_role("Client", slug="client", pk=3)
    body = gql(
        CLIENTS,
        "mutation S($e: String!, $p: String!) { startSelfServeOnboarding("
        'email: $e, password: $p, firstName: "Pat", lastName: "Example", '
        'brandName: "Example Beverage") { ok error token } }',
        {"e": f"{uuid.uuid4().hex[:8]}@example.test", "p": PASSWORD},
    )["data"]["startSelfServeOnboarding"]
    assert body["ok"], body
    return body["token"]


FREE_BRAND_INVITES = {
    "contributor": "onboardingInviteContributor(email: $e)",
    "viewer": 'inviteWorkspaceMember(email: $e, workspaceRole: "viewer")',
}


def invite_to(token, email, how="viewer"):
    call = FREE_BRAND_INVITES[how]
    body = gql(
        CLIENTS,
        f"mutation I($e: String!) {{ r: {call} {{ ok error }} }}",
        {"e": email},
        token=token,
    )
    assert body["data"]["r"]["ok"], body


def self_serve_brand(owner) -> Tenant:
    tenant = brand(owner)
    WorkspaceProfile.objects.create(
        tenant=tenant,
        mode=WorkspaceProfile.MODE_SELF_SERVE,
        plan_tier=WorkspaceProfile.PLAN_FREE,
    )
    return tenant


@pytest.mark.parametrize("how", FREE_BRAND_INVITES)
def test_a_free_brand_cannot_turn_an_ambassadors_sign_in_back_on(how):
    ambassador = person()
    invite_to(free_brand(), ambassador.email, how)
    assert WorkspaceMembership.objects.filter(user=ambassador, status="active").exists()
    assert ambassador_only_login(ambassador) is True
    for name, door in DOORS.items():
        cache.clear()
        let_in, message = door(ambassador)
        assert let_in is False, name
        assert AMBASSADOR_SIGN_IN_OFF_MESSAGE in message, name


@pytest.mark.parametrize("how", FREE_BRAND_INVITES)
def test_an_open_invitation_from_a_free_brand_starts_no_session(how):
    ensure_role("Ambassador", slug="ambassador", pk=1)
    email = f"{uuid.uuid4().hex[:8]}@example.test"
    invite_to(free_brand(), email, how)
    assert WorkspaceInvitation.objects.get(email=email).status == "pending"
    result = mutate(
        MOBILE,
        "walkupSignUp",
        "CreatePublicAmbassadorInput",
        "success message token",
        firstName="Pat",
        email=email,
        password1=PASSWORD,
        password2=PASSWORD,
        phone="5555550100",
        address="1 Main St",
        coordinates=[],
        aboutMe="x",
    )
    assert (result["success"], result["token"]) == (True, None)
    assert result["message"] == AMBASSADOR_SAVED_MESSAGE


@pytest.mark.parametrize(
    "why,keeps",
    [
        ("their own workspace", True),
        ("staff added them", True),
        ("company account added them", True),
        ("the brand pays", True),
        ("a test payment", False),
        ("someone else added them", False),
        ("nobody is on record", False),
    ],
)
def test_which_places_on_a_self_serve_brand_count(why, keeps):
    ambassador = person()
    tenant = self_serve_brand(person("Client"))
    added_by = {
        "their own workspace": lambda: ambassador,
        "staff added them": lambda: person("Spark Admin"),
        "company account added them": lambda: person(
            "Client", email=f"{uuid.uuid4().hex[:8]}@igniteproductions.co"
        ),
        "nobody is on record": lambda: None,
    }.get(why, lambda: person("Client"))()
    if why in ("the brand pays", "a test payment"):
        WorkspaceProfile.objects.filter(tenant=tenant).update(
            plan_tier=WorkspaceProfile.PLAN_CORE
        )
        BrandSubscription.objects.create(
            tenant=tenant,
            plan_code=WorkspaceProfile.PLAN_CORE,
            stripe_mode="live" if why == "the brand pays" else "test",
        )
    WorkspaceMembership.objects.create(
        tenant=tenant,
        user=ambassador,
        workspace_role=WorkspaceMembership.ROLE_VIEWER,
        created_by=added_by,
    )
    assert ambassador_only_login(ambassador) is not keeps


def test_staff_can_let_in_someone_a_free_brand_added():
    ambassador = person()
    invite_to(free_brand(), ambassador.email)
    held = WorkspaceMembership.objects.get(user=ambassador)
    body = gql(
        CLIENTS,
        "mutation I($input: InviteUserInput!) { inviteUser(input: $input) "
        "{ success message } }",
        {
            "input": {
                "email": ambassador.email,
                "role": "client",
                "tenantId": str(held.tenant.pk),
            }
        },
        token=token_of(person("Spark Admin")),
    )
    assert body["data"]["inviteUser"]["success"], body
    assert ambassador_only_login(ambassador) is False
    held.refresh_from_db()  # what they may do there stays as the brand set it
    assert held.workspace_role == WorkspaceMembership.ROLE_VIEWER
    assert held.can_approve_recaps is False


@pytest.mark.parametrize("how", FREE_BRAND_INVITES)
def test_a_place_that_lets_someone_in_outlasts_an_edit_by_the_brand(how):
    token = free_brand()
    tenant = WorkspaceMembership.objects.latest("pk").tenant
    given = person()
    staff = person("Spark Admin")
    WorkspaceMembership.objects.create(
        tenant=tenant, user=given, workspace_role="viewer", created_by=staff
    )
    invite_to(token, given.email, how)
    assert ambassador_only_login(given) is False
    assert WorkspaceMembership.objects.filter(user=given, created_by=staff).exists()

    own = person()
    WorkspaceMembership.objects.create(
        tenant=tenant, user=own, workspace_role="viewer", created_by=own
    )
    invite_to(token, own.email, how)
    assert ambassador_only_login(own) is False


def test_a_free_brand_cannot_move_itself_to_another_plan():
    """Its own team can sign up with the brand link alone, as an older client has."""
    free_brand()
    tenant = WorkspaceMembership.objects.latest("pk").tenant
    ambassador = person()
    WorkspaceMembership.objects.create(
        tenant=tenant, user=ambassador, workspace_role="viewer", created_by=None
    )
    teammate = person("Client")
    TenantedUser.objects.create(tenant=tenant, user=teammate, created_by=teammate)
    body = gql(
        CLIENTS,
        "mutation S($e: String!, $p: String!) { startSelfServeOnboarding("
        'email: $e, password: $p, brandName: "Example Beverage") '
        "{ ok error resolvedManaged } }",
        {"e": teammate.email, "p": PASSWORD},
    )["data"]["startSelfServeOnboarding"]
    assert body == {"ok": True, "error": None, "resolvedManaged": False}
    profile = WorkspaceProfile.objects.get(tenant=tenant)
    assert (profile.mode, profile.plan_tier) == (
        WorkspaceProfile.MODE_SELF_SERVE,
        WorkspaceProfile.PLAN_FREE,
    )
    assert ambassador_only_login(ambassador) is True


# ─── What staff see ────────────────────────────────────────────────


@pytest.mark.parametrize("path", [CLIENTS, SPARK])
def test_staff_see_which_ambassadors_still_sign_in(path):
    """The People page offers a sign-in link to these, by the same rule."""
    keep = [make() for make in KEEP.values()]
    refuse = [make() for make in REFUSE.values()] + [person()]
    invite_to(free_brand(), refuse[-1].email)
    removed = member(WorkspaceMembership.ROLE_VIEWER, status="active")
    User.objects.filter(pk=removed.pk).update(is_active=False)

    query = "{ ambassadorsWhoSignIn }"
    body = gql(path, query, token=token_of(person("Spark Admin")))
    listed = body["data"]["ambassadorsWhoSignIn"]
    ours = {str(p.uuid) for p in [*keep, *refuse, removed]}
    assert sorted(ours & set(listed)) == sorted(
        str(p.uuid) for p in keep if p.role.slug == "ambassador"
    )
    assert len(listed) == len(set(listed))

    for token in (None, token_of(person("Client")), token_of(keep[-1])):
        body = gql(path, query, token=token)
        assert body["errors"] and not body["data"]


# ─── No new way to learn who has an account ────────────────────────


def _unlike(message):
    assert "ambassador" not in str(message).lower()


@pytest.mark.parametrize("path", SCHEMAS)
def test_a_wrong_password_gets_the_usual_answer(path):
    answers = [
        token_auth(path, name, "not-the-password")
        for name in (person().email, person("Client").email, "nobody@example.test")
    ]
    assert answers[0] == answers[1] == answers[2]
    _unlike(answers[0])


def test_a_wrong_password_on_the_brand_page_gets_the_usual_answer():
    def answer(user):
        return gql(
            CLIENTS,
            "mutation S($e: String!) { startSelfServeOnboarding(email: $e, "
            'password: "not-the-password", brandName: "X") { ok error token } }',
            {"e": user.email},
        )["data"]["startSelfServeOnboarding"]

    assert answer(person()) == answer(person("Client"))
    _unlike(answer(person()))


@pytest.mark.parametrize(
    "name,input_type",
    [
        ("requestMagicLink", "RequestMagicLinkInput"),
        ("requestPasswordReset", "RequestPasswordResetInput"),
        ("forgotPassword", "ForgotPasswordInput"),
    ],
)
def test_asking_for_an_email_answers_the_same_for_everyone(
    name, input_type, monkeypatch, settings
):
    sent = []

    def record(mailer, *_, **__):
        sent.append(mailer.envelope().to_emails)

    async def record_async(mailer, *_, **__):
        await sync_to_async(record)(mailer)

    for method in ("send", "send_now"):
        monkeypatch.setattr(f"utils.mailer.Mailer.{method}", record)
    for method in ("send_async", "send_async_now"):
        monkeypatch.setattr(f"utils.mailer.Mailer.{method}", record_async)

    def ask(email):
        cache.clear()
        return mutate(CLIENTS, name, input_type, "success message", email=email)

    ambassador, client = person(), person("Client")
    answers = [ask(e) for e in (ambassador.email, client.email, "nobody@example.test")]
    assert answers[0] == answers[1] == answers[2]
    assert answers[0]["success"] is True
    assert sent == [[client.email]]
    assert not PasswordResetCode.objects.filter(user=ambassador).exists()

    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert ask(ambassador.email) == answers[0]
    assert sent == [[client.email], [ambassador.email]]


def test_a_wrong_code_or_link_gets_the_usual_answer():
    assert reset_code(person(), code="0000") == (False, "Invalid code or email.")
    assert reset_code(person("Client"), code="0000") == (False, "Invalid code or email.")
    result = mutate(
        CLIENTS,
        "confirmPasswordReset",
        "ConfirmPasswordResetInput",
        "success message",
        token="made-up",
        password1=NEW_PASSWORD,
        password2=NEW_PASSWORD,
    )
    assert result == {"success": False, "message": "Invalid reset link."}


def test_a_removed_ambassador_gets_no_new_answer():
    inactive = person(is_active=False)
    unknown = token_auth(CLIENTS, "nobody@example.test", PASSWORD)
    assert token_auth(CLIENTS, inactive.email, PASSWORD) == unknown
    let_in, message = access_token(CLIENTS)(inactive)
    assert let_in is False
    assert AMBASSADOR_SIGN_IN_OFF_MESSAGE not in message


# ─── Google and Apple do not make new ambassador accounts ──────────


@pytest.mark.parametrize("create", [True, None, False])
@pytest.mark.parametrize(
    "name,input_type",
    [("googleSignIn", "GoogleSignInInput"), ("appleSignIn", "AppleSignInInput")],
)
def test_a_new_google_or_apple_person_gets_no_account(name, input_type, create):
    ensure_role("Ambassador", slug="ambassador", pk=1)
    result = mutate(
        MOBILE,
        name,
        input_type,
        "success message token { token } newAccountRequired isNewAccount",
        idToken="new@example.test",
        createIfMissing=create,
    )
    assert result == {
        "success": False,
        "message": AMBASSADOR_SIGN_IN_OFF_MESSAGE,
        "token": None,
        "newAccountRequired": False,
        "isNewAccount": False,
    }
    assert not User.objects.filter(email="new@example.test").exists()


def test_the_setting_brings_new_google_accounts_back(settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    ensure_role("Ambassador", slug="ambassador", pk=1)
    result = mutate(
        MOBILE,
        "googleSignIn",
        "GoogleSignInInput",
        "success token { token } isNewAccount",
        idToken="new@example.test",
    )
    assert result["success"] and result["token"]["token"] and result["isNewAccount"]


# ─── Django sessions, REST views, public pages ─────────────────────


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("held", ["token", "session"])
def test_views_outside_graphql_see_the_same_person(held, on, settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = on

    def status(user):
        client, extra = Client(), {}
        if held == "session":
            client.force_login(user)
        else:
            extra["HTTP_AUTHORIZATION"] = f"JWT {token_of(user)}"
        return client.post(
            "/api/brand-chat/stream", data="{}", content_type="application/json", **extra
        ).status_code

    assert (status(person()) == 401) is not on
    assert status(person("Client")) != 401


def test_a_signed_in_ambassador_can_still_use_public_queries():
    token = token_of(person())
    for path in SCHEMAS:
        body = gql(path, "{ __typename }", token=token)
        assert body == {"data": {"__typename": "Query"}}


def test_only_the_sign_in_error_is_reworded():
    token = token_of(person())
    body = gql(CLIENTS, "{ me { email } nope }", token=token)
    assert "nope" in body["errors"][0]["message"]
    body = gql(CLIENTS, "{ me { email } }", token=token)
    assert body["errors"][0]["message"] == AMBASSADOR_SIGNED_IN_MESSAGE
    body = gql(CLIENTS, "{ me { email } }")
    assert "ambassador" not in body["errors"][0]["message"].lower()


def test_a_saved_brand_calendar_address_stops_with_the_sign_in(settings):
    from tenants.calendar.ical import user_authorized_for_tenant_feed

    ambassador, client = person(), person("Client")
    tenant = brand(ambassador)
    for user in (ambassador, client):
        TenantedUser.objects.create(user=user, tenant=tenant, created_by=user)
    assert user_authorized_for_tenant_feed(ambassador, tenant.pk) is False
    assert user_authorized_for_tenant_feed(client, tenant.pk) is True
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert user_authorized_for_tenant_feed(ambassador, tenant.pk) is True


# ─── Cost per request ──────────────────────────────────────────────


def _queries(user) -> int:
    request = RequestFactory().get(
        CLIENTS, HTTP_AUTHORIZATION=f"JWT {token_of(user)}"
    )
    with CaptureQueriesContext(connection) as seen:
        _get_user_or_error_resilient(request)
    return len(seen)


@pytest.mark.parametrize(
    "make,extra",
    [
        (lambda: person("Client"), 0),
        (lambda: person("Spark Admin"), 0),
        (lambda: person(is_staff=True), 0),
        (person, 1),
        (lambda: member(WorkspaceMembership.ROLE_BRAND_REVIEWER), 1),
    ],
    ids=["client", "spark admin", "staff", "ambassador", "ambassador and client"],
)
def test_only_an_ambassador_login_costs_a_query(make, extra, settings):
    user = make()
    off = _queries(user)
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert off - _queries(user) == extra


# ─── The same answers from async code ──────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [AMBASSADORS, CLIENTS])
async def test_the_real_server_path_refuses_too(path, settings):
    async def ask(user):
        token = await sync_to_async(token_of)(user)
        response = await AsyncClient().post(
            path,
            data=json.dumps({"query": "{ me { email } }"}),
            content_type="application/json",
            headers={"authorization": f"JWT {token}"},
        )
        return response.json()

    ambassador = await sync_to_async(person)()
    client = await sync_to_async(person)("Client")
    body = await ask(ambassador)
    assert body["errors"][0]["message"] == AMBASSADOR_SIGNED_IN_MESSAGE
    assert (await ask(client))["data"]["me"]["email"] == client.email
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert (await ask(ambassador))["data"]["me"]["email"] == ambassador.email


@pytest.mark.asyncio
async def test_the_password_check_is_the_same_in_async_code(settings):
    from django.contrib.auth import aauthenticate

    backend = CustomAuthenticationBackend()
    ambassador = await sync_to_async(person)()
    client = await sync_to_async(person)("Client")

    async def signs_in(user):
        found = await aauthenticate(None, username=user.email, password=PASSWORD)
        again = await backend.aget_user(user.pk)
        assert (found is None) is (again is None)
        return found == user

    assert await signs_in(client) is True
    assert await signs_in(ambassador) is False
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert await signs_in(ambassador) is True


def test_the_reason_does_not_carry_over_to_the_next_try():
    from utils.ambassador_sign_in import password_sign_in_refused

    request = RequestFactory().post(CLIENTS)
    ambassador = person()
    assert authenticate(request, username=ambassador.email, password=PASSWORD) is None
    assert password_sign_in_refused(request) is True
    assert authenticate(request, username=ambassador.email, password="wrong") is None
    assert password_sign_in_refused(request) is False
