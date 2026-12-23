"""Each retail sheet's own key: what it opens, and what it does not."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.urls import get_resolver
from django.utils import timezone

from events import sheet_keys
from events.models import EventConfirmation
from events.sheet_event_confirmations import ActionResult
from tenants.models import Tenant, User
from tenants.tests.base import ensure_role

SHEETS = {
    "torch": sheet_keys.TORCH,
    "liquid_death": sheet_keys.LIQUID_DEATH,
    "famus_group": sheet_keys.FAMUS_GROUP,
    "pivot": sheet_keys.PIVOT,
    "long_drink": sheet_keys.LONG_DRINK,
}
SCRIPTS = {
    "torch": "torch",
    "liquid_death": "liquid_death",
    "famus_group": "brand_group",
    "pivot": "brand_group",
    "long_drink": "long_drink",
}
ENDPOINTS = sorted({access.endpoint for access in SHEETS.values()})
MASTER = "the-master-key"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def key_of(name: str) -> str:
    return hashlib.sha256(f"test key {name}".encode()).hexdigest()


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture(autouse=True)
def setup(settings, monkeypatch):
    settings.INTERNAL_CRON_SECRET = MASTER
    settings.SHEET_MASTER_KEY_ACCEPTED = True
    monkeypatch.setattr(
        sheet_keys,
        "SHEET_KEYS",
        {fingerprint(key_of(name)): access for name, access in SHEETS.items()},
    )


def make_tenant(slug, **extra):
    maker, _ = User.objects.get_or_create(
        username="maker",
        defaults={"email": "maker@example.test", "role": ensure_role("Client")},
    )
    return Tenant.objects.create(name=slug, slug=slug, created_by=maker, **extra)


@pytest.fixture
def handled():
    """Stands in for the part that emails and writes to the sheet."""
    with patch("events.sheet_event_confirmation_views.handle_action") as handle:
        handle.return_value = ActionResult(
            ok=True, action="send", status="Sent", message="ok", dry_run=True
        )
        yield handle


def post(endpoint, *, sheet_id=None, sheet_key=None, master=None, **body):
    headers = {}
    if sheet_key is not None:
        headers["X-Sheet-Key"] = sheet_key
    if master is not None:
        headers["X-Cron-Secret"] = master
    if sheet_id is not None:
        body["sheetId"] = sheet_id
    return Client().post(
        f"/internal/{endpoint}",
        data=json.dumps({"action": "send", "rowNumber": 2, "values": {}, **body}),
        content_type="application/json",
        headers=headers,
    )


# --- what a sheet key opens -------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("name", SHEETS)
def test_a_sheet_key_works_on_its_own_sheet(handled, settings, name):
    # On its own: the master key can be refused, or missing altogether.
    settings.SHEET_MASTER_KEY_ACCEPTED = False
    settings.INTERNAL_CRON_SECRET = ""
    access = SHEETS[name]
    answer = post(access.endpoint, sheet_id=access.sheet_id, sheet_key=key_of(name))
    assert answer.status_code == 200
    assert handled.call_args.kwargs["sheet_id"] == access.sheet_id


@pytest.mark.django_db
@pytest.mark.parametrize("name", SHEETS)
def test_a_sheet_key_is_refused_for_every_other_sheet(handled, name):
    own = SHEETS[name]
    for other in SHEETS.values():
        if other.sheet_id == own.sheet_id:
            continue
        answer = post(own.endpoint, sheet_id=other.sheet_id, sheet_key=key_of(name))
        assert (answer.status_code, answer.json()["error"]) == (403, "wrong-sheet")
    handled.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("name", SHEETS)
def test_a_sheet_key_is_refused_at_every_other_endpoint(handled, name):
    own = SHEETS[name]
    for endpoint in ENDPOINTS:
        if endpoint == own.endpoint:
            continue
        answer = post(endpoint, sheet_id=own.sheet_id, sheet_key=key_of(name))
        assert (answer.status_code, answer.json()["error"]) == (403, "wrong-sheet")
    handled.assert_not_called()


@pytest.mark.django_db
def test_a_missing_sheet_id_never_lands_on_another_workbook(handled):
    endpoint = sheet_keys.PIVOT.endpoint
    # The shared endpoint fills in the Famus workbook.
    assert post(endpoint, sheet_key=key_of("pivot")).status_code == 403
    # A blank id falls through to the Torch workbook.
    assert post(endpoint, sheet_id=" ", sheet_key=key_of("pivot")).status_code == 403
    assert (
        post(endpoint, sheet_id=" ", sheet_key=key_of("famus_group")).status_code == 403
    )
    handled.assert_not_called()

    assert post(endpoint, sheet_key=key_of("famus_group")).status_code == 200
    assert handled.call_args.kwargs["sheet_id"] == sheet_keys.FAMUS_GROUP.sheet_id


@pytest.mark.django_db
def test_a_workbook_moved_in_settings_needs_its_own_key(handled):
    make_tenant("famus-energy", retail_sheet_id="moved-workbook")
    endpoint = sheet_keys.FAMUS_GROUP.endpoint
    # The default now names the new workbook, which this key is not for.
    assert post(endpoint, sheet_key=key_of("famus_group")).status_code == 403
    assert (
        post(
            endpoint, sheet_id="moved-workbook", sheet_key=key_of("famus_group")
        ).status_code
        == 403
    )
    handled.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "0" * 64,
        key_of("torch").upper(),
        key_of("torch") + " x",
        key_of("torch")[:-1],
        fingerprint(key_of("torch")),
        MASTER,
        "é" * 64,
    ],
)
def test_an_unknown_key_is_refused_even_beside_the_master_key(handled, bad):
    torch = sheet_keys.TORCH
    for master in (None, MASTER):
        answer = post(
            torch.endpoint, sheet_id=torch.sheet_id, sheet_key=bad, master=master
        )
        assert answer.status_code == 401
    handled.assert_not_called()


def test_a_guessable_key_is_never_accepted(monkeypatch):
    monkeypatch.setattr(
        sheet_keys, "SHEET_KEYS", {fingerprint("torch2026"): sheet_keys.TORCH}
    )
    assert sheet_keys.access_for_key("torch2026") is None


def _cron_paths():
    def walk(patterns, prefix=""):
        for item in patterns:
            path = prefix + str(item.pattern)
            if hasattr(item, "url_patterns"):
                yield from walk(item.url_patterns, path)
            elif path.startswith("internal/cron/"):
                yield re.sub(r"<[^>]+>", "1", path)

    return sorted(set(walk(get_resolver().url_patterns)))


@pytest.mark.django_db
def test_a_sheet_key_opens_no_job_endpoint():
    paths = _cron_paths()
    assert len(paths) > 50
    key = key_of("torch")
    opened = []
    for path in paths:
        for headers in ({"X-Sheet-Key": key}, {"X-Cron-Secret": key}):
            for method in ("post", "get"):
                answer = getattr(Client(), method)(f"/{path}", headers=headers)
                if answer.status_code not in (401, 403, 405):
                    opened.append((path, method, list(headers), answer.status_code))
    assert opened == []


# --- the master key ---------------------------------------------------------


@pytest.mark.parametrize("name", SHEETS)
def test_the_master_key_works_until_it_is_switched_off(handled, settings, name):
    access = SHEETS[name]
    assert (
        post(access.endpoint, sheet_id=access.sheet_id, master=MASTER).status_code
        == 200
    )
    assert handled.call_count == 1

    settings.SHEET_MASTER_KEY_ACCEPTED = False
    answer = post(access.endpoint, sheet_id=access.sheet_id, master=MASTER)
    assert answer.status_code == 401
    assert handled.call_count == 1


def test_a_wrong_or_missing_master_key_is_refused(handled, settings):
    torch = sheet_keys.TORCH
    for master in (None, "", "wrong", MASTER + "x", "é"):
        answer = post(torch.endpoint, sheet_id=torch.sheet_id, master=master)
        assert answer.status_code == 401
    settings.INTERNAL_CRON_SECRET = ""
    answer = post(torch.endpoint, sheet_id=torch.sheet_id, master="")
    assert answer.status_code == 503
    handled.assert_not_called()


# --- a 401 means nothing was sent -------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("keys", [{"sheet_key": key_of("torch")}, {"master": MASTER}])
def test_nothing_past_the_key_check_answers_401(handled, keys):
    torch = sheet_keys.TORCH
    seen = set()
    for error in (ValueError("x"), PermissionDenied("x"), RuntimeError("401")):
        handled.side_effect = error
        seen.add(post(torch.endpoint, sheet_id=torch.sheet_id, **keys).status_code)
    handled.side_effect = None
    for ok in (True, False):
        handled.return_value = ActionResult(
            ok=ok, action="send", status="401", message="401"
        )
        seen.add(post(torch.endpoint, sheet_id=torch.sheet_id, **keys).status_code)
    seen.add(post(torch.endpoint, sheet_id="unknown", **keys).status_code)
    seen.add(post(torch.endpoint, rowNumber=1, **keys).status_code)
    assert seen == {200, 400, 409, 500}


@pytest.mark.django_db
def test_a_refused_key_is_answered_before_the_body_is_read(handled):
    with patch("events.sheet_event_confirmation_views._parse_body") as read:
        assert post(sheet_keys.TORCH.endpoint, sheet_key="0" * 64).status_code == 401
        assert post(sheet_keys.TORCH.endpoint, master="wrong").status_code == 401
        read.assert_not_called()


# --- limits on what a sheet key can do --------------------------------------


@pytest.mark.django_db
def test_a_sheet_key_has_a_daily_ceiling_and_the_master_key_does_not(handled, settings):
    settings.SHEET_KEY_DAILY_LIMIT = 2
    torch, pivot = sheet_keys.TORCH, sheet_keys.PIVOT

    def send(access, **keys):
        return post(access.endpoint, sheet_id=access.sheet_id, **keys).status_code

    # Refused requests do not use up the day.
    post(torch.endpoint, sheet_id=pivot.sheet_id, sheet_key=key_of("torch"))
    assert [send(torch, sheet_key=key_of("torch")) for _ in range(4)] == [
        200, 200, 429, 429,
    ]
    assert handled.call_count == 2
    assert send(pivot, sheet_key=key_of("pivot")) == 200
    assert send(torch, master=MASTER) == 200


def _booking(slug, **extra):
    return EventConfirmation.objects.create(
        tenant=make_tenant(slug),
        ba_name="Test BA",
        ba_email="ba@example.test",
        starts_at=timezone.now() + timedelta(days=3),
        **extra,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("keys", [{"sheet_key": key_of("pivot")}, {"master": MASTER}])
def test_a_row_cannot_cancel_another_brands_booking(keys):
    other = _booking("wook-water", sheet_key="brand-group")
    own = _booking("pivot-energy-drink")
    pivot = sheet_keys.PIVOT

    def cancel(booking):
        return post(
            pivot.endpoint,
            sheet_id=pivot.sheet_id,
            action="cancel",
            values={
                "Confirmation Status": "Sent",
                "Spark Confirmation UUID": str(booking.uuid),
                "Email": "ba@example.test",
            },
            **keys,
        )

    with (
        patch("events.event_confirmations.send_cancellation_email") as mail,
        patch("events.sheet_event_confirmations.write_row_status") as stamp,
    ):
        answer = cancel(other)
        assert answer.status_code == 409
        assert "Nothing was cancelled" in answer.json()["message"]
        mail.assert_not_called()
        stamp.assert_not_called()

        assert cancel(own).status_code == 200
        mail.assert_called_once()

    other.refresh_from_db()
    own.refresh_from_db()
    assert other.cancelled_at is None and other.send_reminders is True
    assert own.cancelled_at is not None


# --- the published list -----------------------------------------------------


def test_every_listed_fingerprint_is_well_formed():
    from importlib import util

    spec = util.find_spec("events.sheet_keys")
    assert spec is not None and spec.loader is not None
    fresh = util.module_from_spec(spec)
    # Read the file itself: the fixture above replaced the live dictionary.
    with patch.dict("sys.modules", {spec.name: fresh}):
        spec.loader.exec_module(fresh)
    allowed = {
        fresh.TORCH, fresh.LIQUID_DEATH, fresh.FAMUS_GROUP, fresh.PIVOT, fresh.LONG_DRINK,
    }
    for mark, access in fresh.SHEET_KEYS.items():
        assert re.fullmatch(r"[0-9a-f]{64}", mark), mark
        assert access in allowed


# --- the scripts, run under node --------------------------------------------

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)
ACCEPTED = {"code": 200, "body": json.dumps({"ok": True, "dryRun": True})}
REFUSED = {"code": 401, "body": json.dumps({"ok": False, "error": "unauthorized"})}
OLD = "old-shared-key"
# The part that is pasted into every sheet unchanged starts here.
KEY_BLOCK = "// This sheet's own Spark key."


def script(name: str) -> Path:
    return ROOT / "scripts" / f"{SCRIPTS[name]}_sheet_event_confirmations.gs"


def run_script(name, *run, props=None, replies=(), path=None):
    job = {
        "script": str(path or script(name)),
        "sheetId": SHEETS[name].sheet_id,
        "props": props or {},
        "replies": list(replies),
        "run": run,
    }
    done = subprocess.run(
        ["node", str(HERE / "sheet_script_stub.js")],
        input=json.dumps(job),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def serve(request):
    """The real endpoint's answer to a request the script made."""
    answer = Client().post(
        "/internal/" + request["url"].split("/internal/")[1],
        data=request["body"],
        content_type="application/json",
        headers=request["headers"],
    )
    return {"code": answer.status_code, "body": answer.content.decode()}


def shown(result) -> str:
    """Everything a person or a log could see, including request bodies."""
    return json.dumps(
        [result["logs"], result["toasts"], result["errors"]]
        + [[r["url"], r["body"]] for r in result["requests"]]
    )


@needs_node
@pytest.mark.parametrize("name", SHEETS)
def test_making_a_key_logs_only_its_fingerprint(name):
    first = run_script(name, "createSheetKey", props={"SPARK_CRON_SECRET": OLD})
    key = first["props"]["SPARK_SHEET_KEY"]
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert first["logs"] == [fingerprint(key)]
    assert first["requests"] == [] and first["toasts"] == [] and first["errors"] == []
    assert first["props"]["SPARK_CRON_SECRET"] == OLD

    again = run_script(name, "createSheetKey", props=first["props"])
    assert again["props"] == first["props"]
    assert again["logs"] == first["logs"]

    other = run_script(name, "createSheetKey")
    assert other["props"]["SPARK_SHEET_KEY"] != key


@needs_node
@pytest.mark.parametrize("name", SHEETS)
@pytest.mark.parametrize("tick", ["send", "resend", "cancel"])
def test_the_sheet_key_is_sent_alone(name, tick):
    props = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    result = run_script(name, tick, props=props, replies=[ACCEPTED])
    [request] = result["requests"]
    assert request["headers"] == {"X-Sheet-Key": key_of(name)}
    assert request["url"].endswith(f"/internal/{SHEETS[name].endpoint}")
    body = json.loads(request["body"])
    assert body["sheetId"] == SHEETS[name].sheet_id
    assert body["action"] == ("cancel" if tick == "cancel" else "send")
    assert key_of(name) not in shown(result) and OLD not in shown(result)


@needs_node
@pytest.mark.parametrize("name", SHEETS)
def test_a_401_is_retried_once_with_the_old_key(name):
    props = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    result = run_script(name, "send", props=props, replies=[REFUSED, REFUSED])
    first, second = result["requests"]
    assert first["headers"] == {"X-Sheet-Key": key_of(name)}
    assert second["headers"] == {"X-Cron-Secret": OLD}
    assert (first["url"], first["body"]) == (second["url"], second["body"])
    assert len(result["toasts"]) == 1 and "401" in result["toasts"][0]
    assert key_of(name) not in shown(result) and OLD not in shown(result)


@needs_node
@pytest.mark.parametrize("name", SHEETS)
def test_nothing_else_is_ever_retried(name):
    both = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    for code in (400, 403, 404, 409, 429, 500, 502, 503):
        reply = {"code": code, "body": json.dumps({"ok": False, "message": "why"})}
        result = run_script(name, "send", props=both, replies=[reply])
        assert len(result["requests"]) == 1, code
        assert result["toasts"] == ["why"] and result["errors"] == []
    # A request that never got an answer may still have been handled.
    result = run_script(name, "send", props=both, replies=[{"fail": "timed out"}])
    assert len(result["requests"]) == 1 and result["errors"] == ["timed out"]
    # Once the old key is gone there is nothing to fall back to.
    only = {"SPARK_SHEET_KEY": key_of(name)}
    result = run_script(name, "send", props=only, replies=[REFUSED])
    assert len(result["requests"]) == 1 and "401" in result["toasts"][0]


@needs_node
@pytest.mark.parametrize("name", SHEETS)
def test_a_sheet_without_its_own_key_works_as_before(name):
    old = {"SPARK_CRON_SECRET": OLD}
    result = run_script(name, "send", props=old, replies=[ACCEPTED])
    assert [r["headers"] for r in result["requests"]] == [{"X-Cron-Secret": OLD}]
    # And its 401 is final.
    result = run_script(name, "send", props=old, replies=[REFUSED])
    assert len(result["requests"]) == 1

    none = run_script(name, "send")
    assert none["requests"] == [] and "createSheetKey" in none["toasts"][0]


@needs_node
@pytest.mark.parametrize("name", SHEETS)
def test_the_old_key_is_removed_only_after_the_new_one_is_accepted(name):
    both = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    result = run_script(name, "removeOldKey", props=both, replies=[ACCEPTED])
    [request] = result["requests"]
    assert request["headers"] == {"X-Sheet-Key": key_of(name)}
    assert json.loads(request["body"])["dryRun"] is True
    assert result["props"] == {"SPARK_SHEET_KEY": key_of(name)}
    assert key_of(name) not in shown(result) and OLD not in shown(result)

    refusals = [
        REFUSED,
        {"code": 403, "body": json.dumps({"ok": False})},
        {"code": 500, "body": "oops"},
        {"code": 200, "body": "<html>sign in</html>"},
        {"code": 200, "body": "null"},
        {"code": 200, "body": json.dumps({"ok": False, "dryRun": True})},
        {"code": 200, "body": json.dumps({"ok": True})},
        {"fail": "timed out"},
    ]
    for reply in refusals:
        result = run_script(name, "removeOldKey", props=both, replies=[reply])
        assert result["props"] == both, reply
        assert len(result["requests"]) == 1

    old = {"SPARK_CRON_SECRET": OLD}
    result = run_script(name, "removeOldKey", props=old)
    assert result["props"] == old and result["requests"] == []
    # What the owner looks for right after pasting, before making a key.
    assert result["logs"][0] == "This sheet has no key yet. Run createSheetKey first."


# The edits that move a copy already installed in a sheet to its own key, each as
# (new text, the text it replaced). They are made by hand, so one can be missed.
HAND_EDITS = {
    "reads the key": (
        "  var secret =\n    props.getProperty('SPARK_SHEET_KEY') || "
        "props.getProperty('SPARK_CRON_SECRET');\n",
        "  var secret = props.getProperty('SPARK_CRON_SECRET');\n",
    ),
    "sends with it": (
        "  var resp = _postToSpark_(base.",
        "  var resp = UrlFetchApp.fetch(base.",
    ),
    "old header gone": (
        "    payload: JSON.stringify(payload),\n",
        "    headers: { 'X-Cron-Secret': secret },\n"
        "    payload: JSON.stringify(payload),\n",
    ),
}


def script_missing(tmp_path, name, *missed) -> Path:
    text = script(name).read_text()
    for edit in missed:
        new, old = HAND_EDITS[edit]
        assert text.count(new) == 1, edit
        text = text.replace(new, old)
    path = tmp_path / "installed.gs"
    path.write_text(text)
    return path


@needs_node
@pytest.mark.parametrize("name", SHEETS)
@pytest.mark.parametrize(
    "missed",
    [
        ("reads the key",),
        ("sends with it",),
        ("sends with it", "old header gone"),
        ("reads the key", "sends with it", "old header gone"),
    ],
    ids=" + ".join,
)
def test_the_old_key_stays_while_send_does_not_use_the_new_one(tmp_path, name, missed):
    both = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    path = script_missing(tmp_path, name, *missed)
    for run in ("testSheetKey", "removeOldKey"):
        # Spark would say yes: only the script's own Send code is behind.
        result = run_script(name, run, props=both, replies=[ACCEPTED], path=path)
        assert result["props"] == both and result["requests"] == []
        assert result["errors"] == []
        assert "does not use the sheet key yet" in result["logs"][0]
        assert "Old key removed" not in shown(result)
        assert ("Nothing was removed." in result["logs"]) == (run == "removeOldKey")


@needs_node
@pytest.mark.parametrize("name", SHEETS)
def test_the_old_key_stays_when_the_send_code_cannot_be_found(tmp_path, name):
    both = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    own, mark, block = script(name).read_text().partition(KEY_BLOCK)
    assert mark and "function _postRow_(" in own
    path = tmp_path / "installed.gs"
    path.write_text(own.replace("_postRow_", "_sendRow_") + mark + block)
    result = run_script(name, "removeOldKey", props=both, replies=[ACCEPTED], path=path)
    assert result["props"] == both and result["requests"] == []
    assert result["errors"] == []


@needs_node
@pytest.mark.parametrize("name", SHEETS)
@pytest.mark.parametrize("missed", [(), ("old header gone",)], ids=["none", "header"])
def test_send_works_once_the_old_key_is_removed(tmp_path, name, missed):
    both = {"SPARK_SHEET_KEY": key_of(name), "SPARK_CRON_SECRET": OLD}
    path = script_missing(tmp_path, name, *missed)
    result = run_script(
        name, "removeOldKey", "send", props=both, replies=[ACCEPTED] * 2, path=path
    )
    assert result["props"] == {"SPARK_SHEET_KEY": key_of(name)}
    assert result["toasts"] == [] and result["errors"] == []
    assert [r["headers"] for r in result["requests"]] == [
        {"X-Sheet-Key": key_of(name)}
    ] * 2


@needs_node
@pytest.mark.django_db
def test_a_fingerprint_under_the_wrong_name_stops_that_sheet_until_fixed(
    handled, monkeypatch
):
    """The two workbooks that share a script, listed the wrong way round."""
    famus, pivot = fingerprint(key_of("famus_group")), fingerprint(key_of("pivot"))
    monkeypatch.setitem(sheet_keys.SHEET_KEYS, famus, sheet_keys.PIVOT)
    monkeypatch.setitem(sheet_keys.SHEET_KEYS, pivot, sheet_keys.FAMUS_GROUP)

    def tick_send(props):
        """What Send does, with the real endpoint answering each request."""
        replies = []
        while True:
            result = run_script("pivot", "send", props=props, replies=replies)
            if len(result["requests"]) == len(replies):
                return [r["code"] for r in replies], result["toasts"]
            replies.append(serve(result["requests"][-1]))

    both = {"SPARK_SHEET_KEY": key_of("pivot"), "SPARK_CRON_SECRET": MASTER}
    codes, toasts = tick_send(both)
    assert codes == [403]
    assert toasts == ["This key belongs to another sheet. Nothing was sent."]
    handled.assert_not_called()

    # The way out that needs no release: without its own key it uses the old one.
    assert tick_send({"SPARK_CRON_SECRET": MASTER}) == ([200], [])

    # The lasting fix: the right name in the list, and nothing to do in the sheet.
    monkeypatch.setitem(sheet_keys.SHEET_KEYS, pivot, sheet_keys.PIVOT)
    assert tick_send(both) == ([200], [])


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize("name", SHEETS)
def test_what_the_script_sends_is_what_the_server_accepts(monkeypatch, name):
    """The whole path: make a key, list its fingerprint, ask, get accepted."""
    made = run_script(name, "createSheetKey")
    asked = run_script(name, "testSheetKey", props=made["props"], replies=[REFUSED])
    [request] = asked["requests"]

    def ask():
        with (
            patch("events.event_confirmations.send_cancellation_email") as mail,
            patch("events.sheet_event_confirmations.write_row_status") as stamp,
        ):
            reply = serve(request)
        mail.assert_not_called()
        stamp.assert_not_called()
        return reply

    assert ask()["code"] == 401
    monkeypatch.setitem(sheet_keys.SHEET_KEYS, made["logs"][0], SHEETS[name])
    reply = ask()
    assert reply["code"] == 200
    done = run_script(
        name,
        "removeOldKey",
        props={**made["props"], "SPARK_CRON_SECRET": OLD},
        replies=[reply],
    )
    assert "SPARK_CRON_SECRET" not in done["props"]


def test_the_key_code_is_the_same_in_every_script():
    blocks = {
        script(name).read_text().split(KEY_BLOCK)[1]
        for name in SHEETS
    }
    assert len(blocks) == 1
