"""Connection reuse & stale-socket resilience for JWT user load on ASGI."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

from django.db.utils import InterfaceError, OperationalError
from django.test import RequestFactory, SimpleTestCase

from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError
from utils.jwt_middleware import (
    _ensure_usable_connection,
    _get_user_or_error_resilient,
    django_jwt_middleware,
)


class JwtMiddlewareStaleConnectionTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_reuses_healthy_connection_via_close_if_unusable_or_obsolete(self):
        request = self.factory.get("/api/v615204/graphql/clients")
        ok = UserOrError()
        fake_conn = MagicMock()
        with (
            patch("utils.jwt_middleware.connections") as mock_connections,
            patch(
                "utils.jwt_middleware.get_user_or_error",
                return_value=ok,
            ) as get_user,
        ):
            mock_connections.all.return_value = [fake_conn]
            result = _get_user_or_error_resilient(request)

        mock_connections.all.assert_called_once_with(initialized_only=True)
        fake_conn.close_if_unusable_or_obsolete.assert_called_once_with()
        fake_conn.close.assert_not_called()
        get_user.assert_called_once_with(request)
        self.assertIs(result, ok)

    def test_falls_back_to_close_if_maintenance_check_raises(self):
        fake_conn = MagicMock()
        fake_conn.close_if_unusable_or_obsolete.side_effect = OperationalError(
            "broken socket"
        )
        with patch("utils.jwt_middleware.connections") as mock_connections:
            mock_connections.all.return_value = [fake_conn]
            _ensure_usable_connection()

        fake_conn.close_if_unusable_or_obsolete.assert_called_once_with()
        fake_conn.close.assert_called_once_with()

    def test_skips_maintenance_inside_atomic_block(self):
        atomic_conn = MagicMock(in_atomic_block=True)
        normal_conn = MagicMock(in_atomic_block=False)
        with patch("utils.jwt_middleware.connections") as mock_connections:
            mock_connections.all.return_value = [atomic_conn, normal_conn]
            _ensure_usable_connection()

        atomic_conn.close_if_unusable_or_obsolete.assert_not_called()
        atomic_conn.close.assert_not_called()
        normal_conn.close_if_unusable_or_obsolete.assert_called_once_with()

    def test_retries_once_after_operational_error(self):
        request = self.factory.get("/api/v615204/graphql/clients")
        ok = UserOrError()
        with (
            patch("utils.jwt_middleware._ensure_usable_connection") as ensure_usable,
            patch(
                "utils.jwt_middleware.get_user_or_error",
                side_effect=[OperationalError("the connection is closed"), ok],
            ) as get_user,
            patch("utils.jwt_middleware.connection") as conn,
        ):
            result = _get_user_or_error_resilient(request)

        ensure_usable.assert_called_once_with()
        self.assertEqual(get_user.call_count, 2)
        conn.close.assert_called_once_with()
        self.assertIs(result, ok)

    def test_retries_once_after_interface_error(self):
        request = self.factory.get("/api/v615204/graphql/clients")
        ok = UserOrError()
        with (
            patch("utils.jwt_middleware._ensure_usable_connection"),
            patch(
                "utils.jwt_middleware.get_user_or_error",
                side_effect=[InterfaceError("connection already closed"), ok],
            ) as get_user,
            patch("utils.jwt_middleware.connection") as conn,
        ):
            result = _get_user_or_error_resilient(request)

        self.assertEqual(get_user.call_count, 2)
        conn.close.assert_called_once_with()
        self.assertIs(result, ok)

    def test_middleware_attaches_user_or_error_sync_and_async(self):
        request = self.factory.get(
            "/api/v615204/graphql/clients",
            HTTP_AUTHORIZATION="JWT test-token",
        )
        ok = UserOrError()

        def get_response(_request):
            return MagicMock(status_code=200)

        middleware = django_jwt_middleware(get_response)
        with patch(
            "utils.jwt_middleware._get_user_or_error_resilient", return_value=ok
        ) as resilient:
            response = middleware(request)

        resilient.assert_called_once_with(request)
        self.assertIs(getattr(request, USER_OR_ERROR_KEY), ok)
        self.assertEqual(response.status_code, 200)

        async_request = self.factory.get(
            "/api/v615204/graphql/clients",
            HTTP_AUTHORIZATION="JWT test-token",
        )

        async def async_get_response(_request):
            return MagicMock(status_code=200)

        async_middleware = django_jwt_middleware(async_get_response)
        with patch(
            "utils.jwt_middleware._get_user_or_error_resilient", return_value=ok
        ) as async_resilient:
            async_response = asyncio.run(async_middleware(async_request))

        async_resilient.assert_called_once_with(async_request)
        self.assertIs(getattr(async_request, USER_OR_ERROR_KEY), ok)
        self.assertEqual(async_response.status_code, 200)

    def test_non_jwt_requests_fast_path_without_thread_hop_or_db(self):
        from gqlauth.core.types_ import GQLAuthErrors

        async def async_get_response(_request):
            return MagicMock(status_code=200)

        async_middleware = django_jwt_middleware(async_get_response)
        for req in (
            self.factory.get("/api/public/media/o/tok/a.jpg"),
            self.factory.post("/mcp", HTTP_AUTHORIZATION="Bearer mcp-oauth-token"),
            self.factory.get("/healthz", HTTP_AUTHORIZATION="JWT   "),
        ):
            with (
                patch("utils.jwt_middleware._get_user_or_error_resilient") as resilient,
                patch("utils.jwt_middleware.run_offthread") as offthread,
                patch("utils.jwt_middleware._release_ephemeral_connections") as release,
            ):
                resp = asyncio.run(async_middleware(req))

            self.assertEqual(resp.status_code, 200)
            resilient.assert_not_called()
            offthread.assert_not_called()
            release.assert_not_called()
            uoe = getattr(req, USER_OR_ERROR_KEY)
            self.assertEqual(uoe.error.message, GQLAuthErrors.MISSING_TOKEN.value)

    def test_does_not_retry_on_pool_timeout(self):
        import psycopg_pool

        request = self.factory.get("/api/v615204/graphql/clients")
        pool_err = OperationalError("couldn't get a connection after 10.00 sec")
        pool_err.__cause__ = psycopg_pool.PoolTimeout(
            "couldn't get a connection after 10.00 sec"
        )
        with (
            patch("utils.jwt_middleware._ensure_usable_connection"),
            patch(
                "utils.jwt_middleware.get_user_or_error",
                side_effect=pool_err,
            ) as get_user,
            patch("utils.jwt_middleware.connection") as conn,
        ):
            with self.assertRaises(OperationalError):
                _get_user_or_error_resilient(request)

        get_user.assert_called_once_with(request)
        conn.close.assert_not_called()

    def test_releases_ephemeral_conn_max_age_zero_after_jwt_load(self):
        request = self.factory.get(
            "/api/v615204/graphql/clients",
            HTTP_AUTHORIZATION="JWT test-token",
        )
        ok = UserOrError()
        ephemeral_conn = MagicMock(
            settings_dict={"CONN_MAX_AGE": 0},
            in_atomic_block=False,
        )
        persistent_conn = MagicMock(
            settings_dict={"CONN_MAX_AGE": 60},
            in_atomic_block=False,
        )
        atomic_conn = MagicMock(
            settings_dict={"CONN_MAX_AGE": 0},
            in_atomic_block=True,
        )

        def get_response(_request):
            return MagicMock(status_code=200)

        middleware = django_jwt_middleware(get_response)
        with (
            patch(
                "utils.jwt_middleware._get_user_or_error_resilient",
                return_value=ok,
            ),
            patch("utils.jwt_middleware.connections") as mock_connections,
        ):
            mock_connections.all.return_value = [
                ephemeral_conn,
                persistent_conn,
                atomic_conn,
            ]
            middleware(request)

        ephemeral_conn.close.assert_called_once_with()
        persistent_conn.close.assert_not_called()
        atomic_conn.close.assert_not_called()

    def test_resilient_asgi_handler_closes_thread_connections_on_cancellation(self):
        from django.core.handlers.asgi import ASGIHandler
        from config.asgi import ResilientASGIHandler

        handler = ResilientASGIHandler()
        closed_threads: list[int] = []

        def record_close():
            import threading

            closed_threads.append(threading.get_ident())

        async def cancelled_super_handle(_self, _scope, _receive, _send):
            raise asyncio.CancelledError()

        scope = {"type": "http", "method": "POST", "path": "/api/v615204/graphql/clients"}
        with (
            patch.object(ASGIHandler, "handle", cancelled_super_handle),
            patch("config.asgi.close_thread_connections", side_effect=record_close),
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(handler(scope, MagicMock(), MagicMock()))

        self.assertEqual(len(closed_threads), 1)


class ConnHealthChecksSettingTests(SimpleTestCase):
    def test_conn_health_checks_and_max_age_live_on_databases_dict(self):
        # Top-level CONN_HEALTH_CHECKS is ignored by Django; only the
        # DATABASES entry enables connection.health_check_enabled.
        from django.conf import settings

        self.assertIs(
            settings.DATABASES["default"].get("CONN_HEALTH_CHECKS"),
            True,
        )
        self.assertGreater(
            settings.DATABASES["default"].get("CONN_MAX_AGE", 0),
            0,
        )
