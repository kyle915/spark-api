"""JWT middleware that preserves CONN_MAX_AGE pooling while surviving stale DB sockets.

gqlauth's ``django_jwt_middleware`` loads the user via ``sync_to_async`` on
asgiref's shared thread-sensitive executor. That thread keeps a Django DB
connection across requests, but ``request_started`` (which resets
``CONN_HEALTH_CHECKS`` / ``health_check_done`` and enforces ``CONN_MAX_AGE``)
only fires on the ASGI request thread — so a Cloud SQL / proxy idle drop used
to leave a dead connection on the sync thread.

Previously this middleware called ``close_thread_connections()`` unconditionally
on every request, which prevented 500s but completely defeated
``DATABASES['default']['CONN_MAX_AGE']`` by forcing a fresh TCP + TLS + auth
handshake on every GraphQL call.

Now that ``DATABASES['default']['CONN_HEALTH_CHECKS'] = True`` is configured
properly on the database dict, calling ``close_if_unusable_or_obsolete()`` on
initialized connections for the current thread mirrors Django's request-boundary
maintenance:
  - resets ``health_check_done = False`` so Django runs its lightweight health
    check before the first query on the request (and skips it for the rest of
    the request);
  - closes connections that exceeded ``CONN_MAX_AGE``, drifted out of
    autocommit, or recorded unrecoverable errors;
  - keeps healthy, non-expired connections open for reuse across requests;
  - still retries once after force-closing on ``OperationalError`` /
    ``InterfaceError`` in case the socket drops mid-query.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from django.core.exceptions import ObjectDoesNotExist
from django.db import connection, connections
from django.db.utils import InterfaceError, OperationalError
from django.http import HttpRequest
from django.utils.decorators import sync_and_async_middleware
from gqlauth.core.constants import JWT_PREFIX
from gqlauth.core.middlewares import (
    USER_OR_ERROR_KEY,
    UserOrError,
    anon_user,
    get_user_or_error,
)
from gqlauth.core.types_ import GQLAuthError, GQLAuthErrors
from gqlauth.core.utils import app_settings
from gqlauth.settings_type import token_finder as default_token_finder
from utils.ambassador_sign_in import AmbassadorSignInOff, sign_in_refused
from utils.db import run_offthread

logger = logging.getLogger(__name__)


def _has_jwt_token(request: HttpRequest) -> bool:
    """Return True iff the request carries a token the configured JWT finder accepts.

    Pure in-memory check so non-JWT requests (public endpoints, media redirects,
    OAuth/Bearer MCP calls, health checks, cron jobs) stay completely on the
    ASGI event loop without touching any worker thread or DB connection.
    """
    finder = getattr(app_settings, "JWT_TOKEN_FINDER", default_token_finder)
    if finder is default_token_finder:
        meta = getattr(request, "META", None) or {}
        auth = meta.get("HTTP_AUTHORIZATION") or ""
        if not auth:
            headers = getattr(request, "headers", None)
            if headers is not None:
                auth = (
                    headers.get("authorization")
                    or headers.get("Authorization")
                    or ""
                )
        return bool(
            auth
            and auth.startswith(JWT_PREFIX)
            and auth[len(JWT_PREFIX) :].strip(" ")
        )
    return bool(finder(request))


def _attach_missing_token(request: HttpRequest) -> None:
    if not hasattr(request, USER_OR_ERROR_KEY):
        setattr(
            request,
            USER_OR_ERROR_KEY,
            UserOrError(
                user=anon_user,
                error=GQLAuthError(code=GQLAuthErrors.MISSING_TOKEN),
            ),
        )


def _ensure_usable_connection() -> None:
    """Run Django's request-boundary connection maintenance on this thread.

    Reuses healthy pooled connections within ``CONN_MAX_AGE`` while ensuring
    ``CONN_HEALTH_CHECKS`` runs once per request on the asgiref sync thread.
    Never closes a connection inside an active atomic block (e.g. Django's
    ``TestCase`` transaction wrapper, where autocommit is intentionally False).
    """
    for conn in connections.all(initialized_only=True):
        if getattr(conn, "in_atomic_block", False) is True:
            continue
        try:
            conn.close_if_unusable_or_obsolete()
        except Exception:
            try:
                conn.close()
            except Exception:
                logger.debug(
                    "Failed force-closing stale DB connection in JWT middleware",
                    exc_info=True,
                )


def _is_pool_timeout(exc: BaseException) -> bool:
    """Return True when ``exc`` is an in-process connection pool checkout timeout.

    Retrying immediately on ``PoolTimeout`` only doubles request tail latency
    without freeing any checked-out connection.
    """
    for candidate in (exc, getattr(exc, "__cause__", None), getattr(exc, "__context__", None)):
        if candidate is None:
            continue
        if type(candidate).__name__ == "PoolTimeout":
            return True
        if "couldn't get a connection after" in str(candidate):
            return True
    return False


def _release_ephemeral_connections() -> None:
    """Close non-persistent (``CONN_MAX_AGE == 0``) connections at request end.

    Called once in the middleware's ``finally:`` block after ``get_response``
    completes rather than immediately after JWT user lookup, so downstream
    GraphQL resolvers on the same thread reuse the already-open socket instead
    of paying a second TCP/TLS/Postgres handshake mid-request. When
    ``CONN_MAX_AGE > 0`` (or inside an atomic block), this is a no-op so
    persistent connections remain open for reuse.
    """
    for conn in connections.all(initialized_only=True):
        try:
            if (
                conn.settings_dict.get("CONN_MAX_AGE", 0) == 0
                and not conn.in_atomic_block
            ):
                conn.close()
        except Exception:
            logger.debug(
                "Failed closing DB connection after JWT middleware",
                exc_info=True,
            )


def _enforce_active_user(user_or_error: UserOrError) -> UserOrError:
    """Reject deactivated accounts, and people who are only ambassadors while
    their sign-in is off, even if their 24h JWT has not expired yet."""
    user = getattr(user_or_error, "user", None)
    if (
        user is not None
        and getattr(user, "is_authenticated", False)
        and not getattr(user, "is_active", True)
    ):
        return UserOrError(
            user=anon_user,
            error=GQLAuthError(code=GQLAuthErrors.INVALID_TOKEN),
        )
    if sign_in_refused(user):
        # The token is good, so say why. Signed out, not blocked: the public
        # pages in the same browser keep working.
        return UserOrError(user=anon_user, error=AmbassadorSignInOff())
    return user_or_error


def _get_user_or_error_resilient(request: HttpRequest) -> UserOrError:
    _ensure_usable_connection()
    try:
        return _enforce_active_user(get_user_or_error(request))
    except ObjectDoesNotExist:
        return UserOrError(
            user=anon_user,
            error=GQLAuthError(code=GQLAuthErrors.INVALID_TOKEN),
        )
    except (OperationalError, InterfaceError) as exc:
        if _is_pool_timeout(exc):
            raise
        # Connection died between the health check and the query (race with proxy).
        # Close and retry once.
        connection.close()
        try:
            return _enforce_active_user(get_user_or_error(request))
        except ObjectDoesNotExist:
            return UserOrError(
                user=anon_user,
                error=GQLAuthError(code=GQLAuthErrors.INVALID_TOKEN),
            )


@sync_and_async_middleware
def django_jwt_middleware(get_response: Callable):
    """Drop-in replacement for ``gqlauth.core.middlewares.django_jwt_middleware``."""

    def logic(request: HttpRequest) -> None:
        if not hasattr(request, USER_OR_ERROR_KEY):
            user_or_error = _get_user_or_error_resilient(request)
            setattr(request, USER_OR_ERROR_KEY, user_or_error)

    if asyncio.iscoroutinefunction(get_response):

        async def middleware(request: HttpRequest):
            if not _has_jwt_token(request):
                _attach_missing_token(request)
                return await get_response(request)

            await run_offthread(logic, request)
            try:
                return await get_response(request)
            finally:
                await run_offthread(_release_ephemeral_connections)

    else:

        def middleware(request: HttpRequest):  # type: ignore[misc]
            if not _has_jwt_token(request):
                _attach_missing_token(request)
                return get_response(request)
            try:
                logic(request)
                return get_response(request)
            finally:
                _release_ephemeral_connections()

    return middleware
