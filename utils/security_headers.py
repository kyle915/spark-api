"""ASGI-compatible security response headers middleware.

Applies ``Permissions-Policy`` and ``Content-Security-Policy`` using
``response.headers.setdefault(...)`` when ``SECURITY_HEADERS_ENABLED`` is
enabled (default ``not settings.DEBUG``), so stricter view-specific headers
(such as ``spark_mcp/oauth.py``) are preserved untouched.
"""

from __future__ import annotations

from collections.abc import Callable

from asgiref.sync import iscoroutinefunction
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.utils.decorators import sync_and_async_middleware

DEFAULT_PERMISSIONS_POLICY = (
    "camera=(self), microphone=(self), geolocation=(self), payment=(), usb=()"
)

DEFAULT_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; "
    "font-src 'self' data:; "
    "form-action 'self'; "
    "frame-ancestors 'self'; "
    "object-src 'none'; "
    "base-uri 'none'"
)


def _apply_headers(response: HttpResponse) -> HttpResponse:
    enabled = getattr(settings, "SECURITY_HEADERS_ENABLED", not settings.DEBUG)
    if not enabled:
        return response

    permissions_policy = getattr(
        settings, "PERMISSIONS_POLICY", DEFAULT_PERMISSIONS_POLICY
    )
    if permissions_policy:
        response.headers.setdefault("Permissions-Policy", permissions_policy)

    csp = getattr(
        settings, "CONTENT_SECURITY_POLICY", DEFAULT_CONTENT_SECURITY_POLICY
    )
    if csp:
        response.headers.setdefault("Content-Security-Policy", csp)

    return response


@sync_and_async_middleware
def security_headers_middleware(get_response: Callable):
    """Attach default ``Permissions-Policy`` and ``Content-Security-Policy`` headers."""

    if iscoroutinefunction(get_response):

        async def middleware(request: HttpRequest):
            response = await get_response(request)
            return _apply_headers(response)

    else:

        def middleware(request: HttpRequest):  # type: ignore[misc]
            response = get_response(request)
            return _apply_headers(response)

    return middleware
