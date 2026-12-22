"""The iPhone and Android apps are turned away, and nobody is sent to them."""

from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import Client

from utils.mobile_app import MOBILE_APP_OFF_MESSAGE

MOBILE = ["/api/v270986/graphql/mobile", "/api/v348263/graphql/mobile"]
WEB = "/api/v615204/graphql/clients"
# spark-mobile src/lib/api.ts: a match makes the app refresh its session and
# retry instead of showing the text.
APP_AUTH_ERROR = re.compile(
    r"authentication required|signature (has )?expired|invalid token|"
    r"token (is )?(expired|invalid)|not (logged in|authenticated)|please log\s?in",
    re.I,
)
STORE_LINK = re.compile(r"apps\.apple\.com|play\.google\.com|spark://|store-button", re.I)


def _post(path, query="{ __typename }"):
    client = Client(enforce_csrf_checks=True)
    return client.post(
        path, data=json.dumps({"query": query}), content_type="application/json"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("path", MOBILE)
def test_the_app_gets_only_the_message(path, settings):
    settings.MOBILE_APP_ENABLED = False
    for query in ("{ __typename }", "mutation { deleteDocument }", "not graphql"):
        response = _post(path, query)
        assert response.status_code == 200
        assert response.json() == {
            "data": None,
            "errors": [{"message": MOBILE_APP_OFF_MESSAGE}],
        }
    assert not APP_AUTH_ERROR.search(MOBILE_APP_OFF_MESSAGE)


@pytest.mark.django_db
def test_the_web_is_not_affected(settings):
    settings.MOBILE_APP_ENABLED = False
    assert _post(WEB).json()["data"] == {"__typename": "Query"}


@pytest.mark.django_db
@pytest.mark.parametrize("path", MOBILE)
def test_one_setting_brings_the_app_back(path, settings):
    settings.MOBILE_APP_ENABLED = True
    assert _post(path).json()["data"] == {"__typename": "Query"}


@pytest.mark.django_db(transaction=True)
def test_no_push_reaches_a_phone_but_the_bell_still_gets_it(settings):
    from ambassadors import push
    from ambassadors.models import PushDevice, PushNotification
    from tenants.models import Role, User
    from utils.expo_push import ExpoPushClient

    settings.MOBILE_APP_ENABLED = False
    role, _ = Role.objects.get_or_create(slug="ambassador", defaults={"name": "BA"})
    user = User.objects.create(username="ba", email="ba@example.com", role=role)
    PushDevice.objects.create(user=user, token="ExponentPushToken[x]", platform="ios")

    class Phone(ExpoPushClient):
        async def send(self, messages):
            raise AssertionError("a push was sent")

    sent = async_to_sync(push.send_push_to_user)(
        user.pk, title="Shift", body="Tomorrow", client=Phone()
    )
    assert sent == 0
    assert PushNotification.objects.filter(user=user, title="Shift").count() == 1
    assert async_to_sync(push.send_silent_update_check_push)(client=Phone()) == (0, 0)


def test_the_second_push_service_is_off_too(settings):
    from utils.onesignal import one_signal_client, onesignal_delivered

    settings.MOBILE_APP_ENABLED = False
    settings.ONESIGNAL_APP_ID = settings.ONESIGNAL_REST_API_KEY = "set"
    settings.ONESIGNAL_API_URL = "http://127.0.0.1:1"  # a real send would fail
    body = async_to_sync(one_signal_client.send_push)(
        external_ids=["1"], title="Shift", message="Tomorrow"
    )
    assert onesignal_delivered(body) is False


def test_nobody_is_chased_to_sign_in_to_the_app(settings, mailoutbox):
    settings.MOBILE_APP_ENABLED = False
    out = io.StringIO()
    call_command("send_activation_autopilot", stdout=out)  # no database needed
    assert "Nothing to send" in out.getvalue()
    assert mailoutbox == []


@pytest.mark.parametrize("password", [None, "Tmp-123"])
def test_welcome_email_explains_the_web_and_has_no_app_link(password):
    html = render_to_string(
        "emails/generated_password.html",
        {"user": SimpleNamespace(first_name="Ana"), "password": password},
    )
    assert not STORE_LINK.search(html)
    assert "nothing to download" in html
    assert "Each event has its own link" in html
    assert ("Tmp-123" in html) is (password is not None)
    assert ("temporary password" in html) is (password is not None)


@pytest.mark.parametrize("link", ["", "https://client.example.com/checkin/AB-1"])
def test_job_invite_has_no_app_link(link):
    html = render_to_string("emails/ambassador_invited_to_job.html", {"deep_link": link})
    assert not STORE_LINK.search(html)
    assert "in the app" not in html
    assert ("Open check-in" in html) is bool(link)
