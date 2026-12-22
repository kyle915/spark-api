"""
Coverage for the recategorizeCustomRecapFile mutation (clients schema).

Ignite staff/admins can move a misfiled CustomRecapFile (e.g., a receipt that
landed under "Table setup") into another FileRecapCategory bucket without
re-uploading:
  * Resolves ``categoryId`` first (strictly within the recap's tenant),
    rejecting cross-tenant or missing category IDs.
  * Otherwise matches ``categoryName`` case-insensitively on the recap's
    tenant (or creates a tenant-scoped ``FileRecapCategory`` when none exists).
  * Rejects blank / whitespace-only / >100-char category names cleanly.
  * Rejects ambassadors, same-tenant brand clients, and cross-tenant callers.
  * Returns the refreshed parent ``CustomRecap`` so Relay updates cleanly.

Fast unit, schema-surface, and ORM SQL-compilation tests run locally in <2s
with ``DATABASE_URL=sqlite:///:memory:``; PostgreSQL-backed
``@pytest.mark.django_db(transaction=True)`` integration tests run in CI.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import datetime, timedelta, timezone as _tz
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings

from ambassadors.models import FileType
from recaps import inputs as recap_inputs
from recaps import models as recap_models
from recaps.mutations import RecapMutations
from tenants.models import Role


_IS_SQLITE = "sqlite" in (
    settings.DATABASES.get("default", {}).get("ENGINE") or ""
).lower()


RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION = """
mutation RecategorizeCustomRecapFile($id: ID!, $categoryName: String!, $categoryId: ID) {
  recategorizeCustomRecapFile(
    input: { id: $id, categoryName: $categoryName, categoryId: $categoryId }
  ) {
    success
    message
    customRecap {
      uuid
      customRecapFiles {
        id
        uuid
        name
        fileRecapCategoryId
        fileRecapCategory {
          id
          uuid
          name
        }
      }
    }
  }
}
"""


def _mock_atomic():
    cm = MagicMock()
    cm.__enter__.return_value = None
    cm.__exit__.return_value = False
    return cm


async def _run_inline(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _make_info(user):
    req = SimpleNamespace(user=user)
    return SimpleNamespace(context=SimpleNamespace(request=req))


class _FakeCategoryStore:
    """Minimal in-memory tenant-scoped FileRecapCategory queryset emulator."""

    def __init__(self, initial=None):
        self.rows = list(initial or [])
        self._next_id = max((r.id for r in self.rows), default=100) + 1

    def filter(self, **kwargs):
        matched = list(self.rows)
        if "tenant_id" in kwargs:
            matched = [r for r in matched if r.tenant_id == kwargs["tenant_id"]]
        if "id" in kwargs:
            matched = [r for r in matched if r.id == kwargs["id"]]
        if "uuid" in kwargs:
            matched = [r for r in matched if str(r.uuid) == str(kwargs["uuid"])]
        if "name__iexact" in kwargs:
            target = kwargs["name__iexact"].lower()
            matched = [r for r in matched if (r.name or "").lower() == target]
        sub = _FakeCategoryStore(matched)
        sub._root = getattr(self, "_root", self)
        return sub

    def order_by(self, *args):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def create(self, *, tenant_id, name, created_by=None, updated_by=None):
        root = getattr(self, "_root", self)
        row = SimpleNamespace(
            id=root._next_id,
            uuid=uuid.uuid4(),
            tenant_id=tenant_id,
            name=name,
            created_by=created_by,
            updated_by=updated_by,
        )
        root._next_id += 1
        root.rows.append(row)
        return row


# ===========================================================================
# 1. ORM SQL Compilation & GraphQL Schema Parity (SQLite-safe)
# ===========================================================================


def test_recategorize_orm_queries_compile_cleanly():
    """Fast SQL compilation check for ORM queries used by recategorizeCustomRecapFile."""
    qs_file = recap_models.CustomRecapFile.objects.select_related(
        "custom_recap", "file_recap_category"
    ).filter(id=1)
    sql_file, params_file = qs_file.query.get_compiler("default").as_sql()
    assert "custom_recap_id" in sql_file
    assert params_file == (1,)

    qs_file_uuid = recap_models.CustomRecapFile.objects.select_related(
        "custom_recap", "file_recap_category"
    ).filter(uuid=str(uuid.uuid4()))
    sql_file_uuid, _ = qs_file_uuid.query.get_compiler("default").as_sql()
    assert "uuid" in sql_file_uuid

    qs_cat = recap_models.FileRecapCategory.objects.filter(
        tenant_id=1, name__iexact="Receipts"
    ).order_by("id")
    sql_cat, params_cat = qs_cat.query.get_compiler("default").as_sql()
    assert "tenant_id" in sql_cat
    assert params_cat


def test_clients_schema_exposes_recategorize_custom_recap_file():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    assert (
        "recategorizeCustomRecapFile(input: RecategorizeCustomRecapFileInput!): "
        "CustomRecapDetailResponse!"
    ) in sdl
    assert "input RecategorizeCustomRecapFileInput {" in sdl
    input_block = sdl.split("input RecategorizeCustomRecapFileInput {", 1)[1].split(
        "}", 1
    )[0]
    assert "id: ID!" in input_block
    assert "categoryName: String!" in input_block
    assert "categoryId: ID" in input_block


# ===========================================================================
# 2. Fast Unit Tests (run locally on SQLite in <1s)
# ===========================================================================


def test_unit_staff_moves_file_by_case_insensitive_name_and_persists():
    cat_table = SimpleNamespace(
        id=10, uuid=uuid.uuid4(), tenant_id=1, name="Table setup"
    )
    cat_receipts = SimpleNamespace(
        id=11, uuid=uuid.uuid4(), tenant_id=1, name="Receipts"
    )
    cat_store = _FakeCategoryStore([cat_table, cat_receipts])

    parent_recap = SimpleNamespace(id=50, uuid=uuid.uuid4(), tenant_id=1)
    file_row = SimpleNamespace(
        id=77,
        uuid=uuid.uuid4(),
        custom_recap=parent_recap,
        file_recap_category=cat_table,
        updated_by=None,
        save=MagicMock(),
    )
    admin_user = SimpleNamespace(
        id=1, pk=1, email="ops@igniteproductions.co", is_authenticated=True
    )

    file_mgr = MagicMock()
    file_mgr.select_for_update.return_value.get.return_value = file_row
    recap_mgr = MagicMock()
    recap_mgr.get.return_value = parent_recap

    relay_id = base64.b64encode(b"CustomRecapFile:77").decode("utf-8")
    inp = recap_inputs.RecategorizeCustomRecapFileInput(
        id=relay_id, category_name="  receipts  ", category_id=None
    )

    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "recaps.mutations.RecapMutationService.get_user",
            new=AsyncMock(return_value=admin_user),
        ),
        patch(
            "recaps.mutations.resolve_request_user_access",
            new=AsyncMock(
                return_value=("spark-admin", True, False, "ops@igniteproductions.co")
            ),
        ),
        patch(
            "recaps.mutations._find_custom_recap_file_by_flexible_id",
            return_value=file_row,
        ),
        patch.object(recap_models.FileRecapCategory, "objects", cat_store),
        patch.object(recap_models.CustomRecapFile, "objects", file_mgr),
        patch.object(recap_models.CustomRecap, "objects", recap_mgr),
        patch("recaps.mutations.transaction.atomic", return_value=_mock_atomic()),
    ):
        resp = asyncio.run(
            RecapMutations().recategorize_custom_recap_file(
                _make_info(admin_user), inp
            )
        )

    assert resp.success is True
    assert resp.custom_recap is parent_recap
    assert file_row.file_recap_category is cat_receipts
    assert file_row.updated_by is admin_user
    file_row.save.assert_called_once_with(
        update_fields=["file_recap_category", "updated_by", "updated_at"]
    )
    # Reused existing tenant category instead of duplicating it.
    assert len(cat_store.rows) == 2


def test_unit_staff_creates_new_tenant_category_and_supports_explicit_category_id():
    cat_table = SimpleNamespace(
        id=10, uuid=uuid.uuid4(), tenant_id=1, name="Table setup"
    )
    cat_store = _FakeCategoryStore([cat_table])

    parent_recap = SimpleNamespace(id=51, uuid=uuid.uuid4(), tenant_id=1)
    file_row = SimpleNamespace(
        id=78,
        uuid=uuid.uuid4(),
        custom_recap=parent_recap,
        file_recap_category=cat_table,
        updated_by=None,
        save=MagicMock(),
    )
    staff_user = SimpleNamespace(
        id=2, pk=2, email="staff@example.com", is_authenticated=True
    )

    file_mgr = MagicMock()
    file_mgr.select_for_update.return_value.get.return_value = file_row
    recap_mgr = MagicMock()
    recap_mgr.get.return_value = parent_recap

    # 1) Create new tenant-scoped bucket when categoryName doesn't exist yet.
    inp_new = recap_inputs.RecategorizeCustomRecapFileInput(
        id=str(file_row.uuid), category_name="Store Display", category_id=None
    )
    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "recaps.mutations.RecapMutationService.get_user",
            new=AsyncMock(return_value=staff_user),
        ),
        patch(
            "recaps.mutations.resolve_request_user_access",
            new=AsyncMock(
                return_value=("client", True, False, "staff@example.com")
            ),
        ),
        patch(
            "recaps.mutations._find_custom_recap_file_by_flexible_id",
            return_value=file_row,
        ),
        patch.object(recap_models.FileRecapCategory, "objects", cat_store),
        patch.object(recap_models.CustomRecapFile, "objects", file_mgr),
        patch.object(recap_models.CustomRecap, "objects", recap_mgr),
        patch("recaps.mutations.transaction.atomic", return_value=_mock_atomic()),
    ):
        resp_new = asyncio.run(
            RecapMutations().recategorize_custom_recap_file(
                _make_info(staff_user), inp_new
            )
        )

    assert resp_new.success is True
    assert file_row.file_recap_category.name == "Store Display"
    assert file_row.file_recap_category.tenant_id == 1
    assert len(cat_store.rows) == 2

    # 2) Move back via explicit tenant-scoped categoryId.
    inp_by_id = recap_inputs.RecategorizeCustomRecapFileInput(
        id=str(file_row.id), category_name="Table setup", category_id=str(cat_table.id)
    )
    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "recaps.mutations.RecapMutationService.get_user",
            new=AsyncMock(return_value=staff_user),
        ),
        patch(
            "recaps.mutations.resolve_request_user_access",
            new=AsyncMock(
                return_value=("client", True, False, "staff@example.com")
            ),
        ),
        patch(
            "recaps.mutations._find_custom_recap_file_by_flexible_id",
            return_value=file_row,
        ),
        patch.object(recap_models.FileRecapCategory, "objects", cat_store),
        patch.object(recap_models.CustomRecapFile, "objects", file_mgr),
        patch.object(recap_models.CustomRecap, "objects", recap_mgr),
        patch("recaps.mutations.transaction.atomic", return_value=_mock_atomic()),
    ):
        resp_id = asyncio.run(
            RecapMutations().recategorize_custom_recap_file(
                _make_info(staff_user), inp_by_id
            )
        )

    assert resp_id.success is True
    assert file_row.file_recap_category is cat_table


def test_unit_ambassador_and_brand_clients_and_cross_tenant_are_rejected():
    cat_table = SimpleNamespace(
        id=10, uuid=uuid.uuid4(), tenant_id=1, name="Table setup"
    )
    parent_recap = SimpleNamespace(id=52, uuid=uuid.uuid4(), tenant_id=1)
    file_row = SimpleNamespace(
        id=79,
        uuid=uuid.uuid4(),
        custom_recap=parent_recap,
        file_recap_category=cat_table,
        save=MagicMock(),
    )
    inp = recap_inputs.RecategorizeCustomRecapFileInput(
        id="79", category_name="Receipts", category_id=None
    )

    # 1) Ambassador rejected
    ba_user = SimpleNamespace(id=3, pk=3, email="ba@example.com", is_authenticated=True)
    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "recaps.mutations.RecapMutationService.get_user",
            new=AsyncMock(return_value=ba_user),
        ),
        patch(
            "recaps.mutations.resolve_request_user_access",
            new=AsyncMock(
                return_value=(Role.AMBASSADOR_SLUG, False, False, "ba@example.com")
            ),
        ),
        patch(
            "recaps.mutations._find_custom_recap_file_by_flexible_id",
            return_value=file_row,
        ),
    ):
        resp_ba = asyncio.run(
            RecapMutations().recategorize_custom_recap_file(_make_info(ba_user), inp)
        )
    assert resp_ba.success is False
    assert "authorized" in resp_ba.message.lower()

    # 2) Same-tenant Brand Client rejected
    same_client = SimpleNamespace(
        id=4,
        pk=4,
        email="client@brand.com",
        is_authenticated=True,
        get_tenant=MagicMock(return_value=SimpleNamespace(id=1)),
    )
    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "recaps.mutations.RecapMutationService.get_user",
            new=AsyncMock(return_value=same_client),
        ),
        patch(
            "recaps.mutations.resolve_request_user_access",
            new=AsyncMock(return_value=("client", False, False, "client@brand.com")),
        ),
        patch("recaps.mutations._opens_recap", return_value=True),
        patch("events.distributor_scope.works_shifts_only", return_value=False),
        patch("recaps.mutations.refuse_distributor_write", new=AsyncMock()),
        patch(
            "recaps.mutations._find_custom_recap_file_by_flexible_id",
            return_value=file_row,
        ),
    ):
        resp_same_client = asyncio.run(
            RecapMutations().recategorize_custom_recap_file(
                _make_info(same_client), inp
            )
        )
    assert resp_same_client.success is False
    assert "ignite staff" in resp_same_client.message.lower()

    # 3) Cross-tenant Brand Client rejected without leaking existence
    foreign_client = SimpleNamespace(
        id=5,
        pk=5,
        email="other@brand2.com",
        is_authenticated=True,
        get_tenant=MagicMock(side_effect=Exception("Tenant.DoesNotExist")),
    )
    with (
        patch("utils.db.run_offthread", side_effect=_run_inline),
        patch(
            "recaps.mutations.RecapMutationService.get_user",
            new=AsyncMock(return_value=foreign_client),
        ),
        patch(
            "recaps.mutations.resolve_request_user_access",
            new=AsyncMock(return_value=("client", False, False, "other@brand2.com")),
        ),
        patch(
            "recaps.mutations._find_custom_recap_file_by_flexible_id",
            return_value=file_row,
        ),
    ):
        resp_foreign = asyncio.run(
            RecapMutations().recategorize_custom_recap_file(
                _make_info(foreign_client), inp
            )
        )
    assert resp_foreign.success is False
    assert "not found" in resp_foreign.message.lower()
    assert file_row.save.call_count == 0


def test_unit_invalid_or_cross_tenant_category_and_missing_file_rejected():
    cat_table = SimpleNamespace(
        id=10, uuid=uuid.uuid4(), tenant_id=1, name="Table setup"
    )
    other_tenant_cat = SimpleNamespace(
        id=99, uuid=uuid.uuid4(), tenant_id=2, name="Receipts"
    )
    cat_store = _FakeCategoryStore([cat_table, other_tenant_cat])

    parent_recap = SimpleNamespace(id=53, uuid=uuid.uuid4(), tenant_id=1)
    file_row = SimpleNamespace(
        id=80,
        uuid=uuid.uuid4(),
        custom_recap=parent_recap,
        file_recap_category=cat_table,
        save=MagicMock(),
    )
    admin_user = SimpleNamespace(
        id=1, pk=1, email="ops@igniteproductions.co", is_authenticated=True
    )

    def _run(inp, *, found_file=file_row):
        with (
            patch("utils.db.run_offthread", side_effect=_run_inline),
            patch(
                "recaps.mutations.RecapMutationService.get_user",
                new=AsyncMock(return_value=admin_user),
            ),
            patch(
                "recaps.mutations.resolve_request_user_access",
                new=AsyncMock(
                    return_value=("spark-admin", True, False, "ops@igniteproductions.co")
                ),
            ),
            patch(
                "recaps.mutations._find_custom_recap_file_by_flexible_id",
                return_value=found_file,
            ),
            patch.object(recap_models.FileRecapCategory, "objects", cat_store),
            patch("recaps.mutations.transaction.atomic", return_value=_mock_atomic()),
        ):
            return asyncio.run(
                RecapMutations().recategorize_custom_recap_file(
                    _make_info(admin_user), inp
                )
            )

    # Blank category_name
    r_blank = _run(
        recap_inputs.RecategorizeCustomRecapFileInput(
            id="80", category_name="   ", category_id=None
        )
    )
    assert r_blank.success is False
    assert "required" in r_blank.message.lower()

    # Overlong category_name (>100 chars)
    r_long = _run(
        recap_inputs.RecategorizeCustomRecapFileInput(
            id="80", category_name="a" * 101, category_id=None
        )
    )
    assert r_long.success is False
    assert "100" in r_long.message

    # Cross-tenant category_id (belongs to tenant 2, file belongs to tenant 1)
    r_cross_cat = _run(
        recap_inputs.RecategorizeCustomRecapFileInput(
            id="80", category_name="Receipts", category_id="99"
        )
    )
    assert r_cross_cat.success is False
    assert "not found" in r_cross_cat.message.lower()

    # Missing file
    r_missing = _run(
        recap_inputs.RecategorizeCustomRecapFileInput(
            id="999999", category_name="Receipts", category_id=None
        ),
        found_file=None,
    )
    assert r_missing.success is False
    assert "not found" in r_missing.message.lower()
    assert file_row.save.call_count == 0


# ===========================================================================
# 3. PostgreSQL CI Integration Tests (skipped under local SQLite-in-memory)
# ===========================================================================

if not _IS_SQLITE:
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase

    @pytest.mark.django_db(transaction=True)
    class TestRecategorizeCustomRecapFile(AmbassadorsGraphQLTestCase):
        @pytest.fixture(autouse=True)
        def setup(self, db):
            from config.schema_client import schema_clients

            self.roles = self.setup_default_roles()
            self.schema = schema_clients
            self.endpoint_path = "/api/v1/graphql/clients"
            self.system_user = self.get_system_user()

            self.tenant = self.create_tenant(name="Girl Beer")
            self.other_tenant = self.create_tenant(name="Liquid Death")

            self.spark_admin = self.create_user(
                username="admin-file-recat",
                email="admin-file-recat@test.com",
                role=self.roles["spark_admin"],
            )
            self.staff_user = self.create_user(
                username="staff-file-recat",
                email="staff-file-recat@test.com",
                role=self.roles["client"],
                is_staff=True,
            )
            self.client_user = self.create_user(
                username="client-file-recat",
                email="client-file-recat@test.com",
                role=self.roles["client"],
            )
            self.create_tenanted_user(self.client_user, self.tenant)

            self.ba_user = self.create_user(
                username="ba-file-recat",
                email="ba-file-recat@test.com",
                role=self.roles["ambassador"],
            )

            now = datetime.now(_tz.utc)
            self.event = self.create_event(
                name="Whole Foods Burbank",
                tenant=self.tenant,
                date=now,
                start_time=now,
                end_time=now + timedelta(hours=4),
            )
            self.event_type = self.create_event_type(
                name="Sampling", tenant=self.tenant
            )
            self.template = recap_models.CustomRecapTemplate.objects.create(
                name="GB Template",
                event_type=self.event_type,
                tenant=self.tenant,
                created_by=self.system_user,
            )
            self.file_type = FileType.objects.create(
                name="image", created_by=self.system_user
            )

            self.cat_table = recap_models.FileRecapCategory.objects.create(
                name="Table setup",
                tenant=self.tenant,
                created_by=self.system_user,
            )
            self.cat_receipts = recap_models.FileRecapCategory.objects.create(
                name="Receipts",
                tenant=self.tenant,
                created_by=self.system_user,
            )
            self.other_cat_receipts = recap_models.FileRecapCategory.objects.create(
                name="Receipts",
                tenant=self.other_tenant,
                created_by=self.system_user,
            )

        def _make_recap(self, tenant, event):
            return recap_models.CustomRecap.objects.create(
                name="GB recap",
                approved=False,
                event=event,
                tenant=tenant,
                custom_recap_template=self.template,
                created_by=self.system_user,
                updated_by=self.system_user,
            )

        def _make_file(self, recap, category=None, name="misfiled-receipt.jpg"):
            return recap_models.CustomRecapFile.objects.create(
                name=name,
                url="recaps/receipts/abc/123-receipt.jpg",
                file_type=self.file_type,
                file_recap_category=category,
                custom_recap=recap,
                approved=False,
                created_by=self.system_user,
            )

        @pytest.mark.asyncio
        async def test_staff_moves_file_by_case_insensitive_category_name_and_persists(
            self,
        ):
            recap = await sync_to_async(self._make_recap)(self.tenant, self.event)
            rec_file = await sync_to_async(self._make_file)(
                recap, category=self.cat_table
            )

            relay_id = base64.b64encode(
                f"CustomRecapFile:{rec_file.id}".encode("utf-8")
            ).decode("utf-8")

            result = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {"id": relay_id, "categoryName": "  receipts  ", "categoryId": None},
                self.spark_admin,
                self.endpoint_path,
            )
            assert result.errors is None, f"errored: {result.errors}"
            payload = result.data["recategorizeCustomRecapFile"]
            assert payload["success"] is True, payload

            refreshed = await sync_to_async(
                recap_models.CustomRecapFile.objects.select_related(
                    "file_recap_category", "updated_by"
                ).get
            )(id=rec_file.id)
            assert refreshed.file_recap_category_id == self.cat_receipts.id
            assert refreshed.file_recap_category.name == "Receipts"
            assert refreshed.updated_by_id == self.spark_admin.id

            tenant_receipt_cat_count = await sync_to_async(
                recap_models.FileRecapCategory.objects.filter(
                    tenant=self.tenant, name__iexact="Receipts"
                ).count
            )()
            assert tenant_receipt_cat_count == 1

            files = payload["customRecap"]["customRecapFiles"]
            assert len(files) == 1
            assert files[0]["fileRecapCategory"]["name"] == "Receipts"

        @pytest.mark.asyncio
        async def test_staff_moves_file_by_uuid_and_creates_new_tenant_bucket(self):
            recap = await sync_to_async(self._make_recap)(self.tenant, self.event)
            rec_file = await sync_to_async(self._make_file)(
                recap, category=self.cat_table
            )

            result = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {
                    "id": str(rec_file.uuid),
                    "categoryName": "Store Display",
                    "categoryId": None,
                },
                self.staff_user,
                self.endpoint_path,
            )
            assert result.errors is None, f"errored: {result.errors}"
            payload = result.data["recategorizeCustomRecapFile"]
            assert payload["success"] is True, payload

            refreshed = await sync_to_async(
                recap_models.CustomRecapFile.objects.select_related(
                    "file_recap_category"
                ).get
            )(id=rec_file.id)
            assert refreshed.file_recap_category is not None
            assert refreshed.file_recap_category.name == "Store Display"
            assert refreshed.file_recap_category.tenant_id == self.tenant.id

        @pytest.mark.asyncio
        async def test_ambassador_and_clients_and_cross_tenant_rejected(self):
            recap = await sync_to_async(self._make_recap)(self.tenant, self.event)
            # A brand opens approved recaps only.
            await recap_models.CustomRecap.objects.filter(pk=recap.pk).aupdate(
                approved=True
            )
            rec_file = await sync_to_async(self._make_file)(
                recap, category=self.cat_table
            )

            # Ambassador rejected
            res_ba = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {
                    "id": str(rec_file.id),
                    "categoryName": "Receipts",
                    "categoryId": None,
                },
                self.ba_user,
                self.endpoint_path,
            )
            assert "Ambassador accounts can't" in str(res_ba.errors)

            # Same-tenant client rejected
            res_client = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {
                    "id": str(rec_file.id),
                    "categoryName": "Receipts",
                    "categoryId": None,
                },
                self.client_user,
                self.endpoint_path,
            )
            assert res_client.errors is None
            assert res_client.data["recategorizeCustomRecapFile"]["success"] is False
            assert (
                "ignite staff"
                in res_client.data["recategorizeCustomRecapFile"]["message"].lower()
            )

            # Cross-tenant client rejected without leaking existence
            other_event = await sync_to_async(self.create_event)(
                name="Foreign event",
                tenant=self.other_tenant,
                date=datetime.now(_tz.utc),
            )
            foreign_recap = await sync_to_async(self._make_recap)(
                self.other_tenant, other_event
            )
            foreign_file = await sync_to_async(self._make_file)(
                foreign_recap, category=self.other_cat_receipts
            )
            res_foreign = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {
                    "id": str(foreign_file.id),
                    "categoryName": "Table setup",
                    "categoryId": None,
                },
                self.client_user,
                self.endpoint_path,
            )
            assert res_foreign.errors is None
            assert res_foreign.data["recategorizeCustomRecapFile"]["success"] is False
            assert (
                "not found"
                in res_foreign.data["recategorizeCustomRecapFile"]["message"].lower()
            )

            # Cross-tenant categoryId rejected even for spark_admin
            res_cross_cat = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {
                    "id": str(rec_file.id),
                    "categoryName": "Receipts",
                    "categoryId": str(self.other_cat_receipts.id),
                },
                self.spark_admin,
                self.endpoint_path,
            )
            assert res_cross_cat.errors is None
            assert (
                res_cross_cat.data["recategorizeCustomRecapFile"]["success"] is False
            )

        @pytest.mark.asyncio
        async def test_blank_and_invalid_categories_rejected(self):
            recap = await sync_to_async(self._make_recap)(self.tenant, self.event)
            rec_file = await sync_to_async(self._make_file)(
                recap, category=self.cat_table
            )

            res_blank = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {"id": str(rec_file.id), "categoryName": "   ", "categoryId": None},
                self.spark_admin,
                self.endpoint_path,
            )
            assert res_blank.errors is None
            assert res_blank.data["recategorizeCustomRecapFile"]["success"] is False

            res_missing = await self._execute_mutation_authenticated(
                RECATEGORIZE_CUSTOM_RECAP_FILE_MUTATION,
                {"id": "999999999", "categoryName": "Receipts", "categoryId": None},
                self.spark_admin,
                self.endpoint_path,
            )
            assert res_missing.errors is None
            assert res_missing.data["recategorizeCustomRecapFile"]["success"] is False
