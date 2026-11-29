"""Relay / Apollo Automatic Persisted Queries (APQ) extension & store.

Hydrates ``execution_context.query`` on ``on_operation`` from a bounded
thread-safe in-process LRU cache backed by Postgres (:class:`PersistedQuery`),
verifies SHA-256 hashes on registration, defers persisting until after GraphQL
parsing & validation succeed, and enforces ``GRAPHQL_REQUIRE_PERSISTED_QUERIES``
when enabled.

Must be registered at **index 0** of ``Schema(..., extensions=[...])`` so that
``BlockIntrospectionForAnonymous``, ``LegalAcceptanceGate``, and
``GuardrailsExtension`` always inspect the hydrated query string and AST.
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import logging
import re
import threading

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import DatabaseError, IntegrityError
from django.db.models import Q
from graphql import GraphQLError
from strawberry.extensions import SchemaExtension

from .audit import arecord_audit
from .models import AuditLogEntry, PersistedQuery

logger = logging.getLogger("spark.abuse")

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_CACHE_LOCK = threading.RLock()
_QUERY_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()


def clear_persisted_query_cache() -> None:
    """Clear the in-process persisted-query LRU cache (for tests)."""
    with _CACHE_LOCK:
        _QUERY_CACHE.clear()


def _cache_limit() -> int:
    try:
        val = int(getattr(settings, "GRAPHQL_PERSISTED_QUERY_CACHE_SIZE", 2048))
    except (TypeError, ValueError):
        val = 2048
    return max(1, val)


def _cache_get(key: tuple[str, str]) -> str | None:
    with _CACHE_LOCK:
        val = _QUERY_CACHE.get(key)
        if val is not None:
            _QUERY_CACHE.move_to_end(key)
        return val


def _cache_set(sha256_hash: str, query: str, *, doc_id: str | None = None) -> None:
    limit = _cache_limit()
    with _CACHE_LOCK:
        keys = [("sha256", sha256_hash)]
        if doc_id:
            keys.append(("doc_id", doc_id))
        for key in keys:
            _QUERY_CACHE[key] = query
            _QUERY_CACHE.move_to_end(key)
        while len(_QUERY_CACHE) > limit:
            _QUERY_CACHE.popitem(last=False)


def lookup_persisted_query(
    *, sha256_hash: str | None = None, doc_id: str | None = None
) -> str | None:
    """Resolve a persisted query from LRU -> Postgres, failing open on DB errors."""
    if sha256_hash:
        hit = _cache_get(("sha256", sha256_hash))
        if hit is not None:
            return hit
    if doc_id:
        hit = _cache_get(("doc_id", doc_id))
        if hit is not None:
            return hit
        doc_lower = doc_id.lower()
        if _HEX64_RE.match(doc_lower):
            hit = _cache_get(("sha256", doc_lower))
            if hit is not None:
                return hit

    q_filter = Q()
    if sha256_hash:
        q_filter |= Q(sha256_hash=sha256_hash)
    if doc_id:
        q_filter |= Q(doc_id=doc_id)
        doc_lower = doc_id.lower()
        if _HEX64_RE.match(doc_lower):
            q_filter |= Q(sha256_hash=doc_lower)
    if not q_filter:
        return None

    try:
        row = (
            PersistedQuery.objects.filter(q_filter)
            .values("sha256_hash", "doc_id", "query")
            .first()
        )
    except DatabaseError:
        logger.warning("persisted query DB lookup failed", exc_info=True)
        return None

    if row is None:
        return None

    _cache_set(row["sha256_hash"], row["query"], doc_id=row["doc_id"])
    return row["query"]


def save_persisted_query(
    *,
    sha256_hash: str,
    query: str,
    doc_id: str | None = None,
    operation_name: str = "",
) -> None:
    """Populate the LRU cache and persist the validated query in Postgres."""
    _cache_set(sha256_hash, query, doc_id=doc_id)
    try:
        PersistedQuery.objects.get_or_create(
            sha256_hash=sha256_hash,
            defaults={
                "doc_id": doc_id,
                "operation_name": (operation_name or "")[:120],
                "query": query,
            },
        )
    except (IntegrityError, DatabaseError):
        logger.warning(
            "persisted query DB save failed for %s", sha256_hash[:12], exc_info=True
        )


def _extract_request(ctx):
    context = ctx.context
    if isinstance(context, dict):
        return context.get("request")
    return getattr(context, "request", None)


class PersistedQueryExtension(SchemaExtension):
    """Apollo / Relay APQ + ``doc_id`` / ``documentId`` hydration & validation."""

    async def on_operation(self):
        ctx = self.execution_context
        self._pending_persist: tuple[str, str, str | None] | None = None

        ext = (
            ctx.operation_extensions
            if isinstance(ctx.operation_extensions, dict)
            else {}
        )
        raw_pq = ext.get("persistedQuery")
        if raw_pq is not None and not isinstance(raw_pq, dict):
            raise GraphQLError(
                "PersistedQueryNotSupported",
                extensions={"code": "PERSISTED_QUERY_NOT_SUPPORTED"},
            )
        if isinstance(raw_pq, dict) and raw_pq.get("version") not in (None, 1):
            raise GraphQLError(
                "PersistedQueryNotSupported",
                extensions={"code": "PERSISTED_QUERY_NOT_SUPPORTED"},
            )

        raw_sha = raw_pq.get("sha256Hash") if isinstance(raw_pq, dict) else None
        sha256_hash = (
            raw_sha.strip().lower()
            if isinstance(raw_sha, str) and raw_sha.strip()
            else None
        )
        raw_doc = (
            ext.get("documentId")
            if ext.get("documentId") is not None
            else ext.get("doc_id")
        )
        doc_id = (
            raw_doc.strip()
            if isinstance(raw_doc, str) and raw_doc.strip()
            else None
        )
        has_pq_marker = (
            raw_pq is not None or "documentId" in ext or "doc_id" in ext
        )

        raw_query = ctx.query or ""
        has_query = bool(raw_query.strip())
        request = _extract_request(ctx)
        user = getattr(request, "user", None)
        require_pq = bool(
            getattr(settings, "GRAPHQL_REQUIRE_PERSISTED_QUERIES", False)
        )

        if not has_query:
            if not has_pq_marker:
                # Plain empty payload: let Strawberry's MissingQueryError (400) handle it.
                yield
                return

            valid_sha = (
                sha256_hash
                if (sha256_hash and _HEX64_RE.match(sha256_hash))
                else None
            )
            if valid_sha is None and doc_id is None:
                raise GraphQLError(
                    "PersistedQueryNotFound",
                    extensions={"code": "PERSISTED_QUERY_NOT_FOUND"},
                )

            found = await sync_to_async(
                lookup_persisted_query, thread_sensitive=True
            )(sha256_hash=valid_sha, doc_id=doc_id)
            if found is None:
                logger.info(
                    "APQ miss sha256=%s doc_id=%s",
                    valid_sha or "",
                    doc_id or "",
                )
                raise GraphQLError(
                    "PersistedQueryNotFound",
                    extensions={"code": "PERSISTED_QUERY_NOT_FOUND"},
                )
            ctx.query = found
            yield
            return

        # Raw query was sent.
        if sha256_hash is not None:
            actual = hashlib.sha256(raw_query.encode("utf-8")).hexdigest()
            if not _HEX64_RE.match(sha256_hash) or actual != sha256_hash:
                await arecord_audit(
                    AuditLogEntry.KIND_PERSISTED_QUERY,
                    (ctx.operation_name or "apq_register")[:120],
                    user=user,
                    request=request,
                    success=False,
                    detail="persisted_query_hash_mismatch",
                    params={"sha256": sha256_hash[:64]},
                )
                raise GraphQLError(
                    "provided sha does not match query",
                    extensions={"code": "PERSISTED_QUERY_HASH_MISMATCH"},
                )
            if require_pq:
                existing = await sync_to_async(
                    lookup_persisted_query, thread_sensitive=True
                )(sha256_hash=sha256_hash)
                if existing is None:
                    await arecord_audit(
                        AuditLogEntry.KIND_PERSISTED_QUERY,
                        (ctx.operation_name or "apq_register")[:120],
                        user=user,
                        request=request,
                        success=False,
                        detail="persisted_query_required",
                    )
                    raise GraphQLError(
                        "Persisted query required.",
                        extensions={"code": "PERSISTED_QUERY_REQUIRED"},
                    )
            else:
                self._pending_persist = (sha256_hash, raw_query, None)
        elif doc_id is not None:
            doc_lower = doc_id.lower()
            if _HEX64_RE.match(doc_lower):
                actual = hashlib.sha256(raw_query.encode("utf-8")).hexdigest()
                if actual != doc_lower:
                    await arecord_audit(
                        AuditLogEntry.KIND_PERSISTED_QUERY,
                        (ctx.operation_name or "apq_register")[:120],
                        user=user,
                        request=request,
                        success=False,
                        detail="persisted_query_hash_mismatch",
                        params={"doc_id": doc_id[:64]},
                    )
                    raise GraphQLError(
                        "provided sha does not match query",
                        extensions={"code": "PERSISTED_QUERY_HASH_MISMATCH"},
                    )
                if require_pq:
                    existing = await sync_to_async(
                        lookup_persisted_query, thread_sensitive=True
                    )(sha256_hash=doc_lower)
                    if existing is None:
                        await arecord_audit(
                            AuditLogEntry.KIND_PERSISTED_QUERY,
                            (ctx.operation_name or "apq_register")[:120],
                            user=user,
                            request=request,
                            success=False,
                            detail="persisted_query_required",
                        )
                        raise GraphQLError(
                            "Persisted query required.",
                            extensions={"code": "PERSISTED_QUERY_REQUIRED"},
                        )
                else:
                    self._pending_persist = (doc_lower, raw_query, None)
            elif require_pq:
                existing = await sync_to_async(
                    lookup_persisted_query, thread_sensitive=True
                )(doc_id=doc_id)
                if existing is None or existing != raw_query:
                    await arecord_audit(
                        AuditLogEntry.KIND_PERSISTED_QUERY,
                        (ctx.operation_name or "raw_query")[:120],
                        user=user,
                        request=request,
                        success=False,
                        detail="persisted_query_required",
                    )
                    raise GraphQLError(
                        "Persisted query required.",
                        extensions={"code": "PERSISTED_QUERY_REQUIRED"},
                    )
        else:
            if require_pq:
                await arecord_audit(
                    AuditLogEntry.KIND_PERSISTED_QUERY,
                    (ctx.operation_name or "raw_query")[:120],
                    user=user,
                    request=request,
                    success=False,
                    detail="persisted_query_required",
                )
                raise GraphQLError(
                    "Persisted query required.",
                    extensions={"code": "PERSISTED_QUERY_REQUIRED"},
                )
            logger.debug(
                "Unpersisted GraphQL query allowed: op=%s",
                ctx.operation_name or "anonymous",
            )

        yield

    async def on_validate(self):
        yield
        pending = getattr(self, "_pending_persist", None)
        if not pending:
            return
        ctx = self.execution_context
        if ctx.graphql_document is not None and not ctx.pre_execution_errors:
            sha256_hash, raw_query, doc_id = pending
            op_name = (ctx.operation_name or "")[:120]
            await sync_to_async(save_persisted_query, thread_sensitive=True)(
                sha256_hash=sha256_hash,
                query=raw_query,
                doc_id=doc_id,
                operation_name=op_name,
            )
