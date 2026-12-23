"""Activity log lines for everything that is not GraphQL: exports, shared links,
file links, check-in pages, the connector and scheduled jobs.

One line per request, written when it ends. It names the route
(``api/public/report/<str:token>``), never the address that was opened: that
holds the link itself. Record changes made during the request follow it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from asgiref.sync import iscoroutinefunction
from django.core.exceptions import SuspiciousOperation
from django.http import HttpRequest
from django.urls import resolve
from django.utils.decorators import sync_and_async_middleware

from utils import security_log, security_log_records
from utils.log_cleanup import link_ref

_PREFIXES = ("/api/", "/oauth/", "/mcp", "/internal/")
_JOBS = ("internal/cron/", "api/tasks/")
_FILES = ("api/public/media/", "api/public/img/")
_EXPORTS = ("api/exports/",)

# Pages opened with a shared link (api/public/<name>/...).
_SHARED = {
    "approval", "calendar", "case-drop", "client-live", "invoice", "photo-album", "pitch",
    "program", "recap", "report", "store-dossier", "workspace-share",
}  # fmt: skip
_LINK_ARGUMENTS = ("token", "release_token", "code", "link_id")

_REFUSED = {
    400: "bad_link",
    401: "sign_in_needed",
    403: "not_allowed",
    404: "not_found",
    410: "expired",
    429: "too_many",
}


def _is_graphql(path: str) -> bool:
    return path.startswith("/api/") and "/graphql/" in path


def _match(request: HttpRequest):
    """The route of a request, also when it was refused before it was looked up."""
    found = getattr(request, "resolver_match", None)
    if found is not None:
        return found
    try:
        return resolve(request.path_info)
    except Exception:  # noqa: BLE001 - no such page
        return None


def _link(request: HttpRequest, match) -> str | None:
    kwargs = getattr(match, "kwargs", None) or {}
    for name in _LINK_ARGUMENTS:
        if kwargs.get(name):
            return link_ref(kwargs[name]) if name == "code" else security_log.ref(kwargs[name])
    try:
        return security_log.ref(request.GET.get("token"))
    except SuspiciousOperation:
        # Django does not read an address with too many values. The page may
        # still have answered, so the line is written without the link.
        return None


def _name(route: str, method: str) -> dict:
    """The event, and what kind of thing was opened."""
    if route.startswith(_JOBS):
        for prefix in _JOBS:
            route = route.removeprefix(prefix)
        return {"event": "job.ran", "job": route.strip("/")}
    if route.startswith(_FILES):
        return {"event": "download.file"}
    if route.startswith(_EXPORTS):
        return {"event": "download.export", "kind": route.rsplit(".", 1)[-1]}
    if route.startswith("api/public/"):
        parts = route.split("/")
        source = parts[2] if len(parts) > 2 else ""
        if source in _SHARED and method in ("GET", "HEAD"):
            last = parts[-1]
            kind = "pdf" if last == "pdf" else "ics" if last.endswith(".ics") else "page"
            return {"event": "download.link", "source": source, "kind": kind}
        return {"event": "http.request", "source": source}
    return {"event": "http.request"}


def _size(response) -> int | None:
    if response is None or getattr(response, "streaming", True):
        return None
    return len(response.content)


def _finish(request: HttpRequest, response) -> None:
    context = security_log.current()
    if context is not None:
        _line(request, response, context)
        security_log_records.flush(context)


@security_log.quiet
def _line(request: HttpRequest, response, context: dict) -> None:
    path = request.path_info
    status = getattr(response, "status_code", 499)  # 499: the visitor left
    if path.startswith(_PREFIXES):
        ms = round((time.perf_counter() - context["started"]) * 1000)
        if _is_graphql(path):
            if not context.get("graphql") and status >= 400:
                # Turned away before the schema saw it.
                security_log.emit(
                    "graphql.refused", severity="WARNING", place=True, result="refused",
                    reason=_REFUSED.get(status, "not_valid"), status=status, ms=ms,
                    **(security_log.signed_in_person() or {}),
                )  # fmt: skip
        else:
            _page(request, response, context, status, ms)


def _page(request: HttpRequest, response, context: dict, status: int, ms: int) -> None:
    match = _match(request)
    route = getattr(match, "route", "") or ""
    method = (request.method or "").upper()
    facts: dict[str, Any] = {
        **_name(route, method),
        **(security_log.signed_in_person() or {}),
        **context["facts"],
        "route": route or "unknown",
        "method": method,
        "status": status,
        "ms": ms,
        "link_ref": _link(request, match),
    }
    facts.setdefault("tenant_id", security_log.one_brand(context))
    event = facts.pop("event")
    refused = (
        status in (401, 403, 429)
        or (status in (404, 410) and (facts["link_ref"] is not None or not route))
        or (status == 400 and event in ("download.link", "download.file"))
    )
    if refused or (event == "job.ran" and status == 503):
        facts.pop("result", None)
        security_log.emit(
            "job.refused" if event == "job.ran" else "http.refused",
            severity="WARNING", place=True, result="refused",
            reason=facts.pop("reason", None) or _REFUSED.get(status, "off"), **facts,
        )  # fmt: skip
        return
    if event.startswith("download."):
        facts.setdefault("bytes", _size(response))
    facts.setdefault("result", "ok" if status < 400 else "failed")
    security_log.emit(event, place=event.startswith("download."), **facts)


@sync_and_async_middleware
def security_log_middleware(get_response: Callable):
    if iscoroutinefunction(get_response):

        async def middleware(request: HttpRequest):
            token = security_log.begin(request)
            response = None
            try:
                response = await get_response(request)
                return response
            finally:
                _finish(request, response)
                # A streamed answer is still being written in this same task.
                if not getattr(response, "streaming", False):
                    security_log.end(token)

    else:

        def middleware(request: HttpRequest):  # type: ignore[misc]
            token = security_log.begin(request)
            response = None
            try:
                response = get_response(request)
                return response
            finally:
                _finish(request, response)
                security_log.end(token)

    return middleware
