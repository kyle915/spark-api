"""The connector's lines in the activity log: sign-in, connecting, each tool call."""

from __future__ import annotations

import pytest
from django.test import Client

from spark_mcp.models import McpConnection
from spark_mcp.tests.test_mcp import _pkce, authorize, call, connect, register
from utils.tests.test_security_log import lines  # noqa: F401 - fixture

PASSWORD = "pw-alpha-123"
pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("_mcp_settings")]


def test_connecting_and_asking(world, lines):  # noqa: F811
    c = Client()
    person, brand = world.brand_user, world.tenant
    tok = connect(c, person.email, PASSWORD, brand)
    row = McpConnection.objects.get()

    assert lines.one("signin.password")["result"] == "ok"
    made = lines.one("signin.connector")
    assert (made["result"], made["user_id"], made["tenant_id"]) == ("ok", person.pk, brand.pk)
    assert made["connection_id"] == row.pk
    assert [r["target_type"] for r in lines.named("access.changed")] == ["spark_mcp.McpConnection"]

    call(c, tok["access_token"], "get_program_kpis")
    asked = lines.one("connector.call")
    assert (asked["tool"], asked["user_id"], asked["tenant_id"]) == ("get_program_kpis", person.pk, brand.pk)
    assert asked["result"] == "ok" and "ms" in asked

    lines.rows.clear()
    body = {"grant_type": "refresh_token", "client_id": tok["client_id"]}
    c.post("/oauth/token", {**body, "refresh_token": tok["refresh_token"]})
    c.post("/oauth/token", {**body, "refresh_token": "made-up"})
    good, bad = lines.named("signin.connector_refresh")
    assert good["result"] == "ok" and good["connection_id"] == row.pk
    assert (bad["result"], bad["reason"]) == ("failed", "bad_link")
    for private in (person.email, tok["access_token"], tok["refresh_token"], "made-up"):
        assert private not in lines.text


def test_an_address_with_more_values_than_django_reads(world, lines, monkeypatch):  # noqa: F811
    c = Client()
    token = connect(c, world.brand_user.email, PASSWORD, world.tenant)["access_token"]
    post = c.post
    monkeypatch.setattr(c, "post", lambda path, *a, **k: post(f"{path}?{'&' * 1000}", *a, **k))
    answer = call(c, token, "get_program_kpis")
    line = lines.one("connector.call")
    assert (line["tool"], line["result"], line["user_id"]) == (
        "get_program_kpis", "ok", world.brand_user.pk,
    )  # fmt: skip
    assert answer


def test_a_wrong_password(world, lines):  # noqa: F811
    c = Client()
    authorize(
        c, register(c)["client_id"], _pkce()[1],
        email=world.brand_user.email, password="not-this-one", tenant=world.tenant,
    )  # fmt: skip
    line = lines.one("signin.password")
    assert (line["result"], line["reason"]) == ("failed", "wrong_password")
    assert "not-this-one" not in lines.text
