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

import json
import logging

from django.http import HttpRequest, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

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
        if jwt_user is not None and getattr(jwt_user, "is_authenticated", False):
            return jwt_user
    except Exception:  # noqa: BLE001
        logger.debug("brand_chat stream JWT resolution fallback", exc_info=True)

    req_user = getattr(request, "user", None)
    if req_user is not None and getattr(req_user, "is_authenticated", False):
        return req_user
    return None


def _sse_frame(event_name: str, payload: dict) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {data}\n\n".encode("utf-8")


@csrf_exempt
@require_POST
def brand_chat_stream(request: HttpRequest):
    """Stream one Ask Spark turn over Server-Sent Events."""
    user = _authenticated_user(request)
    if user is None:
        return JsonResponse(
            {"ok": False, "reason": "Authentication required."}, status=401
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

    from .admin_ops_tools import is_client_portal_request
    from .help_knowledge import is_ignite_admin_user

    is_portal = is_client_portal_request(request)
    ops_mode = bool(is_ignite_admin_user(user) and not is_portal)

    tenant_id = body.get("tenantId") or body.get("tenant_id")
    tenant = service.resolve_tenant(user, tenant_id, allow_admin_default=ops_mode)
    if tenant is None:
        return JsonResponse(
            {"ok": False, "reason": "Brand chat is not available for this account."},
            status=403,
        )

    conversation_id = body.get("conversationId") or body.get("conversation_id")
    current_path = body.get("currentPath") or body.get("current_path")

    def event_stream():
        try:
            for event_name, payload in service.ask_stream(
                user,
                tenant,
                question,
                conversation_id,
                current_path=str(current_path) if current_path else None,
                ops_mode=ops_mode,
            ):
                yield _sse_frame(event_name, payload)
        except Exception:  # noqa: BLE001
            logger.exception("brand_chat_stream failed tenant=%s", tenant.id)
            yield _sse_frame(
                "error",
                {"ok": False, "reason": "Ask Spark couldn't complete this response."},
            )

    # Prevent Django's GZipMiddleware from buffering small SSE frames into
    # compressed zlib blocks while keeping standard HTTP/2 response headers.
    request.META.pop("HTTP_ACCEPT_ENCODING", None)
    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"
    return response
