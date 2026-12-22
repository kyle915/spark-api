"""Chat has two sides: the ambassador and Ignite staff. A brand is neither."""

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from chats.models import ChatMessage, ChatThread
from utils.tests.client_access_base import ClientAccessCase

THREAD = "uuid ambassadorUuid ambassadorName messages { body senderName }"
THREADS = "query { chatThreads { %s } }" % THREAD
UNREAD = "query { chatUnreadCount }"
RECIPIENTS = """query R($tenantId: ID, $q: String) {
  chatRecipientAmbassadors(tenantId: $tenantId, q: $q) { id uuid name email }
}"""
OPEN = """mutation O($uuid: String) {
  openChatThread(input: { ambassadorUuid: $uuid }) { %s }
}""" % THREAD
SEND = """mutation S($uuid: String!) {
  sendChatMessage(input: { threadUuid: $uuid, body: "hi" }) { body }
}"""
READ = "mutation M($uuid: String!) { markChatThreadRead(input: { threadUuid: $uuid }) }"


@pytest.mark.django_db(transaction=True)
class TestChatAccess(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _thread(self, _brands):
        self.create_tenanted_user(self.staff, self.brand_a)
        self.thread = ChatThread.objects.create(
            tenant=self.brand_a, ambassador=self.ba, kind=ChatThread.KIND_GENERAL,
            created_by=self.staff,
        )
        ChatMessage.objects.create(
            thread=self.thread, sender=self.ba_user, sender_is_ambassador=True,
            body="Running late, my kid is sick",
        )

    async def _error(self, user, query, **variables):
        user = await sync_to_async(type(user).objects.get)(pk=user.pk)
        result = await self._execute_mutation(
            query, variables, self.endpoint_path, user=user
        )
        return str(result.errors[0].message) if result.errors else None

    @pytest.mark.asyncio
    async def test_lists_are_staff_only(self):
        await self.assert_private(THREADS, "chatThreads", [])
        await self.assert_private(UNREAD, "chatUnreadCount", 0)
        await self.assert_private(
            RECIPIENTS, "chatRecipientAmbassadors", [],
            tenantId=to_base64("TenantType", self.brand_a.id),
        )
        assert len((await self.ask(self.ba_user, THREADS))["chatThreads"]) == 1

    @pytest.mark.asyncio
    async def test_a_brand_login_cannot_open_an_ambassadors_thread(self):
        for user in self.clients():
            for query, uuid in (
                (OPEN, self.ba.uuid), (SEND, self.thread.uuid), (READ, self.thread.uuid),
            ):
                error = await self._error(user, query, uuid=str(uuid))
                assert error == (
                    "Distributor accounts have read-only access."
                    if user == self.distributor_user
                    else "Chat is for Ignite staff and ambassadors."
                ), user.email
        assert await ChatMessage.objects.acount() == 1
        assert not await ChatMessage.objects.filter(
            read_by_admin_at__isnull=False
        ).aexists()

        for user in (self.staff, self.ba_user):
            data = await self.ask(user, OPEN, uuid=str(self.ba.uuid))
            assert data["openChatThread"]["uuid"] == str(self.thread.uuid)
            assert await self._error(user, SEND, uuid=str(self.thread.uuid)) is None

    @pytest.mark.asyncio
    async def test_a_brand_login_that_also_worked_a_demo(self):
        """Has an ambassador record, so the brand's threads were all theirs."""
        def _worked():
            self._book(self.create_ambassador(self.client_a), self.event_1, approved=True)

        await sync_to_async(_worked)()
        assert (await self.ask(self.client_a, THREADS))["chatThreads"] == []
        assert (await self.ask(self.client_a, UNREAD))["chatUnreadCount"] == 0
