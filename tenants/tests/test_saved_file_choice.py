"""The pictures on accounts, brands and products: which files can be saved, and
which stored values get a link."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model

from academy.models import TrainingHub, TrainingResource
from ambassadors.checkin_web import _brand_image_url
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import Product, ProductType
from recaps.share_render import _tenant_logo_url
from tenants.models import Tenant
from tenants.types import _tenant_image_url
from utils.tests.media_links import STORE, old_link, opens_now, turn_on
from utils.uploaded_files import FILE_REFUSED, upload_name

User = get_user_model()

REGISTER = """
mutation Register($input: %sRegisterInput!) {
  register(input: $input) { success message }
}
"""
ME = "query { me { email image } }"
CREATE_USER = """
mutation Create($input: CreateUserInput!) { createUser(input: $input) { success message } }
"""
UPDATE_USER = """
mutation Update($input: UpdateUserInput!) { updateUser(input: $input) { success message } }
"""
CREATE_TENANT = """
mutation Create($input: CreateTenantInput!) {
  createTenant(input: $input) { success message tenant { image } }
}
"""
UPDATE_TENANT = """
mutation Update($input: UpdateTenantInput!) {
  updateTenant(input: $input) { success message tenant { image } }
}
"""
CREATE_PRODUCT = """
mutation Create($input: CreateProductInput!) {
  createProduct(input: $input) { success message product { image } }
}
"""
UPDATE_PRODUCT = """
mutation Update($input: UpdateProductInput!) {
  updateProduct(input: $input) { success message product { image } }
}
"""
DELETE_PRODUCT = """
mutation Delete($input: DeleteProductInput!) {
  deleteProduct(input: $input) { success message }
}
"""


def _ways_to_type(key):
    """A stored file named by its key, its old address and a link that ended."""
    return [key, STORE + key, old_link(key)]


@pytest.mark.django_db(transaction=True)
class TestSavedFileChoice(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_ambassador import schema_ambassador
        from config.schema_client import schema_clients
        from config.schema_mobile import schema_mobile
        from config.schema_spark import schema_spark

        turn_on(settings)
        self.schemas = {
            "ambassadors": schema_ambassador,
            "clients": schema_clients,
            "mobile": schema_mobile,
            "spark": schema_spark,
        }
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Mine Brand", slug="mine-brand")
        self.member = self.create_user("member@mine.test", "member@mine.test", roles["client"])
        self.create_tenanted_user(self.member, self.tenant)
        self.mate = self.create_user("mate@mine.test", "mate@mine.test", roles["client"])
        self.create_tenanted_user(self.mate, self.tenant)
        self.admin = self.create_user("boss@staff.test", "boss@staff.test", roles["spark_admin"])
        self.product_type = ProductType.objects.create(
            name="Can", tenant=self.tenant, created_by=self.admin
        )

    async def _run(self, endpoint, query, variables=None, user=None):
        self.schema = self.schemas[endpoint]
        result = await self._execute_mutation(
            query, variables or {}, f"/api/v1/graphql/{endpoint}", user=user
        )
        assert not result.errors, result.errors
        return next(iter(result.data.values()))

    async def _saved(self, model, pk):
        row = await sync_to_async(model.objects.get)(pk=pk)
        return row.image.name if row.image else None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "kind", "extra"),
        [
            ("clients", "Client", {"role": "CLIENT"}),
            ("ambassadors", "Ambassador", {"role": "AMBASSADOR"}),
            ("mobile", "Ambassador", {"role": "AMBASSADOR"}),
        ],
    )
    async def test_sign_up_stores_no_picture(self, endpoint, kind, extra):
        for number, typed in enumerate(
            [
                *_ways_to_type("documents/w9.pdf"),
                *_ways_to_type("users/other.jpg"),
                upload_name(self.member.pk, "users", ".jpg"),
                None,
            ]
        ):
            email = f"new{number}@{endpoint}.test"
            answer = await self._run(
                endpoint,
                REGISTER % kind,
                {
                    "input": {
                        "firstName": "Nia",
                        "email": email,
                        "password1": "testpass123",
                        "password2": "testpass123",
                        "image": typed,
                        **extra,
                    }
                },
            )
            assert answer["success"], answer
            user: Any = await sync_to_async(User.objects.get)(email=email)
            assert not user.image

    @pytest.mark.asyncio
    @pytest.mark.parametrize("endpoint", ["clients", "spark"])
    async def test_own_picture_opens_only_from_the_picture_folders(self, endpoint):
        async def shown(stored):
            self.member.image = stored
            await sync_to_async(self.member.save)()
            return (await self._run(endpoint, ME, user=self.member))["image"]

        for key in ("users/me.jpg", "uploads/me.jpg", "ba/headshot/me.jpg"):
            assert opens_now(await shown(key)) == key
        assert opens_now(await shown(STORE + "users/me.jpg")) == "users/me.jpg"
        for key in ("documents/w9.pdf", "ba/resume/cv.pdf", "recaps/exports/all.xlsx"):
            for stored in (key, STORE + key):
                assert await shown(stored) is None

    @pytest.mark.asyncio
    async def test_a_member_saves_only_their_own_new_upload(self):
        mine = upload_name(self.member.pk, "uploads", ".jpg")
        target = {"uuid": str(self.mate.uuid), "tenantId": str(self.tenant.id)}
        refused = [
            *_ways_to_type("documents/w9.pdf"),
            *_ways_to_type("uploads/someone.jpg"),
            upload_name(self.mate.pk, "uploads", ".jpg"),
            upload_name(self.member.pk, "documents", ".jpg"),
            "https://elsewhere.example/me.jpg",
        ]
        with patch("tenants.mutations.delete_blob") as delete:
            for typed in refused:
                answer = await self._run(
                    "spark", UPDATE_USER, {"input": {**target, "image": typed}}, self.member
                )
                assert answer == {"success": False, "message": FILE_REFUSED}
            assert await self._saved(User, self.mate.pk) in (None, "")

            answer = await self._run(
                "spark", UPDATE_USER, {"input": {**target, "image": mine}}, self.member
            )
            assert answer["success"], answer
            assert await self._saved(User, self.mate.pk) == mine
            # The page sends the saved value back with the other fields.
            answer = await self._run(
                "spark",
                UPDATE_USER,
                {"input": {**target, "firstName": "Max", "image": STORE + mine}},
                self.admin,
            )
            assert answer["success"], answer
            assert await self._saved(User, self.mate.pk) == mine
        delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_new_account_gets_only_an_uploaded_picture(self):
        def fields(email, image):
            return {
                "input": {
                    "firstName": "Nia",
                    "email": email,
                    "password1": "testpass123",
                    "password2": "testpass123",
                    "role": "CLIENT",
                    "tenantId": str(self.tenant.id),
                    "image": image,
                }
            }

        for typed in (*_ways_to_type("documents/w9.pdf"), "uploads/someone.jpg"):
            answer = await self._run(
                "spark", CREATE_USER, fields("no@mine.test", typed), self.member
            )
            assert answer == {"success": False, "message": FILE_REFUSED}
        mine = upload_name(self.member.pk, "uploads", ".jpg")
        answer = await self._run("spark", CREATE_USER, fields("yes@mine.test", mine), self.member)
        assert answer["success"], answer
        user: Any = await sync_to_async(User.objects.get)(email="yes@mine.test")
        assert user.image.name == mine

    @pytest.mark.asyncio
    async def test_the_old_picture_is_deleted_only_when_nothing_uses_it(self):
        target = {"uuid": str(self.mate.uuid), "tenantId": str(self.tenant.id)}

        async def deleted_after(old):
            await sync_to_async(User.objects.filter(pk=self.mate.pk).update)(image=old)
            new = upload_name(self.member.pk, "uploads", ".jpg")
            with patch("tenants.mutations.delete_blob") as delete:
                answer = await self._run(
                    "spark", UPDATE_USER, {"input": {**target, "image": new}}, self.member
                )
            assert answer["success"], answer
            return [call.args[0] for call in delete.call_args_list]

        assert await deleted_after("users/old.jpg") == ["users/old.jpg"]
        assert await deleted_after(STORE + "uploads/old.jpg") == ["uploads/old.jpg"]
        for old in ("documents/w9.pdf", "products/can.png", STORE + "recaps/a.jpg"):
            assert await deleted_after(old) == []

        await sync_to_async(Product.objects.create)(
            name="Can", tenant=self.tenant, product_type=self.product_type,
            created_by=self.admin, image="uploads/shared.jpg",
        )
        assert await deleted_after("uploads/shared.jpg") == []
        await sync_to_async(User.objects.filter(pk=self.admin.pk).update)(
            image=STORE + "users/two%20people.jpg"
        )
        assert await deleted_after("users/two people.jpg") == []

    @pytest.mark.asyncio
    async def test_brand_logo(self):
        logo = upload_name(self.admin.pk, "tenant-logos", ".png")
        for query, extra in (
            (CREATE_TENANT, {"name": "New Brand"}),
            (UPDATE_TENANT, {"id": str(self.tenant.id)}),
        ):
            for typed in _ways_to_type("documents/w9.pdf"):
                answer = await self._run(
                    "spark", query, {"input": {**extra, "image": typed}}, self.admin
                )
                assert not answer["success"] and FILE_REFUSED in answer["message"]
            answer = await self._run(
                "spark", query, {"input": {**extra, "image": logo}}, self.admin
            )
            assert opens_now(answer["tenant"]["image"]) == logo

        await sync_to_async(Tenant.objects.filter(pk=self.tenant.pk).update)(
            image="documents/w9.pdf"
        )
        answer = await self._run(
            "spark", UPDATE_TENANT, {"input": {"id": str(self.tenant.id)}}, self.admin
        )
        assert answer["tenant"]["image"] is None

    @pytest.mark.parametrize("saved", ["%s", STORE + "%s"])
    def test_an_older_brand_logo_opens(self, saved):
        """The first upload pages put logos right under tenants/."""
        logo = "tenants/1794433508781_logo.svg"
        self.tenant.image = saved % logo
        self.tenant.save()
        for read in (_tenant_image_url, _brand_image_url, _tenant_logo_url):
            assert opens_now(read(self.tenant)) == logo

    @pytest.mark.asyncio
    async def test_product_picture(self):
        fields = {
            "name": "Peach",
            "productTypeId": str(self.product_type.id),
            "tenantId": str(self.tenant.id),
        }
        refused = [
            *_ways_to_type("documents/w9.pdf"),
            *_ways_to_type("products/other-brand.png"),
            "https://elsewhere.example/can.png",
        ]
        for typed in refused:
            answer = await self._run(
                "clients", CREATE_PRODUCT, {"input": {**fields, "image": typed}}, self.member
            )
            assert not answer["success"] and answer["message"] == FILE_REFUSED
        assert not await sync_to_async(Product.objects.filter(name="Peach").exists)()

        mine = upload_name(self.member.pk, "products", ".png")
        answer = await self._run(
            "clients", CREATE_PRODUCT, {"input": {**fields, "image": mine}}, self.member
        )
        assert opens_now(answer["product"]["image"]) == mine
        product = await sync_to_async(Product.objects.get)(name="Peach")

        fields["id"] = str(product.id)
        with patch("events.mutations.delete_blob") as delete:
            for typed in refused:
                answer = await self._run(
                    "clients", UPDATE_PRODUCT, {"input": {**fields, "image": typed}}, self.member
                )
                assert not answer["success"] and answer["message"] == FILE_REFUSED
            # A saved picture can be sent back, by whoever edits the product.
            answer = await self._run(
                "clients", UPDATE_PRODUCT, {"input": {**fields, "image": STORE + mine}}, self.mate
            )
            assert opens_now(answer["product"]["image"]) == mine
            delete.assert_not_called()

            new = upload_name(self.mate.pk, "products", ".png")
            answer = await self._run(
                "clients", UPDATE_PRODUCT, {"input": {**fields, "image": new}}, self.mate
            )
            assert opens_now(answer["product"]["image"]) == new
            delete.assert_called_once_with(mine)

        # A file named on a product before this check is neither shown nor deleted.
        await sync_to_async(Product.objects.filter(pk=product.pk).update)(
            image="documents/w9.pdf"
        )
        answer = await self._run(
            "clients", UPDATE_PRODUCT, {"input": fields}, self.member
        )
        assert answer["product"]["image"] is None
        with patch("events.mutations.delete_blob") as delete:
            answer = await self._run(
                "clients", DELETE_PRODUCT, {"input": {"id": str(product.id)}}, self.member
            )
        assert answer["success"], answer
        delete.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "written"),
        [
            ("plain.png", ["plain.png"]),
            # As our own addresses were written, then as other pages write them.
            ("Can (1).png", ["Can%20(1).png", "Can%20%281%29.png"]),
            ("Bob's can.png", ["Bob's%20can.png", "Bob%27s%20can.png"]),
            ("A&B+c@d.png", ["A&B+c@d.png", "A%26B%2bc%40d.png"]),
            ("caf\u00e9 (2).png", ["caf%C3%A9%20(2).png", "caf\u00e9%20(2).png"]),
        ],
    )
    async def test_a_picture_on_another_brands_page_is_not_deleted(self, name, written):
        key = f"products/{name}"

        def _page():
            other = self.create_tenant(name="Other Brand", slug="other-brand")
            hub = TrainingHub.objects.create(tenant=other, title="Guide", code="OTH-1")
            return TrainingResource.objects.create(hub=hub, title="t", kind="link")

        async def deleted():
            """What deleting a product with this picture deletes from the store."""
            product = await sync_to_async(Product.objects.create)(
                name="Can", tenant=self.tenant, product_type=self.product_type,
                created_by=self.admin, image=key,
            )
            with patch("events.mutations.delete_blob") as delete:
                answer = await self._run(
                    "clients", DELETE_PRODUCT, {"input": {"id": str(product.id)}}, self.member
                )
            assert answer["success"], answer
            return [call.args[0] for call in delete.call_args_list]

        page = await sync_to_async(_page)()
        for page.url in (*(STORE + f"products/{form}" for form in written), old_link(key)):
            await sync_to_async(page.save)()
            assert await deleted() == [], page.url
        page.url = STORE + "products/another.png"
        await sync_to_async(page.save)()
        assert await deleted() == [key]
