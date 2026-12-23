"""Server-Sent Events (SSE) streaming endpoint for Ask Spark (Brand Chat).

POST /api/brand-chat/stream
Auth: same JWT header (``Authorization: JWT <token>``) or Django session as
``/api/v615204/graphql/clients``, with the exact same tenant isolation
(:func:`brand_chat.service.resolve_tenant`).

Emits standard SSE frames:
- ``event: status`` — live tool/progress status
- ``event: delta`` — incremental scrubbed markdown text chunks
- ``event: done`` — authoritative grounded ``BrandChatReply`` JSON payload
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.handlers.wsgi import WSGIRequest
from django.db import DatabaseError, connection
from django.http import HttpRequest, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from utils import security_log
from utils.db import close_thread_connections, fresh_db_connection

from . import service

logger = logging.getLogger(__name__)


def _authenticated_user(request: HttpRequest):
    """Resolve authenticated user from gqlauth JWT middleware or Django session."""
    try:
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY, get_user_or_error

        user_or_error = getattr(request, USER_OR_ERROR_KEY, None)
        if user_or_error is None:
            user_or_error = get_user_or_error(request)
        jwt_user = getattr(user_or_error, "user", None) if user_or_error is not None else None
        if (
            jwt_user is not None
            and getattr(jwt_user, "is_authenticated", False)
            and getattr(jwt_user, "is_active", True)
        ):
            return jwt_user
    except Exception:  # noqa: BLE001
        logger.debug("brand_chat stream JWT resolution fallback", exc_info=True)

    req_user = getattr(request, "user", None)
    if (
        req_user is not None
        and getattr(req_user, "is_authenticated", False)
        and getattr(req_user, "is_active", True)
    ):
        return req_user
    return None


def _sse_frame(event_name: str, payload: dict) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {data}\n\n".encode("utf-8")


async def _run_sync(fn, *args, **kwargs):
    """Run sync ORM/setup off Hypercorn's single ``thread_sensitive=True`` thread.

    Falls back to ``thread_sensitive=True`` only on SQLite in-memory tests or
    inside an open atomic test block where a worker thread cannot see the
    caller's connection state.
    """
    if connection.vendor == "sqlite" or connection.in_atomic_block:
        return await sync_to_async(fn, thread_sensitive=True)(*args, **kwargs)
    return await sync_to_async(fresh_db_connection(fn), thread_sensitive=False)(
        *args, **kwargs
    )


def _check_rate_limit(request: HttpRequest, *, user_id: int | None = None):
    """Enforce per-IP / per-user HTTP rate limits via ``utils.abuse.limiter``."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None

    from utils.abuse.identity import client_ip
    from utils.abuse.limiter import hit_many

    if user_id is None:
        ip = client_ip(request)
        per_min = int(getattr(settings, "ABUSE_HTTP_BRAND_CHAT_IP_PER_MINUTE", 60))
        per_hr = int(getattr(settings, "ABUSE_HTTP_BRAND_CHAT_IP_PER_HOUR", 600))
        rules = [
            (f"http:brand_chat:ip{ip}:1m", per_min, 60),
            (f"http:brand_chat:ip{ip}:1h", per_hr, 3600),
        ]
    else:
        per_min = int(getattr(settings, "ABUSE_HTTP_BRAND_CHAT_USER_PER_MINUTE", 20))
        per_hr = int(getattr(settings, "ABUSE_HTTP_BRAND_CHAT_USER_PER_HOUR", 120))
        rules = [
            (f"http:brand_chat:u{user_id}:1m", per_min, 60),
            (f"http:brand_chat:u{user_id}:1h", per_hr, 3600),
        ]
    try:
        return hit_many(rules)
    except DatabaseError:
        logger.warning(
            "brand_chat_stream HTTP rate limiter failed — failing open",
            exc_info=True,
        )
        return None


def _rate_limited_json_response(blocked) -> JsonResponse:
    resp = JsonResponse(
        {
            "ok": False,
            "error": "rate_limited",
            "reason": "Too many requests — slow down and try again shortly.",
        },
        status=429,
    )
    resp["Retry-After"] = str(max(int(blocked.retry_after), 1))
    resp["Cache-Control"] = "no-store"
    return resp


def _check_legal_acceptance_blocked(user_id: int) -> bool:
    """Mirror ``legal.graphql_extension.LegalAcceptanceGate`` for the SSE endpoint."""
    if not getattr(settings, "LEGAL_ACCEPTANCE_ENFORCED", True):
        return False
    try:
        from legal.service import needs_acceptance

        return bool(needs_acceptance(user_id))
    except Exception:  # noqa: BLE001 - fail open, matching LegalAcceptanceGate
        logger.warning(
            "brand_chat_stream legal acceptance check failed — not gating",
            exc_info=True,
        )
        return False


def _resolve_ops_and_tenant(
    request: HttpRequest, user, tenant_id
) -> tuple[bool, object | None]:
    from .admin_ops_tools import is_client_portal_request
    from .help_knowledge import is_ignite_admin_user

    is_portal = is_client_portal_request(request)
    ops_mode = bool(is_ignite_admin_user(user) and not is_portal)
    tenant = service.resolve_tenant(user, tenant_id, allow_admin_default=ops_mode)
    return ops_mode, tenant


def _ask_stream_accepts_cancel_event() -> bool:
    """True when ``service.ask_stream`` (or its mock side_effect) accepts ``cancel_event``."""
    target = getattr(service.ask_stream, "side_effect", None)
    probe = target if callable(target) else service.ask_stream
    try:
        return "cancel_event" in inspect.signature(probe).parameters
    except (TypeError, ValueError):
        return False


@csrf_exempt
@require_POST
async def brand_chat_stream(request: HttpRequest):
    """Stream one Ask Spark turn over Server-Sent Events without blocking ASGI sync threads."""
    ip_blocked = await _run_sync(_check_rate_limit, request)
    if ip_blocked is not None:
        return _rate_limited_json_response(ip_blocked)

    user = await _run_sync(_authenticated_user, request)
    if user is None:
        return JsonResponse(
            {"ok": False, "reason": "Authentication required."}, status=401
        )

    user_id = getattr(user, "pk", None)
    if user_id is not None:
        user_blocked = await _run_sync(_check_rate_limit, request, user_id=int(user_id))
        if user_blocked is not None:
            return _rate_limited_json_response(user_blocked)

        if await _run_sync(_check_legal_acceptance_blocked, int(user_id)):
            from legal import versions
            from legal.graphql_extension import ERROR_CODE, ERROR_MESSAGE

            return JsonResponse(
                {
                    "ok": False,
                    "error": ERROR_CODE,
                    "reason": ERROR_MESSAGE,
                    "version": versions.current_version(),
                },
                status=403,
            )

    try:
        body = json.loads((request.body or b"{}").decode("utf-8"))
        if not isinstance(body, dict):
            body = {}
    except (UnicodeDecodeError, ValueError):
        return JsonResponse({"ok": False, "reason": "Invalid JSON body."}, status=400)

    question = " ".join(str(body.get("question") or "").split())
    if not question:
        return JsonResponse({"ok": False, "reason": "Ask a question first."}, status=400)

    tenant_id = body.get("tenantId") or body.get("tenant_id")
    ops_mode, tenant = await _run_sync(_resolve_ops_and_tenant, request, user, tenant_id)
    if tenant is None:
        return JsonResponse(
            {"ok": False, "reason": "Brand chat is not available for this account."},
            status=403,
        )
    security_log.note_person(user, tenant_id=tenant.id)
    security_log.note(event="assistant.asked")

    conversation_id = body.get("conversationId") or body.get("conversation_id")
    current_path = body.get("currentPath") or body.get("current_path")
    clean_current_path = str(current_path) if current_path else None
    raw_states = body.get("states")
    raw_chains = body.get("chains")
    states = raw_states if isinstance(raw_states, list) else None
    chains = raw_chains if isinstance(raw_chains, list) else None
    raw_period = body.get("reportingPeriod") or body.get("reporting_period")
    raw_start = body.get("startDate") or body.get("start_date")
    raw_end = body.get("endDate") or body.get("end_date")
    reporting_period = str(raw_period).strip() if isinstance(raw_period, str) and raw_period.strip() else None
    start_date = str(raw_start).strip() if isinstance(raw_start, str) and raw_start.strip() else None
    end_date = str(raw_end).strip() if isinstance(raw_end, str) and raw_end.strip() else None

    window_kwargs: dict[str, object] = {}
    if reporting_period:
        window_kwargs["reporting_period"] = reporting_period
    if start_date:
        window_kwargs["start_date"] = start_date
    if end_date:
        window_kwargs["end_date"] = end_date

    scope_kwargs: dict[str, object] = dict(window_kwargs)
    if states:
        scope_kwargs["states"] = states
    if chains:
        scope_kwargs["chains"] = chains

    def _sync_event_stream():
        cancel_event = threading.Event()
        extra_kwargs: dict[str, object] = {}
        if _ask_stream_accepts_cancel_event():
            extra_kwargs["cancel_event"] = cancel_event
        try:
            for event_name, payload in service.ask_stream(
                user,
                tenant,
                question,
                conversation_id,
                current_path=clean_current_path,
                ops_mode=ops_mode,
                **scope_kwargs,
                **extra_kwargs,
            ):
                if cancel_event.is_set():
                    break
                yield _sse_frame(event_name, payload)
        except Exception:  # noqa: BLE001
            logger.exception("brand_chat_stream failed tenant=%s", tenant.id)
            if not cancel_event.is_set():
                yield _sse_frame(
                    "error",
                    {"ok": False, "reason": "Ask Spark couldn't complete this response."},
                )
        finally:
            cancel_event.set()

    async def _async_event_stream():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        cancel_event = threading.Event()
        manage_db = connection.vendor != "sqlite" and not connection.in_atomic_block

        def _enqueue(item: bytes | None) -> None:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                pass

        def _producer() -> None:
            if manage_db:
                close_thread_connections()
            extra_kwargs: dict[str, object] = {}
            if _ask_stream_accepts_cancel_event():
                extra_kwargs["cancel_event"] = cancel_event
            try:
                for event_name, payload in service.ask_stream(
                    user,
                    tenant,
                    question,
                    conversation_id,
                    current_path=clean_current_path,
                    ops_mode=ops_mode,
                    states=states,
                    chains=chains,
                    **window_kwargs,
                    **extra_kwargs,
                ):
                    if cancel_event.is_set():
                        break
                    _enqueue(_sse_frame(event_name, payload))
            except Exception:  # noqa: BLE001
                logger.exception("brand_chat_stream failed tenant=%s", tenant.id)
                if not cancel_event.is_set():
                    _enqueue(
                        _sse_frame(
                            "error",
                            {
                                "ok": False,
                                "reason": "Ask Spark couldn't complete this response.",
                            },
                        )
                    )
            finally:
                if manage_db:
                    close_thread_connections()
                _enqueue(None)

        fut = loop.run_in_executor(None, _producer)
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            cancel_event.set()
            if fut.done():
                try:
                    fut.exception()
                except Exception:  # noqa: BLE001
                    pass

    # Prevent Django's GZipMiddleware from buffering small SSE frames into
    # compressed zlib blocks while keeping standard HTTP/2 response headers.
    request.META.pop("HTTP_ACCEPT_ENCODING", None)
    stream = (
        _sync_event_stream()
        if isinstance(request, WSGIRequest)
        else _async_event_stream()
    )
    response = StreamingHttpResponse(
        stream, content_type="text/event-stream; charset=utf-8"
    )
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"
    return response
