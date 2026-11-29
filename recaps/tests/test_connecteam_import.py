"""Regression coverage for the Connecteam import EXECUTION path.

`execute_connecteam_import_from_bytes` referenced a nonexistent `input`
(so Python resolved it to the built-in `input()` function) instead of its
`name` parameter. Every import therefore crashed right after parsing with
"'builtin_function_or_method' object has no attribute 'name'". The parser
unit tests only cover parsing/matching and never ran this path, so it
shipped unnoticed. This test runs the execution path end-to-end (parser +
matcher mocked) and asserts a recap is created from the `name` argument.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from events.models import EventType
from jobs.tests.base import JobsGraphQLTestCase
from recaps import models as recap_models
from recaps.mutation_parts.connecteam import (
    execute_connecteam_import_from_bytes,
)


@pytest.mark.django_db(transaction=True)
class TestConnecteamImportExecute(JobsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Connecteam Tenant")
        self.user = self.create_user(
            username="ct_admin@test.com",
            email="ct_admin@test.com",
            role=self.roles["spark_admin"],
            password="testpass123",
        )
        self.create_tenanted_user(user=self.user, tenant=self.tenant)
        system_user = self.get_system_user()
        self.event = self.create_event(
            name="Jewel Osco 3442",
            tenant=self.tenant,
            address="1 Test St",
        )
        self.event_type = EventType.objects.create(
            name="Sampling",
            slug="ct-sampling",
            tenant=self.tenant,
            created_by=system_user,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Connecteam Template",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=system_user,
        )

    @pytest.mark.asyncio
    async def test_import_uses_name_param_not_builtin(self):
        # A parsed PDF with at least one labeled pair so execution proceeds
        # past the "no fields found" early return into the recap-create path
        # (where the `input.name` bug lived). No embedded images to keep the
        # test off the storage backend.
        parsed = SimpleNamespace(
            raw_pairs=[("Store", "Jewel Osco")],
            page_texts=["Store:: Jewel Osco"],
            images=[],
        )
        with (
            patch("recaps.connecteam.parse_pdf_bytes", return_value=parsed),
            patch("recaps.connecteam.match_fields", return_value=[]),
        ):
            resp = await execute_connecteam_import_from_bytes(
                user=self.user,
                event=self.event,
                template=self.template,
                pdf_bytes=b"%PDF-1.4 fake",
                name="My Import Title",
                input_obj=None,
            )

        # Before the fix this raised
        # "'builtin_function_or_method' object has no attribute 'name'".
        assert resp.success is True, getattr(resp, "message", "")

        recap = await sync_to_async(
            recap_models.CustomRecap.objects.filter(
                name="My Import Title"
            ).first
        )()
        assert recap is not None
        assert recap.event_id == self.event.id


@pytest.mark.django_db(transaction=True)
class TestParseConnecteamRecapPdf(JobsGraphQLTestCase):
    class _Ctx:
        def __init__(self, request):
            self.request = request

        def __getitem__(self, key):
            if key == "request":
                return self.request
            raise KeyError(key)

    PARSE_MUTATION = """mutation ParsePdf($input: ParseConnecteamRecapPdfInput!) {
      parseConnecteamRecapPdf(input: $input) {
        success
        message
        matchedCount
        totalConsumer
        rawPairs { label value }
      }
    }"""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Parse Tenant")
        self.user = self.create_user(
            username="ct_parse_admin@test.com",
            email="ct_parse_admin@test.com",
            role=self.roles["spark_admin"],
            password="testpass123",
        )
        self.create_tenanted_user(user=self.user, tenant=self.tenant)

    def test_upload_limits_default_to_15mb(self):
        from django.conf import settings

        assert settings.DATA_UPLOAD_MAX_MEMORY_MB == 15
        assert settings.DATA_UPLOAD_MAX_MEMORY_SIZE == 15 * 1024 * 1024
        assert settings.FILE_UPLOAD_MAX_MEMORY_SIZE == 15 * 1024 * 1024

    def test_is_valid_connecteam_gcs_path_rejects_traversal_and_reserved(self):
        from recaps.mutation_parts.connecteam import is_valid_connecteam_gcs_path

        assert is_valid_connecteam_gcs_path("connecteam-imports/abc/recap.pdf") is True
        assert is_valid_connecteam_gcs_path("") is False
        assert is_valid_connecteam_gcs_path("other-bucket-prefix/recap.pdf") is False
        assert is_valid_connecteam_gcs_path("connecteam-imports/jobs/123.json") is False
        assert is_valid_connecteam_gcs_path("connecteam-imports/../secret.pdf") is False
        assert is_valid_connecteam_gcs_path("connecteam-imports\\secret.pdf") is False

    @pytest.mark.asyncio
    async def test_parse_connecteam_recap_pdf_via_gcs_path(self):
        from config.schema_spark import schema_spark
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY
        from django.test import RequestFactory

        parsed = SimpleNamespace(
            raw_pairs={"Total Consumer": "42"},
            page_texts=["Total Consumer:: 42"],
            images=[],
        )
        req = RequestFactory().post("/api/v483927/graphql/spark")
        req.user = self.user
        setattr(req, USER_OR_ERROR_KEY, SimpleNamespace(user=self.user, errors=None))

        with (
            patch("utils.gcs.download_blob_bytes", return_value=b"%PDF-1.4 gcs") as dl,
            patch("recaps.connecteam.parse_pdf_bytes", return_value=parsed),
            patch(
                "recaps.connecteam.map_legacy_fields",
                return_value=({"total_consumer": "42"}, 1),
            ),
        ):
            res = await schema_spark.execute(
                self.PARSE_MUTATION,
                variable_values={
                    "input": {"pdfGcsPath": "connecteam-imports/uuid/large.pdf"}
                },
                context_value=self._Ctx(req),
            )

        assert res.errors is None, res.errors
        payload = res.data["parseConnecteamRecapPdf"]
        assert payload["success"] is True
        assert payload["matchedCount"] == 1
        assert payload["totalConsumer"] == "42"
        dl.assert_called_once_with("connecteam-imports/uuid/large.pdf")

    @pytest.mark.asyncio
    async def test_parse_connecteam_recap_pdf_rejects_traversal_and_missing_blob(self):
        from config.schema_spark import schema_spark
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY
        from django.test import RequestFactory

        req = RequestFactory().post("/api/v483927/graphql/spark")
        req.user = self.user
        setattr(req, USER_OR_ERROR_KEY, SimpleNamespace(user=self.user, errors=None))

        bad = await schema_spark.execute(
            self.PARSE_MUTATION,
            variable_values={"input": {"pdfGcsPath": "connecteam-imports/../etc/passwd"}},
            context_value=self._Ctx(req),
        )
        assert bad.errors is None
        assert bad.data["parseConnecteamRecapPdf"]["success"] is False
        assert "Invalid PDF upload path" in bad.data["parseConnecteamRecapPdf"]["message"]

        with patch("utils.gcs.download_blob_bytes", return_value=None):
            missing = await schema_spark.execute(
                self.PARSE_MUTATION,
                variable_values={"input": {"pdfGcsPath": "connecteam-imports/uuid/missing.pdf"}},
                context_value=self._Ctx(req),
            )
        assert missing.errors is None
        assert missing.data["parseConnecteamRecapPdf"]["success"] is False
        assert "missing from storage" in missing.data["parseConnecteamRecapPdf"]["message"]

    @pytest.mark.asyncio
    async def test_parse_connecteam_recap_pdf_base64_fallback_and_empty_input(self):
        import base64

        from config.schema_spark import schema_spark
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY
        from django.test import RequestFactory

        parsed = SimpleNamespace(
            raw_pairs={"Total Consumer": "12"},
            page_texts=["Total Consumer:: 12"],
            images=[],
        )
        req = RequestFactory().post("/api/v483927/graphql/spark")
        req.user = self.user
        setattr(req, USER_OR_ERROR_KEY, SimpleNamespace(user=self.user, errors=None))

        b64 = base64.b64encode(b"%PDF-1.4 inline").decode("ascii")
        with (
            patch("recaps.connecteam.parse_pdf_bytes", return_value=parsed),
            patch(
                "recaps.connecteam.map_legacy_fields",
                return_value=({"total_consumer": "12"}, 1),
            ),
        ):
            res = await schema_spark.execute(
                self.PARSE_MUTATION,
                variable_values={"input": {"pdfBase64": b64}},
                context_value=self._Ctx(req),
            )
        assert res.errors is None, res.errors
        assert res.data["parseConnecteamRecapPdf"]["success"] is True
        assert res.data["parseConnecteamRecapPdf"]["totalConsumer"] == "12"

        empty = await schema_spark.execute(
            self.PARSE_MUTATION,
            variable_values={"input": {}},
            context_value=self._Ctx(req),
        )
        assert empty.errors is None
        assert empty.data["parseConnecteamRecapPdf"]["success"] is False
        assert "pdfGcsPath" in empty.data["parseConnecteamRecapPdf"]["message"]

    @pytest.mark.asyncio
    async def test_parse_connecteam_recap_pdf_requires_spark_admin_on_all_schemas(self):
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory
        from gqlauth.core.middlewares import USER_OR_ERROR_KEY

        from config.schema_client import schema_clients
        from config.schema_mobile import schema_mobile
        from config.schema_spark import schema_spark

        other_tenant = await sync_to_async(self.create_tenant)(name="Other Brand")
        brand_user = await sync_to_async(self.create_user)(
            username="ct_parse_brand@test.com",
            email="ct_parse_brand@test.com",
            role=self.roles["client"],
            password="testpass123",
        )
        await sync_to_async(self.create_tenanted_user)(user=brand_user, tenant=other_tenant)
        ba_user = await sync_to_async(self.create_user)(
            username="ct_parse_ba@test.com",
            email="ct_parse_ba@test.com",
            role=self.roles["ambassador"],
            password="testpass123",
        )

        def _req(path, u):
            r = RequestFactory().post(path)
            r.user = u
            setattr(r, USER_OR_ERROR_KEY, SimpleNamespace(user=u, errors=None))
            return r

        with (
            patch("utils.gcs.download_blob_bytes", return_value=b"%PDF-1.4 secret") as dl,
            patch("recaps.connecteam.parse_pdf_bytes") as parse_mock,
        ):
            for schema, path in (
                (schema_clients, "/api/v615204/graphql/clients"),
                (schema_mobile, "/api/v270986/graphql/mobile"),
                (schema_spark, "/api/v483927/graphql/spark"),
            ):
                for caller in (AnonymousUser(), brand_user, ba_user):
                    res = await schema.execute(
                        self.PARSE_MUTATION,
                        variable_values={
                            "input": {"pdfGcsPath": "connecteam-imports/other-brand.pdf"}
                        },
                        context_value=self._Ctx(_req(path, caller)),
                    )
                    assert res.errors, (path, caller, res)
                    assert (
                        res.data is None
                        or res.data.get("parseConnecteamRecapPdf") is None
                    )
            dl.assert_not_called()
            parse_mock.assert_not_called()

        # Spark admin on schema_clients (used by SparkRecapCreate) still succeeds.
        parsed = SimpleNamespace(
            raw_pairs={"Total Consumer": "77"},
            page_texts=["Total Consumer:: 77"],
            images=[],
        )
        with (
            patch("utils.gcs.download_blob_bytes", return_value=b"%PDF-1.4 ok") as dl_ok,
            patch("recaps.connecteam.parse_pdf_bytes", return_value=parsed),
            patch(
                "recaps.connecteam.map_legacy_fields",
                return_value=({"total_consumer": "77"}, 1),
            ),
        ):
            res_admin = await schema_clients.execute(
                self.PARSE_MUTATION,
                variable_values={
                    "input": {"pdfGcsPath": "connecteam-imports/admin-ok.pdf"}
                },
                context_value=self._Ctx(_req("/api/v615204/graphql/clients", self.user)),
            )
        assert res_admin.errors is None, res_admin.errors
        assert res_admin.data["parseConnecteamRecapPdf"]["success"] is True
        assert res_admin.data["parseConnecteamRecapPdf"]["totalConsumer"] == "77"
        dl_ok.assert_called_once_with("connecteam-imports/admin-ok.pdf")
