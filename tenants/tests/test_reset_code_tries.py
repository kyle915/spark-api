"""How often a password reset code may be tried, and one sign-in per request."""

import uuid
from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from tenants.models import PasswordResetCode

RESET = (
    'resetPasswordWithCode(input: {email: "%s", code: "%s", '
    'password1: "N3w-pass-phrase", password2: "N3w-pass-phrase"}) { success }'
)


@pytest.mark.django_db(transaction=True)
class TestResetCodeTries(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def _account(self, db):
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        roles = self.setup_default_roles()
        self.person = self.create_user(
            role=roles["client"],
            username=f"reset-{uuid.uuid4().hex[:8]}",
            email=f"reset-{uuid.uuid4().hex[:8]}@brand.test",
        )

    async def _try(self, *codes):
        body = " ".join(
            f"g{i}: " + RESET % (self.person.email, code) for i, code in enumerate(codes)
        )
        result = await self._execute_mutation(
            "mutation { %s }" % body, {}, self.endpoint_path
        )
        return any(answer["success"] for answer in (result.data or {}).values())

    async def _new_code(self, code="4821"):
        return await PasswordResetCode.objects.acreate(
            user=self.person,
            code=code,
            expires_at=timezone.now() + timedelta(minutes=15),
        )

    @pytest.mark.asyncio
    async def test_the_right_code_works_on_the_fifth_try(self):
        await self._new_code()
        for _ in range(4):
            assert not await self._try("0000")
        assert await self._try("4821")
        await sync_to_async(self.person.refresh_from_db)()
        assert await sync_to_async(self.person.check_password)("N3w-pass-phrase")

    @pytest.mark.asyncio
    async def test_a_code_stops_after_five_wrong_tries_and_a_new_one_works(self):
        code = await self._new_code()
        for _ in range(5):
            assert not await self._try("0000")
        assert not await self._try("4821")
        await sync_to_async(code.refresh_from_db)()
        assert code.is_used
        await self._new_code("7315")
        assert await self._try("7315")

    @pytest.mark.asyncio
    async def test_one_sign_in_action_per_request(self):
        await self._new_code()
        assert not await self._try("0000", "1111", "4821")
        assert await self._try("4821")
