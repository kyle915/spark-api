"""The daily job that emails saved reports: each one once, whatever happens to the rest."""

import io
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from pilot.envelopes import SavedViewDigestMailer
from pilot.models import SavedReportView
from pilot.saved_views import send_saved_report_view_digest
from utils.abuse.models import AuditLogEntry
from utils.tests.client_access_base import ClientAccessCase


@pytest.mark.django_db(transaction=True)
class TestSavedViewDigestJob(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _views(self, _brands):
        self.sent, self.answers = [], {}
        self.views = {
            name: SavedReportView.objects.create(
                tenant=self.brand_a,
                name=name,
                recipient_emails=f"{name}@shop.test",
                schedule_enabled=True,
                schedule_day_of_week=timezone.localdate().weekday(),
            )
            for name in ("one", "two", "three")
        }

        def keep(mailer):
            self.sent.append(mailer.view_name)
            answer = self.answers.get(mailer.view_name, True)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        report = {"rows": [{}], "total_visits": 1}
        with patch.object(SavedViewDigestMailer, "send_now", keep), patch(
            "pilot.saved_views.build_weekly_buyer_store_report", return_value=report
        ), patch("pilot.saved_views.export_weekly_buyer_report_csv", return_value="a"):
            yield

    def _run(self):
        """What the job handed to the mail service, and its error."""
        self.sent.clear()
        try:
            call_command("send_saved_view_digests", stdout=io.StringIO())
        except CommandError as exc:
            return sorted(self.sent), str(exc)
        return sorted(self.sent), ""

    def _status(self, name):
        view = self.views[name]
        view.refresh_from_db()
        return view.last_send_status, view.last_send_error

    @pytest.mark.parametrize("answer", [ValueError("bad address"), False])
    def test_a_refused_report_does_not_stop_the_rest(self, answer):
        self.answers = {"one": answer}
        sent, error = self._run()
        assert sent == ["one", "three", "two"]
        assert "sent=2" in error and "failed=1" in error
        status, note = self._status("one")
        # The brand reads this one, so it does not quote the error.
        assert status == "failed" and note and "bad address" not in note
        assert self._status("two") == ("sent", "")
        self.answers = {}
        assert self._run() == (["one"], "")
        assert self._run() == ([], "")

    def test_a_report_without_an_answer_is_sent_again_as_the_same_one(self, caplog):
        no_answer = TimeoutError("no answer")
        setattr(no_answer, "may_have_gone_out", True)
        self.answers = {"two": no_answer}
        sent, error = self._run()
        assert sent == ["one", "three", "two"]
        assert "failed=1" in error
        # An error is what staff are emailed about.
        assert [r for r in caplog.records if r.levelname == "ERROR"]
        status, note = self._status("two")
        assert status == "failed" and "may not have arrived" in note
        # Google starts the job again after a minute. That the mail service takes
        # it for the same email is tested in utils/tests/test_send_once.py.
        self.answers = {}
        assert self._run() == (["two"], "")
        assert self._status("two") == ("sent", "")
        assert self._run() == ([], "")
        [entry] = AuditLogEntry.objects.filter(operation__startswith=f"{self.views['two'].pk}:")
        assert entry.params["unsure_since"]

    def test_a_run_that_stopped_while_sending_does_not_send_it_again(self):
        self.answers = {name: KeyboardInterrupt() for name in self.views}
        with pytest.raises(KeyboardInterrupt):
            self._run()
        [started] = self.sent
        self.answers = {}
        assert self._run() == (sorted({"one", "two", "three"} - {started}), "")
        assert self._status(started)[0] == "sent"
        assert self.views[started].last_sent_at is not None
        # A person who presses Send gets it all the same.
        for _again in range(2):
            res = send_saved_report_view_digest(self.views[started], force=True)
            assert res["status"] == "sent"
