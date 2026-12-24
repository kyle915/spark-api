"""
ASGI config for config project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/

Importing this module loads everything the first request needs: the URL list
and, with it, every view and the GraphQL schemas. Hypercorn starts to listen
only after a worker has imported it, so a new copy of the server takes no
visitor before it can answer. Loading makes no database or network call.
"""

import asyncio
import gc
import os

import django
from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIHandler

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup(set_prefix=False)

from django.urls import get_resolver  # noqa: E402

from utils.db import close_thread_connections  # noqa: E402

# Cloud Run's start-up check calls this address (see deploy-cloud-run.yml).
READY_PATH = "/internal/ready"


def load_first_request_code() -> None:
    """Import the URL list, build its lookup table and prepare the names of
    the known store chains before the first request.

    What is made here lives as long as the worker, so the garbage collector
    leaves it alone: scanning it is about a tenth of the load time, and later
    a pause for whoever is being served.
    """
    gc.disable()
    try:
        _ = get_resolver().reverse_dict
        from recaps.chain_names import prepare

        prepare()
        gc.freeze()
    finally:
        gc.enable()


class ResilientASGIHandler(ASGIHandler):
    """Ensure aborted HTTP/2 streams release per-request thread DB connections."""

    async def __call__(self, scope, receive, send):
        # Answered ahead of Django: the check comes over plain http with an
        # internal host name, which the host and https rules could refuse.
        if (
            scope["type"] == "http"
            and scope["path"] == READY_PATH
            and scope["method"] == "GET"
        ):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/plain"),
                        (b"content-length", b"2"),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b"ok"})
            return
        await super().__call__(scope, receive, send)

    async def handle(self, scope, receive, send):
        try:
            return await super().handle(scope, receive, send)
        except BaseException:
            await asyncio.shield(sync_to_async(close_thread_connections)())
            raise


load_first_request_code()
application = ResilientASGIHandler()
