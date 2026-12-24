"""A new copy of the server loads everything before it takes a visitor."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from config.asgi import READY_PATH, application

BASE_DIR = Path(__file__).resolve().parents[2]

# Runs in a fresh process, as a worker does. Every attempt to reach a network
# address is noted, then one query is sent to each GraphQL address.
FRESH_WORKER = r"""
import asyncio, json, sys
from pathlib import Path

network = []
def note(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname"):
        network.append(event)
sys.addaudithook(note)

import config.asgi
from django.conf import settings
from django.db import connection
from django.urls import get_resolver
from recaps import chain_names

def own_modules():
    root, skip = str(settings.BASE_DIR), "site-packages"
    return {
        name for name, module in list(sys.modules.items())
        if (path := getattr(module, "__file__", None) or "").startswith(root)
        and skip not in path
    }

out = {
    "network": list(network),
    "database_opened": connection.connection is not None,
    "loaded": sorted(own_modules()),
    "chain_names_ready": chain_names._compiled.cache_info().currsize == 1,
    "answers": {},
}

async def query(path):
    body, sent = json.dumps({"query": "{ __typename }"}).encode(), []
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    async def receive():
        if messages:
            return messages.pop()
        await asyncio.Event().wait()
    async def send(message):
        sent.append(message)
    await config.asgi.application(
        {
            "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
        },
        receive, send,
    )
    return [sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:]).decode()]

async def main():
    for pattern in get_resolver().url_patterns:
        path = str(pattern.pattern)
        if "/graphql/" in path:
            out["answers"][path] = await query("/" + path)

asyncio.run(main())
out["loaded_by_requests"] = sorted(own_modules() - set(out["loaded"]))
print("RESULT" + json.dumps(out))
"""


def ask(method="GET", path=READY_PATH, host=b"10.8.0.5:8080"):
    """Send one plain-http request, as Cloud Run's start-up check does."""
    sent = []
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        if messages:
            return messages.pop()
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", host)],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 8080),
    }
    asyncio.run(application(scope, receive, send))
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


class FreshWorkerTests(SimpleTestCase):
    worker: ClassVar[dict[str, Any]]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        done = subprocess.run(
            [sys.executable, "-c", FRESH_WORKER],
            cwd=BASE_DIR,
            env={
                **os.environ,
                # Nothing listens here: a copy must start while the database is away.
                "DATABASE_URL": "postgres://nobody:none@127.0.0.1:9/none",
                "ALLOWED_HOSTS": "testserver",
                "DEBUG": "false",
                "MOBILE_APP_ENABLED": "true",
            },
            capture_output=True,
            text=True,
            timeout=300,
        )
        result = [x for x in done.stdout.splitlines() if x.startswith("RESULT")]
        assert result, done.stderr[-3000:]
        cls.worker = json.loads(result[0].removeprefix("RESULT"))

    def test_url_list_and_graphql_schemas_are_loaded_at_start(self):
        for name in ("spark", "client", "ambassador", "mobile"):
            self.assertIn(f"config.schema_{name}", self.worker["loaded"])
        self.assertIn("config.urls", self.worker["loaded"])

    def test_the_chain_names_are_ready_before_the_first_dashboard(self):
        # Half a second of work that several requests of one open did at once.
        self.assertTrue(self.worker["chain_names_ready"])

    def test_loading_needs_no_database_or_network(self):
        self.assertEqual(self.worker["network"], [])
        self.assertFalse(self.worker["database_opened"])

    def test_first_queries_find_everything_loaded(self):
        answers = self.worker["answers"]
        self.assertGreaterEqual(len(answers), 4)
        for path, (status, body) in answers.items():
            self.assertEqual(status, 200, path)
            self.assertIn("__typename", body, path)
        self.assertEqual(self.worker["loaded_by_requests"], [])


class ReadyAddressTests(SimpleTestCase):
    @override_settings(
        ALLOWED_HOSTS=["api.example.test"], SECURE_SSL_REDIRECT=True, DEBUG=False
    )
    def test_answers_any_host_name_over_plain_http(self):
        self.assertEqual(ask(), (200, b"ok"))

    def test_does_not_touch_django_or_the_database(self):
        with patch(
            "django.core.handlers.asgi.ASGIHandler.handle",
            side_effect=AssertionError("must be answered before Django"),
        ):
            self.assertEqual(ask(), (200, b"ok"))

    def test_only_that_address_is_answered_early(self):
        self.assertEqual(ask(path=READY_PATH + "/x", host=b"testserver")[0], 404)
        self.assertEqual(ask(method="POST", host=b"testserver")[0], 404)


class DeploySettingTests(SimpleTestCase):
    def test_cloud_run_waits_for_the_ready_address(self):
        text = (BASE_DIR / ".github/workflows/deploy-cloud-run.yml").read_text()
        flags = re.findall(r"^\s+--startup-probe=(\S+) \\$", text, flags=re.M)
        self.assertEqual(len(flags), 1)
        probe = dict(pair.split("=", 1) for pair in flags[0].split(","))
        self.assertEqual(probe.pop("httpGet.path"), READY_PATH)
        period, timeout, tries = (
            int(probe.pop(key))
            for key in ("periodSeconds", "timeoutSeconds", "failureThreshold")
        )
        self.assertEqual(probe, {})
        # Cloud Run refuses a longer timeout than period, or over 600 seconds.
        self.assertLessEqual(timeout, period)
        self.assertGreaterEqual(period * tries, 240)
        self.assertLessEqual(period * tries, 600)
