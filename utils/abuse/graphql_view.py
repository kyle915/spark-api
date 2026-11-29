"""Strawberry ``AsyncGraphQLView`` subclass supporting Relay APQ & ``doc_id``.

Strawberry 0.284's stock ``AsyncBaseHTTPView``:
1. Drops top-level ``doc_id`` / ``documentId`` keys when building
   ``GraphQLRequestData``.
2. Treats GET requests without ``?query=`` as GraphiQL IDE requests (404 when
   ``DEBUG=False``, HTML when ``DEBUG=True``).

``SparkGraphQLView`` preserves ``doc_id`` / ``documentId`` into
``extensions["documentId"]`` (without overwriting ``extensions["persistedQuery"]``)
and disables GraphiQL rendering whenever ``extensions``, ``doc_id``, or
``documentId`` query params are present.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from strawberry.django.views import AsyncGraphQLView

_IN_QUERY_PARAMS: ContextVar[bool] = ContextVar("_in_query_params", default=False)


def _inject_doc_id_item(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    if "doc_id" not in item and "documentId" not in item:
        return item

    raw_doc = item.get("documentId")
    if raw_doc is None:
        raw_doc = item.get("doc_id")
    if not isinstance(raw_doc, str) or not raw_doc.strip():
        return item

    ext = item.get("extensions")
    if ext is None:
        new_ext: dict[str, Any] = {"documentId": raw_doc.strip()}
    elif isinstance(ext, dict):
        new_ext = dict(ext)
        new_ext.setdefault("documentId", raw_doc.strip())
    else:
        return item

    out = dict(item)
    out["extensions"] = new_ext
    return out


def _inject_doc_id(data: Any) -> Any:
    if isinstance(data, list):
        return [_inject_doc_id_item(entry) for entry in data]
    return _inject_doc_id_item(data)


class SparkGraphQLView(AsyncGraphQLView):
    """GraphQL view preserving APQ GET requests and top-level ``doc_id``."""

    def should_render_graphql_ide(self, request) -> bool:
        qp = getattr(request, "query_params", None) or {}
        if (
            qp.get("extensions") is not None
            or qp.get("doc_id") is not None
            or qp.get("documentId") is not None
        ):
            return False
        return super().should_render_graphql_ide(request)

    def parse_query_params(self, params) -> dict[str, Any]:
        token = _IN_QUERY_PARAMS.set(True)
        try:
            parsed = super().parse_query_params(params)
        finally:
            _IN_QUERY_PARAMS.reset(token)
        return _inject_doc_id(parsed)

    def decode_json(self, data: str | bytes) -> object:
        decoded = super().decode_json(data)
        if _IN_QUERY_PARAMS.get():
            return decoded
        return _inject_doc_id(decoded)
