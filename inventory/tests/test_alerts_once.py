"""The daily stock and kit messages: one a day, and none lost."""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone
import pytest

from ambassadors.shift_sms import QuoSendError
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from inventory.models import DemoKitCustody, StorageStockItem
from inventory.service import _send_kit_return_notice, _send_low_stock_alert
from utils.tests.db_drop import end_this_connection

EMAIL = "utils.mailer.Mailer.send_now"
TEXT = "ambassadors.shift_sms.send_quo_sms"


def _no_answer():
    error = OSError("no answer")
    setattr(error, "may_have_gone_out", True)
    return error


@pytest.mark.django_db(transaction=True)
class TestInventoryMessagesOnce(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        settings.CHECKIN_HOURS_NOTIFY_EMAILS = ["ops@example.test"]
        settings.SHIFT_SMS_ENABLED = True
        settings.QUO_API_KEY = "test"
        settings.QUO_FROM_NUMBER = "+15125550100"
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Kit Brand")
        ba = self.create_ambassador(
            user=self.create_user("kit-ba", "kit-ba@shopper-test.co", roles["ambassador"]),
            phone="5125550199",
        )
        self.kit = DemoKitCustody.objects.create(
            tenant=self.tenant,
            kit_code="KIT-1",
            kit_name="Table",
            status=DemoKitCustody.STATUS_WITH_BA,
            ambassador=ba,
            return_due_at=timezone.localdate() - timedelta(days=2),
        )

    def _stock(self, **values):
        return StorageStockItem.objects.create(
            tenant=self.tenant, market="Austin, TX", sku_label="Lime",
            quantity_on_hand=1, low_stock_threshold=5, **values,
        )

    def _daily_job(self, email=True, text="id-1"):
        """Run the job; return how many emails and texts were handed over."""
        def error(value):
            return value if isinstance(value, Exception) else None

        with (
            mock.patch(EMAIL, side_effect=error(email), return_value=email) as emails,
            mock.patch(TEXT, side_effect=error(text), return_value=text) as texts,
        ):
            call_command("send_inventory_ops_alerts", stdout=StringIO())
        return emails.call_count, texts.call_count

    def test_a_late_kit_is_asked_for_once_a_day(self):
        assert self._daily_job() == (1, 1)
        assert self._daily_job() == (0, 0)
        with mock.patch(
            "utils.send_once.timezone.now", return_value=timezone.now() + timedelta(days=1)
        ):
            assert self._daily_job() == (1, 1)

    def test_a_notice_that_did_not_go_out_is_sent_by_the_next_run(self):
        refused = QuoSendError("Quo returned 400", status=400)
        assert self._daily_job(email=False, text=refused) == (1, 1)
        assert self._daily_job() == (1, 1)

    @pytest.mark.parametrize(
        "email, text",
        [(_no_answer(), QuoSendError("no", status=400)), (False, TimeoutError()), (True, TimeoutError())],
    )
    def test_a_notice_that_may_have_gone_out_is_not_repeated(self, email, text):
        assert self._daily_job(email=email, text=text) == (1, 1)
        assert self._daily_job() == (0, 0)

    def test_a_person_can_always_ask_again(self):
        self._daily_job()
        with mock.patch(EMAIL, return_value=True), mock.patch(TEXT, return_value="id"):
            assert _send_kit_return_notice(self.kit) is True
            assert _send_kit_return_notice(self.kit) is True
        assert self._daily_job() == (0, 0)

    def test_two_runs_that_both_read_the_item_send_one_stock_alert(self):
        stock = self._stock()
        first, second = (StorageStockItem.objects.get(pk=stock.pk) for _ in range(2))
        with mock.patch(EMAIL, return_value=True) as send:
            assert _send_low_stock_alert(first) is True
            assert _send_low_stock_alert(second) is False
        assert send.call_count == 1

    def test_a_refused_stock_alert_leaves_the_item_as_it_was(self):
        before = timezone.now() - timedelta(days=3)
        stock = self._stock(last_low_stock_alert_at=before)
        with mock.patch(EMAIL, return_value=False):
            assert _send_low_stock_alert(stock) is False
        stock.refresh_from_db()
        assert stock.last_low_stock_alert_at == before
        with mock.patch(EMAIL, side_effect=_no_answer()):
            _send_low_stock_alert(stock)
        stock.refresh_from_db()
        assert stock.last_low_stock_alert_at > before

    def test_a_refused_stock_alert_is_not_lost_when_the_database_drops(self):
        stock = self._stock()

        def refuse():
            end_this_connection()
            return False

        with mock.patch(EMAIL, side_effect=refuse):
            assert _send_low_stock_alert(stock) is False
        stock.refresh_from_db()
        assert stock.last_low_stock_alert_at is None
