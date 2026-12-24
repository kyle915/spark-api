"""Google-signed sign-in for the cron endpoints Cloud Scheduler calls.

Tokens here are really signed (with a throwaway key standing in for Google's),
so signature, expiry, audience and account are all checked for real.
"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlencode

import httpx
import jwt
import pytest
from asgiref.sync import async_to_sync
from cryptography.hazmat.primitives.asymmetric import rsa
from django.http import HttpResponse, JsonResponse
from django.test import AsyncClient, Client, RequestFactory

from digest import cron_core, cron_google_auth
from digest.models import CronRun

ACCOUNT = "scheduler@example-project.iam.gserviceaccount.com"
AUDIENCE = "https://api.example.test"

GOOGLE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

_real_fetch_keys = cron_google_auth._fetch_keys


def _planned(name: str) -> list[str]:
    """Every address Google may call for this endpoint."""
    return [
        f"/internal/cron/{name}?{urlencode(settings)}"
        for settings in cron_google_auth.GOOGLE_SIGNED_ENDPOINTS[name]
    ]


OPEN = _planned("auto-clock-out")[0]
PLANNED = [url for name in cron_google_auth.GOOGLE_SIGNED_ENDPOINTS for url in _planned(name)]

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


def _post(path, **headers):
    return Client().post(path, headers={"Authorization": f"Bearer {_token()}", **headers})


@pytest.mark.django_db(transaction=True)
def test_a_google_signed_request_is_let_in_and_recorded():
    assert _post(OPEN).status_code == 200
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
        "/internal/cron/send-admin-digest?dry_run=true",
        "/internal/cron/check-pilot-lifecycle?dry_run=true",
        "/internal/cron/recap-nudges",
    ],
)
def test_the_token_opens_only_listed_endpoints(path):
    assert _get(_token(), path=path).status_code == 401
    assert _get(path=path, **{"X-Cron-Secret": "header-key"}).status_code == 200


# What the ten-minute job runs, each with an address of its own.
TICK_STEPS = {
    "ambassador-job-reminders",
    "send-open-shift-alerts",
    "shift-sms",
    "send-event-confirmations",
    "noshow-cascade",
    "no-show-alerts",
    "clock-links",
}
TICK = "/internal/cron/shift-ops-tick?dry_run=false"


@pytest.mark.django_db(transaction=True)
def test_the_token_runs_every_step_of_the_ten_minute_job():
    answer = _post(TICK)
    assert answer.status_code == 200, answer.content
    assert answer.json()["failed"] == []
    assert set(CronRun.objects.values_list("name", flat=True)) == {"shift-ops-tick", *TICK_STEPS}


@pytest.mark.parametrize("step", sorted(TICK_STEPS))
def test_the_token_opens_no_step_on_its_own(step):
    path = f"/internal/cron/{step}"
    for query in ("", "?dry_run=true", "?dry_run=false"):
        assert _post(path + query).status_code == 401, query
    assert not CronRun.objects.exists()


@pytest.mark.parametrize("step", sorted(TICK_STEPS))
def test_nobody_can_pose_as_the_ten_minute_job(step):
    """The mark it puts on its own calls is an object in this process."""
    name, value = "_cron_caller", "object"
    for headers in (
        {name: value},
        {"X-Cron-Caller": value, "Cron-Caller": value},
        {"Cookie": f"{name}={value}"},
        {"X-Cron-Secret": value},
    ):
        response = Client().post(
            f"/internal/cron/{step}?{name}={value}", {name: value}, headers=headers
        )
        assert response.status_code == 401, headers


@pytest.mark.parametrize("path", [OPEN, TICK, "/internal/cron/abuse-usage-watch"])
def test_a_caller_without_a_key_cannot_make_a_job_look_alive(path):
    """Whatever the answer is: anybody gets a 200 for OPTIONS."""
    for method in ("options", "put", "delete", "head", "get", "post"):
        getattr(Client(), method)(path)
        assert not CronRun.objects.exists(), method


def test_a_key_with_odd_letters_is_refused_not_an_error():
    answer = Client().post(OPEN, headers={"X-Cron-Secret": "k\u00e9y"})
    assert answer.status_code == 401
    assert not CronRun.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["shift-ops-tick", "shift-sms", "inventory-ops-alerts"])
def test_a_practice_run_is_not_the_last_run(path):
    key = {"X-Cron-Secret": "header-key"}
    path = f"/internal/cron/{path}"
    assert Client().post(f"{path}?dry_run=true", headers=key).status_code == 200
    assert Client().post(path, {"dry_run": "1"}, headers=key).status_code == 200
    assert not CronRun.objects.exists()
    assert Client().post(path, headers=key).status_code == 200
    assert CronRun.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("clock-links?action=list", 200),
        ("refresh-product-knowledge?action=list", 200),
        ("sales-assist?action=status", 200),
        ("read-recap-receipts?find_merchant=Sample", 200),
        ("read-recap-receipts?date_from=bad", 400),
        # The setting that makes it real is left out.
        ("clock-links?action=sync", 200),
        ("generate-brand-insights", 200),
        ("generate-weekly-client-summaries", 200),
        ("tag-recap-photos", 200),
        ("reconcile-tracker-rows", 200),
        ("geocode-account-map", 200),
        ("audit-tenant-onboarding?execute=false", 200),
        ("sales-assist?action=renewals", 200),
    ],
)
def test_a_look_or_a_practice_run_does_not_make_a_job_look_alive(path, status):
    """A job that stopped would be reported a day or a week later."""
    key = {"X-Cron-Secret": "header-key"}
    path, _, query = f"/internal/cron/{path}".partition("?")
    assert Client().post(f"{path}?{query}", headers=key).status_code == status
    assert not CronRun.objects.exists()
    form = dict(setting.split("=") for setting in query.split("&") if setting)
    assert Client().post(path, form, headers=key).status_code == status
    assert not CronRun.objects.exists()


@pytest.mark.parametrize("url", PLANNED)
def test_opening_a_job_in_a_browser_is_not_a_run(url):
    request = RequestFactory().get(url)
    cron_core.mark_checked(request)
    assert not cron_core.job_ran(request, JsonResponse({"ok": True}))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "path",
    [
        # Only looks, and emails what it found.
        "audit-tenant-onboarding?execute=false&notify=true",
        "audit-brand-group-sheet-config",
        # The server's own setting holds the drafts back.
        "sales-assist?action=renewals&mode=due&apply=true",
        "geocode-account-map?execute=true&limit=50",
        "generate-brand-insights?dry_run=false",
        "clock-links?action=sync&apply=true",
    ],
)
def test_a_planned_run_counts_whatever_it_changes(path):
    answer = Client().post(f"/internal/cron/{path}", headers={"X-Cron-Secret": "header-key"})
    assert answer.status_code == 200, answer.content
    assert CronRun.objects.get().name == path.partition("?")[0]


def test_a_run_that_failed_counts():
    request = RequestFactory().post("/internal/cron/shift-sms")
    cron_core.mark_checked(request)
    assert cron_core.job_ran(request, JsonResponse({"ok": False}, status=500))
    assert cron_core.job_ran(request, HttpResponse("not JSON", status=502))


def test_a_stranger_cannot_cause_an_error_with_a_huge_form():
    """Django refuses to read it, logs an error, and staff get an email."""
    form = {f"field{n}": "1" for n in range(1001)}
    for token in ("made-up", _token(key=OTHER_KEY)):
        answer = Client().post(OPEN, form, headers={"Authorization": f"Bearer {token}"})
        assert answer.status_code == 401


def test_only_the_mark_itself_opens_the_door():
    request = RequestFactory().post("/internal/cron/shift-sms")
    for forged in (True, "object", object(), cron_core.mark_checked):
        setattr(request, "_cron_caller", forged)
        refused = cron_core._check_secret(request)
        assert refused is not None and refused.status_code == 401
    cron_core.mark_checked(request)
    assert cron_core._check_secret(request) is None


def test_clock_links_accepts_the_token_for_sync_only():
    path = "/internal/cron/clock-links"
    assert _post(f"{path}?action=sync&apply=true").status_code == 200
    for query in ("", "?action=list", "?action=purge-session", "?action=sync&action=list"):
        assert _post(path + query).status_code == 401, query


@pytest.mark.parametrize("url", PLANNED)
def test_the_token_opens_a_job_with_its_exact_settings_only(monkeypatch, url):
    allowed = cron_google_auth._endpoint_allowed
    path, _, query = url.partition("?")
    settings = query.split("&") if query else []
    asked = RequestFactory()

    assert allowed(asked.post(url))
    for wrong in (
        [*settings, "tenant_id=1"],
        [*settings, "limit=500", "limit=500"],
        *([s for s in settings if s != left_out] for left_out in settings),
        *([f"{s}0" if s == changed else s for s in settings] for changed in settings),
        *([*settings, twice] for twice in settings),
    ):
        assert not allowed(asked.post(f"{path}?{'&'.join(wrong)}")), wrong
    signed = {"Authorization": f"Bearer {_token()}"}
    assert cron_google_auth.google_signed(asked.post(url, headers=signed))
    assert not cron_google_auth.google_signed(asked.post(url, {"tenant_id": "1"}, headers=signed))
    assert not allowed(asked.post(f"{path}/?{query}"))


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
@pytest.mark.parametrize("url", PLANNED)
def test_the_key_download_never_holds_up_other_requests(monkeypatch, url, method):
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
    response = async_to_sync(getattr(AsyncClient(), method))(
        url, headers={"Authorization": f"Bearer {_token()}"}
    )
    if method == "get" and response.status_code == 405:
        return  # it takes POST only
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
