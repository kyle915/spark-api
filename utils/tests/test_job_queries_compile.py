"""The queries of the scheduled jobs name real fields. Runs without a database."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from django.db.models import QuerySet
import pytest

from ambassadors.models import Ambassador, AmbassadorEvent, Attendance, ShiftSms
from ambassadors.shift_sms import _recap_candidates, unchanged
from digest.models import from_next_brand
from events.event_confirmations import due_reminders
from events.models import Event
from inventory.models import StorageStockItem
from inventory.service import _send_low_stock_alert
from jobboard.release import user_of
from recaps.models import RetailerProposal
from recaps.retailer_proposals import give_up_on_event
from staffing.cascade import evaluate_noshow_cascades
from staffing.late_shifts import late_people
from staffing.models import NoShowCascadeAlert
from tenants.models import Tenant
from utils.abuse.models import AuditLogEntry
from utils.send_once import entries_for
from utils.tests.compiled import compiled_queries, sql_of

NOW = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)


def _tables(asked):
    return {sql.split('FROM "')[1].split('"')[0] for sql in asked if 'FROM "' in sql}


def test_the_message_ledger():
    sql = sql_of(entries_for("late_shift_email", "1:2", 3).query)
    assert "operation" in sql and "tenant_id" in sql and "DESC" in sql


def test_event_confirmation_reminders():
    with compiled_queries() as asked:
        assert due_reminders(NOW) == []
    sends, confirmations = asked
    assert "deleted_at" in confirmations and "slug" in confirmations
    assert "attempts" in sends and "last_error" in sends


def test_the_next_brand():
    with compiled_queries() as asked:
        assert from_next_brand("some-job", [3, 1]) == [1, 3]
    assert ['"last_detail"' in sql for sql in asked] == [True]


def test_late_ambassadors():
    booking = AmbassadorEvent(
        pk=1,
        ambassador=Ambassador(pk=4, phone="5125550101"),
        event=Event(pk=2, tenant=Tenant(pk=3), start_time=NOW - timedelta(hours=1)),
    )
    with compiled_queries({AmbassadorEvent: [booking]}) as asked:
        # Its other queries are asked about this one booking.
        with mock.patch("staffing.late_shifts.booked_shifts", return_value=[]):
            evaluate_noshow_cascades(now=NOW, dry_run=True)
    assert "[ARCHIVED]" not in asked[0] and "UPPER" in asked[0].upper()
    assert _tables(asked) == {
        AmbassadorEvent._meta.db_table,
        Attendance._meta.db_table,
        NoShowCascadeAlert._meta.db_table,
        AuditLogEntry._meta.db_table,
    }


def test_who_did_not_come():
    with compiled_queries({AuditLogEntry: ["2:4:2026-12-28"], Ambassador: [(4, "")]}) as asked:
        assert late_people(NOW) == {(4, 2)}
    assert len(asked) == 3 and all(asked)


def test_low_stock(settings):
    settings.CHECKIN_HOURS_NOTIFY_EMAILS = ["staff@shopper-test.co"]
    item = StorageStockItem(pk=5, tenant=Tenant(pk=3), low_stock_threshold=9)
    with (
        compiled_queries({StorageStockItem: [item]}) as asked,
        mock.patch("utils.mailer.Mailer.send_now", return_value=False),
    ):
        assert _send_low_stock_alert(item) is False
    stamped, taken_back = [sql for sql in asked if sql.startswith("UPDATE")]
    assert "last_low_stock_alert_at" in stamped.split("WHERE")[1]
    assert "last_low_stock_alert_at" in taken_back.split("WHERE")[1]


def test_who_gave_a_shift_up():
    assert '"user_id"' in sql_of(user_of(7).query)


def test_store_suggestions_that_failed():
    event = SimpleNamespace(id=2, tenant_id=3)
    with mock.patch.object(QuerySet, "get_or_create", autospec=True) as store:
        give_up_on_event(event, ValueError("no"))
    [queryset] = store.call_args.args
    asked = dict(store.call_args.kwargs)
    values = asked.pop("defaults")
    assert '"event_id"' in sql_of(queryset.filter(**asked).query)
    assert RetailerProposal(**asked, **values).reason == "Could not be checked: ValueError"


def test_shifts_that_owe_a_recap():
    with (
        compiled_queries({Attendance: [(4, 2)]}) as asked,
        mock.patch("ambassadors.attendance_hours.clock_facts", return_value={}),
    ):
        assert list(_recap_candidates(NOW)) == []
    [events] = [sql for sql in asked if f'FROM "{Event._meta.db_table}"' in sql]
    assert '"code"' in events  # the state and the time zone come along


@pytest.mark.parametrize("fields", [("status",), ("status", "attempts"), ("created_at",)])
def test_a_text_no_other_run_has_touched(fields):
    row = ShiftSms(pk=9, status=ShiftSms.STATUS_RETRY, attempts=2, created_at=NOW)
    where = sql_of(unchanged(row, *fields).query).split("WHERE")[1]
    assert all(f'"{field}"' in where for field in fields)
