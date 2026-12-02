"""
ASGI config for config project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/
"""

import asyncio
import os

import django
from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIHandler

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup(set_prefix=False)

from utils.db import close_thread_connections  # noqa: E402


class ResilientASGIHandler(ASGIHandler):
    """Ensure aborted HTTP/2 streams release per-request thread DB connections."""

    async def handle(self, scope, receive, send):
        try:
            return await super().handle(scope, receive, send)
        except BaseException:
            await asyncio.shield(sync_to_async(close_thread_connections)())
            raise


application = ResilientASGIHandler()
