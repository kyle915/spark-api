"""Google-signed sign-in for the cron endpoints Cloud Scheduler calls.

Tokens here are really signed (with a throwaway key standing in for Google's),
so signature, expiry, audience and account are all checked for real.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import jwt
import pytest
from asgiref.sync import async_to_sync
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import AsyncClient, Client

from digest import cron_google_auth
from digest.models import CronRun

ACCOUNT = "scheduler@example-project.iam.gserviceaccount.com"
AUDIENCE = "https://api.example.test"
OPEN = "/internal/cron/auto-clock-out"

GOOGLE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

_real_fetch_keys = cron_google_auth._fetch_keys

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def google(settings, monkeypatch):
    settings.INTERNAL_CRON_SECRET = "header-key"
    settings.CRON_GOOGLE_SERVICE_ACCOUNT = ACCOUNT
    settings.CRON_GOOGLE_AUDIENCE = AUDIENCE
    fetches: list[float] = []

    def fetch():
        fetches.append(time.monotonic())
        return {"key-1": GOOGLE_KEY.public_key()}

    monkeypatch.setattr(cron_google_auth, "_fetch_keys", fetch)
    monkeypatch.setattr(cron_google_auth, "_keys", {})
    monkeypatch.setattr(cron_google_auth, "_keys_fetched_at", float("-inf"))
    monkeypatch.setattr(cron_google_auth, "_keys_tried_at", float("-inf"))
    return fetches


def _token(*, key=GOOGLE_KEY, kid="key-1", algorithm="RS256", **changes):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": AUDIENCE,
        "email": ACCOUNT,
        "email_verified": True,
        "iat": now,
        "exp": now + 3600,
        **changes,
    }
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def _get(token=None, *, path=OPEN, scheme="Bearer", **headers):
    if token is not None:
        headers["Authorization"] = f"{scheme} {token}"
    return Client().get(path, headers=headers)


def test_a_google_signed_request_is_let_in_and_recorded():
    assert _get(_token()).status_code == 200
    assert CronRun.objects.filter(name="auto-clock-out").count() == 1


def test_the_header_key_still_works_alone():
    assert _get(**{"X-Cron-Secret": "header-key"}).status_code == 200


def test_a_wrong_header_key_is_not_rescued_by_a_token():
    assert _get(_token(), **{"X-Cron-Secret": "wrong"}).status_code == 401


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": "https://somewhere-else.test"},
        {"aud": None},
        {"email": "someone@example.test"},
        {"email": None},
        {"email_verified": False},
        {"email_verified": None},
        {"iss": "https://issuer.example.test"},
        {"exp": int(time.time()) - 3600},
        {"exp": None},
        {"key": OTHER_KEY},
        {"kid": "key-unknown"},
    ],
    ids=lambda changes: "-".join(f"{k}" for k in changes),
)
def test_a_bad_token_is_refused(changes):
    assert _get(_token(**changes)).status_code == 401
    assert not CronRun.objects.exists()


def test_a_token_signed_another_way_is_refused():
    shared = _token(key="x" * 32, algorithm="HS256")
    unsigned = _token(key=None, algorithm="none")
    for token in (shared, unsigned, "not-a-token", ""):
        assert _get(token).status_code == 401
    assert _get(_token(), scheme="JWT").status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/internal/cron/send-admin-digest",
        "/internal/cron/shift-ops-tick",
        "/internal/cron/recap-nudges",
    ],
)
def test_the_token_opens_only_listed_endpoints(path):
    assert _get(_token(), path=path).status_code == 401
    assert _get(path=path, **{"X-Cron-Secret": "header-key"}).status_code == 200


def test_clock_links_accepts_the_token_for_sync_only():
    def post(query):
        return Client().post(
            f"/internal/cron/clock-links{query}",
            headers={"Authorization": f"Bearer {_token()}"},
        )

    assert post("?action=sync").status_code == 200
    for query in ("", "?action=list", "?action=purge-session", "?action=sync&action=list"):
        assert post(query).status_code == 401, query


@pytest.mark.parametrize("name", ["CRON_GOOGLE_SERVICE_ACCOUNT", "CRON_GOOGLE_AUDIENCE"])
def test_off_until_both_settings_are_set(settings, google, name):
    setattr(settings, name, "")
    assert _get(_token()).status_code == 401
    assert google == []


def test_keys_are_fetched_once_and_bad_key_ids_cannot_force_more(google):
    for _ in range(3):
        assert _get(_token()).status_code == 200
    for n in range(3):
        assert _get(_token(kid=f"made-up-{n}")).status_code == 401
    assert len(google) == 1


def test_says_so_when_google_keys_cannot_be_fetched(monkeypatch):
    def fail():
        raise OSError("no network")

    monkeypatch.setattr(cron_google_auth, "_fetch_keys", fail)
    assert _get(_token()).status_code == 503
    assert _get(**{"X-Cron-Secret": "header-key"}).status_code == 200


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("name", sorted(cron_google_auth.GOOGLE_SIGNED_ENDPOINTS))
def test_the_key_download_never_holds_up_other_requests(monkeypatch, name, method):
    """Downloading on the event loop would freeze everyone on that server copy."""
    on_the_event_loop: list[bool] = []

    def fail():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_the_event_loop.append(False)
        else:
            on_the_event_loop.append(True)
        raise OSError("no network")  # refused here, so no job starts

    monkeypatch.setattr(cron_google_auth, "_fetch_keys", fail)
    needs = cron_google_auth.GOOGLE_SIGNED_ENDPOINTS[name]
    query = "&".join(f"{key}={value}" for key, value in needs.items())
    response = async_to_sync(getattr(AsyncClient(), method))(
        f"/internal/cron/{name}?{query}",
        headers={"Authorization": f"Bearer {_token()}"},
    )
    if method == "get" and name in ("clock-links", "read-recap-receipts"):
        assert response.status_code == 405  # these take POST only
        return
    assert response.status_code == 503
    assert on_the_event_loop == [False]


def test_the_key_download_gives_up_quickly(monkeypatch):
    asked: dict[str, float] = {}

    def get(url, *, timeout):
        asked[url] = timeout
        raise httpx.ConnectTimeout("slow network")

    monkeypatch.setattr(cron_google_auth, "_fetch_keys", _real_fetch_keys)
    monkeypatch.setattr(httpx, "get", get)
    assert _get(_token()).status_code == 503
    assert asked == {cron_google_auth.GOOGLE_KEYS_URL: 2.0}
