"""Schema-level guardrail coverage across all 4 GraphQL schemas.

Verifies:
- ``schema_clients``, ``schema_spark``, ``schema_ambassador``, and
  ``schema_mobile`` each mount their own namespaced ``GuardrailsExtension``
  subclass plus ``BlockIntrospectionForAnonymous`` (and ``LegalAcceptanceGate``
  on clients/spark).
- Rate-limit counters are namespaced by ``schema_label``.
- ``Identity.is_ambassador`` vs ``Identity.is_brand`` classification prevents
  ambassadors on ``schema_mobile`` / ``schema_ambassador`` from being hit by
  brand anti-scraping limits, distinct-BA caps, or page-size clamping, while
  still throttling normal per-user traffic and protecting those schemas from
  client/brand scrapers.
"""

from __future__ import annotations

from unittest import mock

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory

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
from utils.abuse.identity import Identity, clear_identity_cache, resolve_identity
from utils.abuse.models import AmbassadorReadLog
from utils.utils import BlockIntrospectionForAnonymous


def _codes(result) -> list[str]:
    return [((e.extensions or {}).get("code")) for e in (result.errors or [])]


class _Ctx:
    def __init__(self, request):
        self.request = request

    def __getitem__(self, key):
        if key == "request":
            return self.request
        raise KeyError(key)


async def _exec(schema, path: str, query: str, *, variables=None, user=None, operation_name=None):
    from gqlauth.core.middlewares import USER_OR_ERROR_KEY

    req = RequestFactory().post(path, HTTP_USER_AGENT="Mozilla/5.0 test")
    req.user = user or AnonymousUser()

    class _UOE:
        def __init__(self, u):
            self.user = u
            self.errors = None

    setattr(req, USER_OR_ERROR_KEY, _UOE(req.user))
    return await schema.execute(
        query,
        variable_values=variables,
        context_value=_Ctx(req),
        operation_name=operation_name,
    )


def test_identity_is_ambassador_vs_is_brand():
    amb = Identity(user_id=10, email="ba@example.com", tenant_id=None, is_admin=False, role_slug="ambassador")
    assert amb.is_ambassador is True
    assert amb.is_brand is False

    brand = Identity(user_id=11, email="brand@co.com", tenant_id=1, is_admin=False, role_slug="client")
    assert brand.is_ambassador is False
    assert brand.is_brand is True

    admin = Identity(user_id=12, email="adm@igniteproductions.co", tenant_id=None, is_admin=True, role_slug="spark-admin")
    assert admin.is_ambassador is False
    assert admin.is_brand is False

    anon = Identity(user_id=None, email="", tenant_id=None, is_admin=False, role_slug=None)
    assert anon.is_ambassador is False
    assert anon.is_brand is False


def test_all_four_schemas_wire_namespaced_guardrails():
    cases = [
        (schema_clients, ClientsGuardrails, "clients", True),
        (schema_spark, SparkGuardrails, "spark", True),
        (schema_ambassador, AmbassadorGuardrails, "ambassador", False),
        (schema_mobile, MobileGuardrails, "mobile", False),
    ]
    labels = set()
    for schema, guard_cls, expected_label, expects_legal in cases:
        exts = list(schema.extensions)
        assert BlockIntrospectionForAnonymous in exts
        assert guard_cls in exts
        assert guard_cls.schema_label == expected_label
        labels.add(guard_cls.schema_label)
        if expects_legal:
            assert LegalAcceptanceGate in exts
    assert labels == {"clients", "spark", "ambassador", "mobile"}


@pytest.mark.django_db(transaction=True)
class TestMultiSchemaGuardrails(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def _setup(self, db, settings):
        clear_identity_cache()
        settings.DEBUG = False
        self.settings = settings
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Brand Co")
        self.brand = self.create_user("brand_ms", "brand_ms@brandco.com", self.roles["client"])
        self.create_tenanted_user(self.brand, self.tenant)
        self.ambassador_user = self.create_user(
            "ba_ms", "ba_ms@example.com", self.roles["ambassador"]
        )
        self.admin = self.create_user(
            "adm_ms", "adm_ms@igniteproductions.co", self.roles["spark_admin"]
        )
        yield
        clear_identity_cache()

    @pytest.mark.asyncio
    async def test_anonymous_introspection_blocked_on_all_schemas(self):
        q = "{ __schema { queryType { name } } }"
        for schema, path in (
            (schema_clients, "/api/v615204/graphql/clients"),
            (schema_spark, "/api/v483927/graphql/spark"),
            (schema_ambassador, "/api/v839471/graphql/ambassadors"),
            (schema_mobile, "/api/v270986/graphql/mobile"),
        ):
            res = await _exec(schema, path, q, user=AnonymousUser())
            assert res.errors, (path, res)
            assert "Introspection is disabled" in res.errors[0].message

    @pytest.mark.asyncio
    async def test_rate_limit_buckets_are_namespaced_per_schema(self):
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 2
        q = "{ __typename }"
        for _ in range(2):
            res = await _exec(schema_spark, "/api/v483927/graphql/spark", q, user=self.brand)
            assert res.errors is None
        blocked = await _exec(schema_spark, "/api/v483927/graphql/spark", q, user=self.brand)
        assert _codes(blocked) == ["RATE_LIMITED"]

        # Separate schema_label ("clients") still has full budget.
        ok = await _exec(schema_clients, "/api/v615204/graphql/clients", q, user=self.brand)
        assert ok.errors is None

    @pytest.mark.asyncio
    async def test_ambassador_identity_not_misclassified_as_brand(self):
        ident = await sync_to_async(resolve_identity)(self.ambassador_user)
        assert ident.is_ambassador is True
        assert ident.is_brand is False

    @pytest.mark.asyncio
    async def test_ambassador_on_mobile_not_blocked_by_brand_scraping_or_page_cap(self):
        from ambassadors.models import Ambassador

        sysu = await sync_to_async(self.get_system_user)()
        await sync_to_async(Ambassador.objects.create)(
            user=self.ambassador_user, is_active=True, created_by=sysu, updated_by=sysu
        )

        # Very tight brand anti-scraping thresholds: ambassador must NOT trip them.
        self.settings.ABUSE_AMBASSADOR_PER_MINUTE = 1
        self.settings.ABUSE_AMBASSADOR_DISTINCT_PER_DAY = 1
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 20

        # Ambassador list field on schema_mobile and schema_ambassador (`jobApplications`)
        q_ba_field = '{ jobApplications(jobId: "Sm9iOjE=") { __typename } }'
        for _ in range(3):
            res = await _exec(
                schema_mobile, "/api/v270986/graphql/mobile", q_ba_field, user=self.ambassador_user
            )
            assert "RATE_LIMITED" not in _codes(res), res.errors

        # Also not blocked on schema_ambassador
        for _ in range(3):
            res = await _exec(
                schema_ambassador,
                "/api/v839471/graphql/ambassadors",
                q_ba_field,
                user=self.ambassador_user,
            )
            assert "RATE_LIMITED" not in _codes(res), res.errors

        # No AmbassadorReadLog rows written for the ambassador user.
        ba_logs = await sync_to_async(
            lambda: AmbassadorReadLog.objects.filter(user_id=self.ambassador_user.pk).count()
        )()
        assert ba_logs == 0

        # Page cap (client_page_cap=200) does NOT clamp an ambassador's `first` arg on schema_mobile.
        seen_first = []
        from tenants import schema as tenants_schema

        original = tenants_schema.connection_from_queryset_async

        async def spy_conn(*args, **kwargs):
            seen_first.append(kwargs.get("first"))
            return await original(*args, **kwargs)

        with mock.patch.object(tenants_schema, "connection_from_queryset_async", spy_conn):
            res = await _exec(
                schema_mobile,
                "/api/v270986/graphql/mobile",
                "{ tenants(first: 400) { totalCount } }",
                user=self.ambassador_user,
            )
        assert res.errors is None, res.errors
        assert seen_first == [400]

        # Normal user rate limit still applies to ambassadors (tested on fresh `spark` or `ambassador` budget).
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 1
        assert (
            await _exec(schema_spark, "/api/v483927/graphql/spark", "{ __typename }", user=self.ambassador_user)
        ).errors is None
        assert _codes(
            await _exec(schema_spark, "/api/v483927/graphql/spark", "{ __typename }", user=self.ambassador_user)
        ) == ["RATE_LIMITED"]

    @pytest.mark.asyncio
    async def test_brand_user_on_mobile_still_subject_to_brand_guardrails(self):
        self.settings.ABUSE_AMBASSADOR_PER_MINUTE = 1
        self.settings.ABUSE_GQL_USER_PER_MINUTE = 50

        q_ba_field = '{ jobApplications(jobId: "Sm9iOjE=") { __typename } }'
        first_res = await _exec(
            schema_mobile, "/api/v270986/graphql/mobile", q_ba_field, user=self.brand
        )
        assert "RATE_LIMITED" not in _codes(first_res)

        second_res = await _exec(
            schema_mobile, "/api/v270986/graphql/mobile", q_ba_field, user=self.brand
        )
        assert _codes(second_res) == ["RATE_LIMITED"]

        # Brand page cap still clamps on schema_mobile.
        seen_first = []
        from tenants import schema as tenants_schema

        original = tenants_schema.connection_from_queryset_async

        async def spy_conn(*args, **kwargs):
            seen_first.append(kwargs.get("first"))
            return await original(*args, **kwargs)

        with mock.patch.object(tenants_schema, "connection_from_queryset_async", spy_conn):
            res = await _exec(
                schema_mobile,
                "/api/v270986/graphql/mobile",
                "{ tenants(first: 400) { totalCount } }",
                user=self.brand,
            )
        assert res.errors is None, res.errors
        assert seen_first == [200]

    @pytest.mark.asyncio
    async def test_anonymous_introspection_bypass_via_allowed_op_name_and_type_blocked_on_all_schemas(
        self,
    ):
        assert self.settings.DEBUG is False
        spoofed_schema = "query SocialAuthGoogle { __schema { queryType { name } } }"
        type_query = '{ __type(name: "Query") { name } }'
        spoofed_fragment = (
            'query SocialAuthGoogle { ...F } fragment F on Query { __type(name: "Query") { name } }'
        )
        schemas = (
            (schema_clients, "/api/v615204/graphql/clients"),
            (schema_spark, "/api/v483927/graphql/spark"),
            (schema_ambassador, "/api/v839471/graphql/ambassadors"),
            (schema_mobile, "/api/v270986/graphql/mobile"),
        )
        for schema, path in schemas:
            res_spoofed = await _exec(
                schema,
                path,
                spoofed_schema,
                user=AnonymousUser(),
                operation_name="SocialAuthGoogle",
            )
            assert res_spoofed.errors, (path, res_spoofed)
            assert "Introspection is disabled" in res_spoofed.errors[0].message

            res_type = await _exec(schema, path, type_query, user=AnonymousUser())
            assert res_type.errors, (path, res_type)
            assert "Introspection is disabled" in res_type.errors[0].message

            res_frag = await _exec(
                schema,
                path,
                spoofed_fragment,
                user=AnonymousUser(),
                operation_name="SocialAuthGoogle",
            )
            assert res_frag.errors, (path, res_frag)
            assert "Introspection is disabled" in res_frag.errors[0].message

        # Also verify GuardrailsExtension._preflight itself blocks anonymous introspection
        # even if BlockIntrospectionForAnonymous is not triggered.
        self.settings.ABUSE_GUARDRAILS_ENABLED = True
        with mock.patch("utils.utils._has_introspection_field", return_value=False):
            for schema, path in schemas:
                res_ast = await _exec(
                    schema,
                    path,
                    spoofed_schema,
                    user=AnonymousUser(),
                    operation_name="SocialAuthGoogle",
                )
                assert _codes(res_ast) == ["INTROSPECTION_DISABLED"], (path, res_ast)

    @pytest.mark.asyncio
    async def test_anonymous_non_introspection_operations_not_blocked(self):
        assert self.settings.DEBUG is False
        schemas = (
            (schema_clients, "/api/v615204/graphql/clients"),
            (schema_spark, "/api/v483927/graphql/spark"),
            (schema_ambassador, "/api/v839471/graphql/ambassadors"),
            (schema_mobile, "/api/v270986/graphql/mobile"),
        )
        for schema, path in schemas:
            res_health = await _exec(
                schema,
                path,
                "query healthcheck { healthcheck __typename }",
                user=AnonymousUser(),
                operation_name="healthcheck",
            )
            assert res_health.errors is None, (path, res_health.errors)
            assert res_health.data["__typename"] == "Query"

        # Legitimate SocialAuthGoogle mutation (including __typename & string literal "__schema")
        # must NOT be blocked by introspection checks.
        from tenants.social_auth import SocialAuthResponse

        with mock.patch(
            "tenants.social_auth.BaseSocialAuthMutations.social_auth_google",
            return_value=SocialAuthResponse(success=False, message="invalid token"),
        ):
            res_social = await _exec(
                schema_clients,
                "/api/v615204/graphql/clients",
                (
                    'mutation SocialAuthGoogle { socialAuthGoogle(input: { accessToken: "__schema" }) '
                    "{ __typename success message } }"
                ),
                user=AnonymousUser(),
                operation_name="SocialAuthGoogle",
            )
            assert res_social.errors is None, res_social.errors
            assert res_social.data["socialAuthGoogle"]["__typename"] == "SocialAuthResponse"
            assert res_social.data["socialAuthGoogle"]["message"] == "invalid token"

    @pytest.mark.asyncio
    async def test_brand_page_size_cap_clamps_default_variable_while_ambassador_unclamped(
        self,
    ):
        from tenants import schema as tenants_schema

        q_default_var = "query($lim: Int = 500) { tenants(first: $lim) { totalCount } }"
        original = tenants_schema.connection_from_queryset_async

        for variables in ({}, None):
            seen_brand = []

            async def spy_brand(*args, **kwargs):
                seen_brand.append(kwargs.get("first"))
                return await original(*args, **kwargs)

            with mock.patch.object(tenants_schema, "connection_from_queryset_async", spy_brand):
                res_brand = await _exec(
                    schema_mobile,
                    "/api/v270986/graphql/mobile",
                    q_default_var,
                    variables=variables,
                    user=self.brand,
                )
            assert res_brand.errors is None, res_brand.errors
            assert seen_brand == [200], (variables, seen_brand)

        # Ambassador on schema_mobile is NOT clamped and receives 500.
        seen_amb = []

        async def spy_amb(*args, **kwargs):
            seen_amb.append(kwargs.get("first"))
            return await original(*args, **kwargs)

        with mock.patch.object(tenants_schema, "connection_from_queryset_async", spy_amb):
            res_amb = await _exec(
                schema_mobile,
                "/api/v270986/graphql/mobile",
                q_default_var,
                variables={},
                user=self.ambassador_user,
            )
        assert res_amb.errors is None, res_amb.errors
        assert seen_amb == [500]
