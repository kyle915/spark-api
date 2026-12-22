"""A body that cannot be used gets the normal 400, however it is nested."""

from __future__ import annotations

import json

import pytest
from django.test import Client

from spark_mcp.json_body import MAX_DEPTH, read_json

from .test_mcp import REDIRECT, call, connect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

DEPTHS = [60_000, 3_000, 900, MAX_DEPTH + 1]


def nested(depth):
    return "[" * depth + "]" * depth


@pytest.fixture
def client():
    # A server error comes back as a 500 instead of being raised here.
    return Client(raise_request_exception=False)


@pytest.fixture
def token(world):
    return connect(Client(), "maya@alphabrew.test", "pw-alpha-123", world.tenant)["access_token"]


def send(client, token, body):
    return client.post(
        "/mcp",
        data=body,
        content_type="application/json",
        HTTP_ACCEPT="application/json, text/event-stream",
        HTTP_AUTHORIZATION=f"Bearer {token}",
        HTTP_MCP_PROTOCOL_VERSION="2025-06-18",
    )


def test_mcp_answers_a_deep_body_with_400(client, token):
    for depth in DEPTHS:
        for body in (
            nested(depth),
            '{"jsonrpc":"2.0","id":%s,"method":"ping"}' % nested(depth),
            '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":%s}}' % nested(depth),
            '{"jsonrpc":"2.0","id":1,"method":"tools/call",'
            '"params":{"name":"list_recaps","arguments":{"state":%s}}}' % nested(depth),
        ):
            reply = send(client, token, body)
            assert reply.status_code == 400, (depth, body[:80], reply.content[:200])
            assert reply.json() == {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error."},
            }
    # The same answer as a body that is not JSON, and the next call works.
    assert send(client, token, "{").status_code == 400
    assert not call(client, token, "get_connection_info").get("isError")


def test_register_answers_a_deep_body_with_400(client):
    for depth in DEPTHS:
        for body in (
            nested(depth),
            '{"redirect_uris":["%s"],"client_name":%s}' % (REDIRECT, nested(depth)),
            '{"redirect_uris":["%s"],"software_id":%s}' % (REDIRECT, nested(depth)),
            '{"redirect_uris":["%s"],"grant_types":%s}' % (REDIRECT, nested(depth)),
        ):
            reply = client.post("/oauth/register", data=body, content_type="application/json")
            assert reply.status_code == 400, (depth, body[:80], reply.content[:200])
            assert reply.json()["error"] == "invalid_client_metadata"


def test_register_answers_a_list_inside_grant_types_with_400(client):
    body = json.dumps({"redirect_uris": [REDIRECT], "grant_types": [["authorization_code"]]})
    reply = client.post("/oauth/register", data=body, content_type="application/json")
    assert reply.status_code == 400
    assert reply.json()["error"] == "invalid_client_metadata"


# Read by Python's parser, and refused by the database.
UNSTORABLE = ['"\\u0000"', '"\\ud800"', "NaN", "Infinity", "-Infinity"]


@pytest.mark.parametrize("value", UNSTORABLE)
def test_a_value_that_cannot_be_stored_gets_400(client, token, value):
    for body in (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call",'
        '"params":{"name":"list_recaps","arguments":{"state":%s}}}' % value,
        '{"jsonrpc":"2.0","id":%s,"method":"tools/call","params":{"name":"list_recaps"}}' % value,
    ):
        reply = send(client, token, body)
        assert reply.status_code == 400, (body, reply.content[:200])
        assert reply.json()["error"] == {"code": -32700, "message": "Parse error."}
    reply = client.post(
        "/oauth/register",
        data='{"redirect_uris":["%s"],"client_name":%s}' % (REDIRECT, value),
        content_type="application/json",
    )
    assert reply.status_code == 400
    assert reply.json()["error"] == "invalid_client_metadata"


def test_accents_and_emoji_are_read():
    assert read_json(b'{"a": "caf\\u00e9 \\ud83c\\udf4b"}') == {"a": "caf\u00e9 \U0001f34b"}


def test_ordinary_nesting_is_read():
    assert read_json(nested(MAX_DEPTH).encode()) == json.loads(nested(MAX_DEPTH))
    assert read_json(b'{"a": [1, {"b": null}]}') == {"a": [1, {"b": None}]}
