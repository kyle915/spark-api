"""With ambassador sign-in off, none of our emails or texts asks an ambassador
to sign in, and staff can still add, invite and message them."""

from __future__ import annotations

import datetime
import io
import re
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.utils import timezone
from gqlauth.models import UserStatus

from ambassadors.models import (
    Ambassador,
    AmbassadorEvent,
    AmbassadorInvitation,
    OpenShift,
)
from ambassadors.services import reset_ba_welcome_and_email
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from documents.management.commands import send_document_expiry_reminders as reminders
from pilot.models import WorkspaceMembership
from spark_mcp.tests.test_mcp import (  # noqa: F401 - _mcp_settings is a fixture
    BASE,
    REDIRECT,
    _mcp_settings,
    _pkce,
    register,
)
from tenants.models import TenantedUser, User
from tenants.tests.base import ensure_role
from utils.ambassador_sign_in import (
    AMBASSADOR_SAVED_MESSAGE,
    AMBASSADOR_SIGN_IN_OFF_MESSAGE,
    NO_SIGN_IN_EMAIL_MESSAGE,
)
from utils.tests.test_ambassador_sign_in import (
    AMBASSADORS,
    CLIENTS,
    MOBILE,
    PASSWORD,
    SPARK,
    booked_ambassador,
    brand,
    gql,
    member,
    mutate,
    person,
    token_of,
)

pytestmark = pytest.mark.django_db(transaction=True)
ASKS_TO_SIGN_IN = re.compile(
    r"sign(ing)?[ -]in\b|log(ging)?[ -]in\b|/login|password|verify[ -](your|account)|"
    r"magic|open (the app|spark)|in the app|in spark\b",
    re.I,
)


@pytest.fixture(autouse=True)
def _start(settings):
    cache.clear()
    settings.AMBASSADOR_SIGN_IN_ENABLED = False
    settings.NEW_AMBASSADOR_ALERT_EMAILS = ["staffing@example.test"]


@pytest.fixture
def outbox(monkeypatch):
    """Every email that would have gone out, instead of sending it."""
    sent: list = []

    def record(mailer, *_, **__):
        sent.append(mailer)
        return True

    async def record_async(mailer, *_, **__):
        sent.append(mailer)

    for method in ("send", "send_now"):
        monkeypatch.setattr(f"utils.mailer.Mailer.{method}", record)
    for method in ("send_async", "send_async_now"):
        monkeypatch.setattr(f"utils.mailer.Mailer.{method}", record_async)
    return sent


def to(outbox, email) -> list[str]:
    return [
        type(m).__name__ for m in outbox if email in (m.envelope().to_emails or [])
    ]


def staff_call(name, input_type, fields, **values) -> dict:
    token = token_of(person("Spark Admin"))
    body = gql(
        CLIENTS,
        f"mutation M($input: {input_type}!) {{ {name}(input: $input) {{ {fields} }} }}",
        {"input": values},
        token=token,
    )
    assert "errors" not in body, body
    return body["data"][name]


# ─── People who sign themselves up ─────────────────────────────────


def _sign_up(path, name, input_type, fields, **more):
    def go(email):
        ensure_role("Ambassador", slug="ambassador", pk=1)
        return mutate(
            path,
            name,
            input_type,
            fields,
            firstName="Pat",
            email=email,
            password1=PASSWORD,
            password2=PASSWORD,
            **more,
        )

    return go


SIGN_UPS = {
    "register, ambassador site": _sign_up(
        AMBASSADORS, "register", "AmbassadorRegisterInput", "success message activationToken", role="AMBASSADOR"
    ),
    "register, web": _sign_up(
        CLIENTS, "register", "ClientRegisterInput", "success message activationToken", role="AMBASSADOR"
    ),
    "public ambassador form": _sign_up(
        SPARK, "createPublicAmbassador", "CreatePublicAmbassadorInput", "success message activationToken"
    ),
    "walk-up": _sign_up(
        MOBILE, "walkupSignUp", "CreatePublicAmbassadorInput", "success message token refreshToken"
    ),
}


@pytest.mark.parametrize("how", SIGN_UPS)
def test_a_sign_up_is_saved_but_starts_no_session(how, outbox, settings):
    result = SIGN_UPS[how]("pat@example.test")
    assert result.pop("success") is True
    assert result.pop("message") == AMBASSADOR_SAVED_MESSAGE
    assert set(result.values()) == {None}  # no token of any kind
    assert User.objects.filter(email="pat@example.test", is_active=True).exists()
    assert not UserStatus.objects.filter(user__email="pat@example.test", verified=True).exists()
    assert to(outbox, "pat@example.test") == []

    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    result = SIGN_UPS[how]("sam@example.test")
    assert result["success"] is True
    assert result["message"] != AMBASSADOR_SAVED_MESSAGE
    assert bool(result.get("token")) is (how == "walk-up")
    assert to(outbox, "sam@example.test") == ["EmailVerificationMailer"]


def test_a_client_who_signs_up_still_verifies_their_email(outbox):
    ensure_role("Client", slug="client", pk=3)
    result = _sign_up(
        CLIENTS, "register", "ClientRegisterInput", "success message", role="CLIENT"
    )("buyer@example.test")
    assert result["message"] == "User registered successfully. Please verify your email."
    assert to(outbox, "buyer@example.test") == ["EmailVerificationMailer"]


@pytest.mark.parametrize("on", [False, True])
def test_the_new_ambassador_alert_does_not_promise_a_sign_in(on, outbox, settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = on
    SIGN_UPS["public ambassador form"]("pat@example.test")
    (alert,) = [m for m in outbox if type(m).__name__ == "NewAmbassadorAlertMailer"]
    text = " ".join(alert.envelope().render_template().split())
    assert ("they can sign in and browse, but" in text) is on
    assert "they can't pick up shifts until you flip them active." in text


@pytest.mark.parametrize("on", [False, True])
def test_accepting_an_invitation_still_makes_the_ambassador(on, outbox, settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = on
    ensure_role("Ambassador", slug="ambassador", pk=1)
    staff = person("Spark Admin")
    AmbassadorInvitation.objects.create(
        email="pat@example.test",
        token="invitation-token",
        expires_at=timezone.now() + datetime.timedelta(days=3),
        invited_by=staff,
        tenant=brand(staff),
        created_by=staff,
        updated_by=staff,
    )
    result = mutate(
        CLIENTS,
        "acceptAmbassadorInvitation",
        "AcceptAmbassadorInvitationInput",
        "success message activationToken",
        token="invitation-token",
        firstName="Pat",
        coordinates=[],
        password1=PASSWORD,
        password2=PASSWORD,
    )
    assert result["success"] is True, result
    assert Ambassador.objects.filter(user__email="pat@example.test").exists()
    assert bool(result["activationToken"]) is on
    assert (result["message"] == AMBASSADOR_SAVED_MESSAGE) is not on


# ─── What staff do ─────────────────────────────────────────────────


def test_staff_can_add_an_ambassador_who_gets_the_welcome_email(outbox):
    ensure_role("Ambassador", slug="ambassador", pk=1)
    result = staff_call(
        "createAmbassadorWithUser",
        "CreateAmbassadorWithUserInput",
        "success message ambassador { isActive }",
        firstName="Pat",
        email="pat@example.test",
        isActive=True,
    )
    assert result["success"] is True, result
    assert result["ambassador"]["isActive"] is True
    assert to(outbox, "pat@example.test") == ["AmbassadorGeneratedPasswordMailer"]
    assert not ASKS_TO_SIGN_IN.search(outbox[0].envelope().render_text())


def test_the_welcome_email_sent_again_does_not_ask_for_a_sign_in(outbox):
    user = booked_ambassador()
    reset_ba_welcome_and_email(user.email)
    assert to(outbox, user.email) == ["AmbassadorGeneratedPasswordMailer"]
    assert not ASKS_TO_SIGN_IN.search(outbox[0].envelope().render_text())


@pytest.mark.parametrize("exists", [False, True])
def test_inviting_an_ambassador_adds_them_without_an_email(exists, outbox, settings):
    ensure_role("Ambassador", slug="ambassador", pk=1)
    user = booked_ambassador() if exists else None
    email = user.email if user else "pat@example.test"
    tenant = brand(person("Spark Admin"))

    def invite(role="ambassador"):
        return staff_call(
            "inviteUser",
            "InviteUserInput",
            "success message",
            email=email,
            role=role,
            tenantId=str(tenant.pk),
        )

    result = invite()
    start = f"{email} already has an account." if exists else f"{email} was added."
    assert result == {
        "success": True,
        "message": f"{start} {NO_SIGN_IN_EMAIL_MESSAGE}",
    }
    assert TenantedUser.objects.filter(user__email=email, tenant=tenant).exists()
    assert to(outbox, email) == []

    # Invited as a client of the brand, the same person gets in.
    assert "sign-in link" in invite("client")["message"]
    assert to(outbox, email) == ["MagicLinkMailer"]

    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert "sign-in link" in invite()["message"]
    assert to(outbox, email) == ["MagicLinkMailer"] * 2


@pytest.mark.parametrize("typed", [str, str.lower, str.upper])
def test_an_ambassador_joins_a_roster_however_their_email_is_typed(typed):
    user = person(email=f"Pat.{uuid.uuid4().hex[:8]}@Example.test")
    Ambassador.objects.create(user=user, created_by=user, updated_by=user)
    tenant = brand(person("Spark Admin"))
    result = staff_call(
        "createAmbassadorInvitation",
        "CreateAmbassadorInvitationInput",
        "success message invitation { id }",
        email=typed(user.email),
        tenantId=str(tenant.pk),
    )
    assert result == {
        "success": True,
        "message": "Existing BA added to your roster.",
        "invitation": None,
    }
    assert TenantedUser.objects.filter(user=user, tenant=tenant).exists()
    assert not AmbassadorInvitation.objects.filter(email__iexact=user.email).exists()


def test_an_exact_email_wins_over_an_older_login_with_other_capitals():
    name = uuid.uuid4().hex[:8]
    person("Client", email=f"Pat.{name}@example.test")
    user = person(email=f"pat.{name}@example.test")
    Ambassador.objects.create(user=user, created_by=user, updated_by=user)
    tenant = brand(person("Spark Admin"))
    result = staff_call(
        "createAmbassadorInvitation",
        "CreateAmbassadorInvitationInput",
        "success message",
        email=user.email,
        tenantId=str(tenant.pk),
    )
    assert result == {"success": True, "message": "Existing BA added to your roster."}
    assert TenantedUser.objects.filter(user=user, tenant=tenant).exists()


@pytest.mark.parametrize("on", [False, True])
def test_a_new_password_is_not_made_for_someone_who_cannot_use_it(on, outbox, settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = on
    only, also_client = person(), member(WorkspaceMembership.ROLE_BRAND_REVIEWER)
    ids = [
        str(Ambassador.objects.create(user=u, created_by=u, updated_by=u).pk)
        for u in (only, also_client)
    ]
    result = staff_call(
        "regenerateAmbassadorPasswords",
        "RegenerateAmbassadorPasswordsInput",
        "results { email success message }",
        ambassadorIds=ids,
    )
    first, second = result["results"]
    assert first["success"] is on and second["success"] is True
    assert ("no longer sign in" in first["message"]) is not on
    only.refresh_from_db()
    also_client.refresh_from_db()
    assert only.check_password(PASSWORD) is not on
    assert not also_client.check_password(PASSWORD)
    sent = to(outbox, only.email) + to(outbox, also_client.email)
    assert sent == ["AmbassadorGeneratedPasswordMailer"] * (2 if on else 1)


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("role,emailed", [("ambassador", False), ("admin", True)])
def test_the_add_user_command(role, emailed, on, outbox, settings):
    settings.AMBASSADOR_SIGN_IN_ENABLED = on
    ensure_role("Ambassador", slug="ambassador", pk=1)
    ensure_role("Spark Admin", slug="spark-admin", pk=2)
    out = io.StringIO()
    call_command(
        "add_tenant_user",
        "--email=pat@example.test",
        f"--role={role}",
        f"--tenant-id={brand(person('Client')).pk}",
        "--apply",
        "--send-invite",
        stdout=out,
    )
    assert User.objects.filter(email="pat@example.test").exists()
    assert bool(to(outbox, "pat@example.test")) is (emailed or on)
    assert (NO_SIGN_IN_EMAIL_MESSAGE in out.getvalue()) is not (emailed or on)


def test_nobody_is_chased_for_never_having_signed_in(settings):
    settings.MOBILE_APP_ENABLED = True
    out = io.StringIO()
    call_command("send_activation_autopilot", stdout=out)
    assert out.getvalue().strip() == "Ambassador sign-in is off. Nothing to send."


# ─── Reminders with another purpose keep it ────────────────────────


@pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("code", ["OPEN-1", ""], ids=["event link", "no event link"])
def test_an_open_shift_message_needs_no_sign_in(code, on, settings):
    """The jobs page is the one link in it that asked for a sign-in."""
    settings.AMBASSADOR_SIGN_IN_ENABLED = on
    make = AmbassadorsGraphQLTestCase()
    ambassador = make.create_ambassador(person())
    tenant = make.create_tenant(name=f"Brand {uuid.uuid4().hex[:8]}")
    AmbassadorEvent.objects.create(
        ambassador=ambassador,
        event=make.create_event(name="Past", tenant=tenant),
        tenant=tenant,
        is_approved=True,
        created_by=ambassador.user,
    )
    event = make.create_event(name="Corner Store", tenant=tenant)
    event.start_time = timezone.now() + datetime.timedelta(days=2)
    event.walkup_code = code
    event.save(update_fields=["start_time", "walkup_code"])
    OpenShift.objects.create(event=event, released_by=person())

    with (
        patch("staffing.cascade._send_sms_fail_open", return_value={"status": "no"}) as sms,
        patch("staffing.cascade._send_email_fail_open", return_value={"status": "sent"}) as mail,
    ):
        call_command("send_open_shift_alerts", stdout=io.StringIO())

    text, email = sms.call_args.kwargs["body"], mail.call_args.kwargs["body"]
    for body in (text, email):
        assert "Corner Store" in body
        assert ("/checkin/OPEN-1" in body) is bool(code)
        assert ("/jobs" in body) is (on and not code)
        assert ("Text 775-406-0435 if you want it." in body) is (not on and not code)
        assert ("Tap to grab it" in body) is bool(on or code)
    assert ("Open shift link:" in email) is bool(on or code)


def _document(days, title="Food Handler Card"):
    return SimpleNamespace(
        title=title,
        doc_type="food_handler",
        expires_on=timezone.localdate() + datetime.timedelta(days=days),
    )


def test_document_reminders_say_how_to_send_it(settings):
    compose = reminders.Command._compose
    today = timezone.localdate()
    one = compose([_document(3)], today)[1]
    many = compose([_document(3), _document(4)], today)[1]
    assert one == (
        "Your Food Handler Card expires in 3 days. Renew it to keep your shift "
        "eligibility active, then text 775-406-0435 and we'll tell you how to send it."
    )
    assert many == (
        "2 of your compliance documents expire soon. Renew them, then text "
        "775-406-0435 and we'll tell you how to send them."
    )
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    assert compose([_document(3)], today)[1].endswith(
        "Renew and re-upload to keep your shift eligibility active."
    )
    assert compose([_document(3), _document(4)], today)[1].endswith(
        "Review and renew them in Spark."
    )


def test_a_document_reminder_email_does_not_ask_for_an_upload_in_spark(settings):
    from documents.models import AmbassadorDocument

    user = person(first_name="Pat")
    ambassador = Ambassador.objects.create(user=user, created_by=user, updated_by=user)
    AmbassadorDocument.objects.create(
        ambassador=ambassador,
        title="Food Handler Card",
        doc_type="food_handler",
        expires_on=timezone.localdate() + datetime.timedelta(days=3),
    )

    def bodies():
        with patch.object(reminders, "_send_expiry_email", return_value=True) as email:
            call_command(
                "send_document_expiry_reminders", "--readiness-hours=0", stdout=io.StringIO()
            )
        return [call.args[2] for call in email.call_args_list]

    (off,) = bodies()
    assert "775-406-0435" in off
    assert not ASKS_TO_SIGN_IN.search(off)
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    (on,) = bodies()
    assert "Please upload your renewed credential in Spark" in on


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("missing", ["paperwork", "training"])
def test_readiness_reminders_point_at_a_page_that_needs_no_sign_in(missing, on, settings):
    from academy.models import TrainingHub
    from documents.readiness import BaShiftReadiness

    settings.AMBASSADOR_SIGN_IN_ENABLED = on
    user = person(first_name="Pat")
    ambassador = Ambassador.objects.create(
        user=user, phone="5555550100", created_by=user, updated_by=user
    )
    tenant = brand(user)
    TrainingHub.objects.create(tenant=tenant, code="TR-1", is_active=True)
    ready = BaShiftReadiness(
        ambassador_id=ambassador.pk,
        missing_ica=missing == "paperwork",
        missing_wingspan=False,
        missing_brand_cert=True,
        missing_docs=[],
        missing_items=["One thing"],
        is_ready=False,
    )
    with (
        patch.object(reminders, "_send_expiry_email", return_value=True) as email,
        patch.object(reminders, "_send_expiry_sms", return_value=True) as sms,
        patch(
            "documents.readiness_schema.compute_ba_shift_readiness",
            return_value={ambassador.pk: ready},
        ),
    ):
        result = _nudge(ambassador, tenant)
    assert result["sentCount"] == 1, result
    for text in (email.call_args.args[2], sms.call_args.args[1]):
        assert ("/onboarding" in text) is (on and missing == "paperwork")
        assert ("Text 775-406-0435 and we'll help you finish." in text) is (
            not on and missing == "paperwork"
        )
        if missing == "training":
            assert "/training/TR-1" in text
    assert "/training/TR-1" in email.call_args.args[2]


def _nudge(ambassador, tenant):
    body = gql(
        CLIENTS,
        "mutation N($ids: [ID!]!, $t: ID) { sendBulkReadinessNudge("
        "ambassadorIds: $ids, tenantId: $t) { success message sentCount } }",
        {"ids": [str(ambassador.pk)], "t": str(tenant.pk)},
        token=token_of(person("Spark Admin")),
    )
    assert "errors" not in body, body
    return body["data"]["sendBulkReadinessNudge"]


# ─── The AI connection page ────────────────────────────────────────


def _open_connector(client):
    reg = register(client)
    _, challenge = _pkce()
    html = client.get(
        "/oauth/authorize",
        {
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s",
        },
    ).content.decode()
    return {
        name: re.findall(f'name="{name}" value="([^"]+)"', html)[0]
        for name in ("req", "form_token")
    }


@pytest.mark.usefixtures("_mcp_settings")
def test_the_ai_connection_page_turns_ambassadors_away_too(outbox, settings):
    ambassador = booked_ambassador()
    client = Client()
    form = _open_connector(client)

    def post(**values):
        cache.clear()
        page = client.post("/oauth/authorize", {**form, **values})
        return page.content.decode().replace("&#x27;", "'")

    login = {"action": "login", "email": ambassador.email}
    assert AMBASSADOR_SIGN_IN_OFF_MESSAGE in post(**login, password=PASSWORD)
    wrong = post(**login, password="wrong")
    assert "didn't match a Spark account" in wrong
    assert AMBASSADOR_SIGN_IN_OFF_MESSAGE not in wrong

    asked = post(action="email_link", email=ambassador.email)
    assert "sent a sign-in link" in asked
    assert outbox == []

    # A link that went out before the setting changed.
    settings.AMBASSADOR_SIGN_IN_ENABLED = True
    post(action="email_link", email=ambassador.email)
    (mail,) = outbox
    settings.AMBASSADOR_SIGN_IN_ENABLED = False
    page = client.get(mail.link.replace(BASE, ""))
    assert page.status_code == 400
    assert AMBASSADOR_SIGN_IN_OFF_MESSAGE in page.content.decode()
