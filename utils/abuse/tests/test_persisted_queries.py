"""Tests for R6a Automatic Persisted Queries (APQ) & Relay doc_id support."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlencode

import pytest
from asgiref.sync import sync_to_async
from django.test import AsyncClient

from config.schema_ambassador import schema_ambassador
from config.schema_client import schema_clients
from config.schema_mobile import schema_mobile
from config.schema_spark import schema_spark
from legal.graphql_extension import LegalAcceptanceGate
from tenants.tests.base import BaseGraphQLTestCase
from utils.abuse.graphql_extension import (
    AmbassadorGuardrails,
    ClientsGuardrails,
    MobileGuardrails,
    SparkGuardrails,
)
from utils.abuse.identity import clear_identity_cache
from utils.abuse.models import AuditLogEntry, PersistedQuery
from utils.abuse.persisted_queries import (
    PersistedQueryExtension,
    clear_persisted_query_cache,
)
from utils.utils import BlockIntrospectionForAnonymous


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _jwt_headers(user) -> dict[str, str]:
    from gqlauth.jwt.types_ import TokenType

    token = TokenType.from_user(user).token
    return {"Authorization": f"JWT {token}"}


def test_persisted_query_extension_is_at_index_zero_on_all_schemas():
    cases = [
        (schema_clients, ClientsGuardrails, True),
        (schema_spark, SparkGuardrails, True),
        (schema_ambassador, AmbassadorGuardrails, False),
        (schema_mobile, MobileGuardrails, False),
    ]
    for schema, guard_cls, has_legal in cases:
        exts = list(schema.extensions)
        assert exts[0] is PersistedQueryExtension
        pq_idx = exts.index(PersistedQueryExtension)
        block_idx = exts.index(BlockIntrospectionForAnonymous)
        guard_idx = exts.index(guard_cls)
        assert pq_idx < block_idx < guard_idx
        if has_legal:
            assert pq_idx < exts.index(LegalAcceptanceGate) < guard_idx


@pytest.mark.django_db(transaction=True)
class TestPersistedQueriesHTTPAndGuardrails(BaseGraphQLTestCase):
    ENDPOINT = "/api/v615204/graphql/clients"

    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        clear_persisted_query_cache()
        clear_identity_cache()
        settings.DEBUG = False
        settings.GRAPHQL_REQUIRE_PERSISTED_QUERIES = False
        settings.GRAPHQL_PERSISTED_QUERY_CACHE_SIZE = 2048
        self.settings = settings
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="APQ Brand")
        self.client_user = self.create_user(
            "apq_client", "apq_client@brand.test", self.roles["client"]
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        self.admin = self.create_user(
            "apq_admin",
            "apq_admin@igniteproductions.co",
            self.roles["spark_admin"],
            is_staff=True,
        )
        yield
        clear_persisted_query_cache()
        clear_identity_cache()

    @pytest.mark.asyncio
    async def test_post_apq_cold_miss_returns_graphql_200_not_400(self):
        ac = AsyncClient()
        query = "query PingTypename { __typename }"
        digest = _sha256(query)
        resp = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "operationName": "PingTypename",
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": digest}
                    },
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"] is None
        assert body["errors"][0]["message"] == "PersistedQueryNotFound"
        assert body["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_unsupported_apq_version_rejected(self):
        ac = AsyncClient()
        resp = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "extensions": {
                        "persistedQuery": {"version": 2, "sha256Hash": _sha256("{ __typename }")}
                    }
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_NOT_SUPPORTED"

    @pytest.mark.asyncio
    async def test_register_lru_hit_and_postgres_fallback(self):
        ac = AsyncClient()
        query = "query PingTypename { __typename }"
        digest = _sha256(query)

        # 1. Register (query + sha256Hash)
        reg = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "query": query,
                    "operationName": "PingTypename",
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": digest}
                    },
                }
            ),
            content_type="application/json",
        )
        assert reg.status_code == 200
        assert reg.json() == {"data": {"__typename": "Query"}}

        row = await sync_to_async(PersistedQuery.objects.get)(sha256_hash=digest)
        assert row.query == query
        assert row.operation_name == "PingTypename"

        # 2. Hash-only POST hits LRU with 0 PersistedQuery DB queries
        with pytest.MonkeyPatch.context() as mp:
            def _boom(*args, **kwargs):
                raise AssertionError("LRU miss — hit Postgres unexpectedly")

            mp.setattr(PersistedQuery.objects, "filter", _boom)
            hit = await ac.post(
                self.ENDPOINT,
                data=json.dumps(
                    {
                        "operationName": "PingTypename",
                        "extensions": {
                            "persistedQuery": {"version": 1, "sha256Hash": digest}
                        },
                    }
                ),
                content_type="application/json",
            )
        assert hit.status_code == 200
        assert hit.json() == {"data": {"__typename": "Query"}}

        # 3. Clear LRU -> resolves from Postgres and re-populates LRU
        clear_persisted_query_cache()
        pg_hit = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "operationName": "PingTypename",
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": digest}
                    },
                }
            ),
            content_type="application/json",
        )
        assert pg_hit.status_code == 200
        assert pg_hit.json() == {"data": {"__typename": "Query"}}

    @pytest.mark.asyncio
    async def test_get_apq_without_query_executes_when_debug_false(self):
        ac = AsyncClient()
        query = "query GetPing { __typename }"
        digest = _sha256(query)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=digest, operation_name="GetPing", query=query
        )

        qs = urlencode(
            {
                "operationName": "GetPing",
                "extensions": json.dumps(
                    {"persistedQuery": {"version": 1, "sha256Hash": digest}}
                ),
            }
        )
        resp = await ac.get(f"{self.ENDPOINT}?{qs}", HTTP_ACCEPT="*/*")
        assert resp.status_code == 200
        assert resp.json() == {"data": {"__typename": "Query"}}

    @pytest.mark.asyncio
    async def test_relay_doc_id_and_document_id_post_batch_and_get(self):
        ac = AsyncClient()
        query = "query RelayDoc { __typename }"
        digest = _sha256(query)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=digest,
            doc_id="relay-doc-123",
            operation_name="RelayDoc",
            query=query,
        )

        # POST top-level doc_id
        r1 = await ac.post(
            self.ENDPOINT,
            data=json.dumps({"doc_id": "relay-doc-123"}),
            content_type="application/json",
        )
        assert r1.status_code == 200
        assert r1.json() == {"data": {"__typename": "Query"}}

        # POST top-level documentId
        r2 = await ac.post(
            self.ENDPOINT,
            data=json.dumps({"documentId": "relay-doc-123"}),
            content_type="application/json",
        )
        assert r2.status_code == 200
        assert r2.json() == {"data": {"__typename": "Query"}}

        # POST with both documentId and extensions.persistedQuery preserves persistedQuery
        r3 = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "documentId": "nonexistent-falls-back-to-apq",
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": digest}
                    },
                }
            ),
            content_type="application/json",
        )
        assert r3.status_code == 200
        assert r3.json() == {"data": {"__typename": "Query"}}

        # Batch payload helper injects documentId per item without clobbering persistedQuery
        from utils.abuse.graphql_view import _inject_doc_id

        injected = _inject_doc_id(
            [
                {"doc_id": "relay-doc-123"},
                {
                    "documentId": "alt-id",
                    "extensions": {"persistedQuery": {"version": 1, "sha256Hash": digest}},
                },
            ]
        )
        assert injected[0]["extensions"] == {"documentId": "relay-doc-123"}
        assert injected[1]["extensions"]["documentId"] == "alt-id"
        assert injected[1]["extensions"]["persistedQuery"]["sha256Hash"] == digest

        # GET ?doc_id=... with Accept: */*
        clear_persisted_query_cache()
        r4 = await ac.get(
            f"{self.ENDPOINT}?{urlencode({'doc_id': 'relay-doc-123'})}",
            HTTP_ACCEPT="*/*",
        )
        assert r4.status_code == 200
        assert r4.json() == {"data": {"__typename": "Query"}}

    @pytest.mark.asyncio
    async def test_sha256_mismatch_rejected_and_audited(self):
        ac = AsyncClient()
        query = "query BadHash { __typename }"
        wrong = "0" * 64
        resp = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "query": query,
                    "operationName": "BadHash",
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": wrong}
                    },
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_HASH_MISMATCH"
        assert not await sync_to_async(
            PersistedQuery.objects.filter(sha256_hash=wrong).exists
        )()
        assert await sync_to_async(
            AuditLogEntry.objects.filter(
                kind=AuditLogEntry.KIND_PERSISTED_QUERY,
                success=False,
                detail="persisted_query_hash_mismatch",
            ).exists
        )()

    @pytest.mark.asyncio
    async def test_invalid_query_with_matching_hash_is_not_persisted(self):
        ac = AsyncClient()
        bad_query = "query BrokenField { definitelyNonexistentFieldXYZ }"
        digest = _sha256(bad_query)
        resp = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "query": bad_query,
                    "operationName": "BrokenField",
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": digest}
                    },
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert resp.json().get("errors")
        assert not await sync_to_async(
            PersistedQuery.objects.filter(sha256_hash=digest).exists
        )()

    @pytest.mark.asyncio
    async def test_security_extensions_enforce_on_apq_resolved_queries(self):
        ac = AsyncClient()
        intro_q = "{ __schema { queryType { name } } }"
        intro_sha = _sha256(intro_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=intro_sha, operation_name="Intro", query=intro_q
        )

        # 1. BlockIntrospectionForAnonymous blocks APQ-resolved introspection
        res_anon = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": intro_sha}
                    }
                }
            ),
            content_type="application/json",
        )
        assert res_anon.status_code == 200
        assert "Introspection is disabled" in res_anon.json()["errors"][0]["message"]

        # 2. GuardrailsExtension (depth, page cap, rate limit) applies to APQ queries
        headers = await sync_to_async(_jwt_headers)(self.client_user)

        # Alias complexity limit on APQ-resolved query (25 aliases > max_aliases 20)
        deep_q = "{ " + " ".join(f"a{i}: __typename" for i in range(25)) + " }"
        deep_sha = _sha256(deep_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=deep_sha, operation_name="Deep", query=deep_q
        )
        res_deep = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": deep_sha}
                    }
                }
            ),
            content_type="application/json",
            headers=headers,
        )
        assert res_deep.status_code == 200
        assert res_deep.json()["errors"][0]["extensions"]["code"] == "QUERY_TOO_COMPLEX"

        # Rate limit on APQ-resolved query
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 1
        ping_q = "query RatePing { __typename }"
        ping_sha = _sha256(ping_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=ping_sha, operation_name="RatePing", query=ping_q
        )
        ok_res = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {"extensions": {"persistedQuery": {"version": 1, "sha256Hash": ping_sha}}}
            ),
            content_type="application/json",
            headers=headers,
        )
        assert ok_res.json() == {"data": {"__typename": "Query"}}
        throttled_res = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {"extensions": {"persistedQuery": {"version": 1, "sha256Hash": ping_sha}}}
            ),
            content_type="application/json",
            headers=headers,
        )
        assert throttled_res.json()["errors"][0]["extensions"]["code"] == "RATE_LIMITED"

    @pytest.mark.asyncio
    async def test_require_persisted_queries_mode_blocks_raw_and_unregistered(self):
        self.settings.GRAPHQL_REQUIRE_PERSISTED_QUERIES = True
        ac = AsyncClient()

        allowed_q = "query Allowed { __typename }"
        allowed_sha = _sha256(allowed_q)
        await sync_to_async(PersistedQuery.objects.create)(
            sha256_hash=allowed_sha, operation_name="Allowed", query=allowed_q
        )

        # 1. Pre-registered hash executes cleanly
        ok = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": allowed_sha}
                    }
                }
            ),
            content_type="application/json",
        )
        assert ok.status_code == 200
        assert ok.json() == {"data": {"__typename": "Query"}}

        # 2. Raw query without APQ rejected
        raw = await ac.post(
            self.ENDPOINT,
            data=json.dumps({"query": "{ __typename }"}),
            content_type="application/json",
        )
        assert raw.json()["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_REQUIRED"

        # 3. Unregistered APQ registration rejected in strict mode
        unreg_q = "query Unreg { __typename }"
        unreg_sha = _sha256(unreg_q)
        unreg = await ac.post(
            self.ENDPOINT,
            data=json.dumps(
                {
                    "query": unreg_q,
                    "extensions": {
                        "persistedQuery": {"version": 1, "sha256Hash": unreg_sha}
                    },
                }
            ),
            content_type="application/json",
        )
        assert unreg.json()["errors"][0]["extensions"]["code"] == "PERSISTED_QUERY_REQUIRED"
        assert await sync_to_async(
            AuditLogEntry.objects.filter(
                kind=AuditLogEntry.KIND_PERSISTED_QUERY,
                success=False,
                detail="persisted_query_required",
            ).count
        )() >= 2
