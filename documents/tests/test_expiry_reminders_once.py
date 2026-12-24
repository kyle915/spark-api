"""The daily document reminders: one a day each, none lost, no dead links."""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone
import pytest

from academy.models import BrandCertification, TrainingHub
from ambassadors.models import AmbassadorEvent
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from documents.models import AmbassadorDocument, DocumentStatus, DocumentType

EMAIL = "utils.mailer.Mailer.send_now"


@pytest.mark.django_db(transaction=True)
class TestExpiryRemindersOnce(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Paperwork Brand")
        self.ba = self.create_ambassador(
            user=self.create_user("paper-ba", "paper-ba@shopper-test.co", roles["ambassador"])
        )
        yield
        cache.clear()

    def _document(self):
        return AmbassadorDocument.objects.create(
            ambassador=self.ba,
            doc_type=DocumentType.ALCOHOL_CERT,
            status=DocumentStatus.ACTIVE,
            expires_on=timezone.now().date() + timedelta(days=7),
        )

    def _certificate(self):
        hub = TrainingHub.objects.create(tenant=self.tenant, code="PB-1", title="Training")
        return BrandCertification.objects.create(
            tenant=self.tenant,
            hub=hub,
            ambassador=self.ba,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def _shift(self):
        event = self.create_event(name="Store 1", tenant=self.tenant, date=timezone.now())
        event.start_time = timezone.now() + timedelta(hours=30)
        event.save(update_fields=["start_time"])
        return AmbassadorEvent.objects.create(
            ambassador=self.ba, event=event, tenant=self.tenant, is_approved=True,
            created_by=self.get_system_user(),
        )

    def _run(self, answer=True):
        """Run the job; return the text of each email handed over."""
        bodies = []

        def send(mailer):
            bodies.append(mailer.envelope().html)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch(EMAIL, autospec=True, side_effect=send):
            call_command("send_document_expiry_reminders", stdout=StringIO())
        return bodies

    @pytest.mark.parametrize("kind", ["_document", "_certificate", "_shift"])
    def test_each_reminder_goes_out_once_and_is_not_lost(self, kind):
        getattr(self, kind)()
        assert len(self._run(answer=False)) == 1
        assert len(self._run(answer=OSError("could not connect"))) == 1
        assert len(self._run()) == 1
        cache.clear()
        assert self._run() == []

    @pytest.mark.parametrize("kind", ["_document", "_certificate", "_shift"])
    def test_a_reminder_that_may_have_gone_out_is_not_repeated(self, kind):
        getattr(self, kind)()
        no_answer = OSError("no answer")
        setattr(no_answer, "may_have_gone_out", True)
        assert len(self._run(answer=no_answer)) == 1
        cache.clear()
        assert self._run() == []

    def test_an_expiry_notice_comes_back_the_next_day(self):
        self._document()
        self._run()
        with mock.patch(
            "documents.management.commands.send_document_expiry_reminders.timezone.now",
            return_value=timezone.now() + timedelta(days=1),
        ):
            assert len(self._run()) == 1

    def test_no_reminder_asks_for_a_sign_in_or_a_missing_page(self):
        self._document()
        self._shift()
        for body in self._run():
            assert "775-406-0435" in body
            assert "/onboarding" not in body
            assert "in Spark" not in body
