"""The monthly snapshot of a month that has recaps, for every brand that asked."""

import io
import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from events.models import Event, Product, ProductType, RequestType
from pilot import executive_snapshot
from pilot.envelopes import ExecutiveSnapshotMailer
from pilot.models import ExecutiveSnapshotConfig
from recaps import models
from utils.tests.client_access_base import ClientAccessCase

MONTH = "2026-03"


@pytest.mark.django_db(transaction=True)
class TestExecutiveSnapshotMonth(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _month(self, _brands):
        self.sent: list[ExecutiveSnapshotMailer] = []
        Event.objects.update(date=datetime(2026, 3, 12, 18, tzinfo=timezone.utc))
        # Only store demos are in the rate the stores are ranked by.
        RequestType.objects.filter(tenant__in=(self.brand_a, self.brand_b)).update(
            name="Retail"
        )
        for brand, events in (
            (self.brand_a, (self.event_1, self.event_2)), (self.brand_b, (self.event_b,)),
        ):
            ExecutiveSnapshotConfig.objects.create(
                tenant=brand, enabled=True, recipient_emails=f"team{brand.id}@brand.test"
            )
            template = models.CustomRecapTemplate.objects.create(
                name="Form", tenant=brand, created_by=self.staff,
                event_type=self.create_event_type("Retail", brand),
            )
            for number, event in enumerate(events, 1):
                recap = models.CustomRecap.objects.create(
                    name="Recap", tenant=brand, event=event, approved=True,
                    custom_recap_template=template, ambassador=self.ba,
                    submitted_at=self.now, created_by=self.staff, updated_by=self.staff,
                )
                for flavor, quantity in (("Lime", 10 * number), ("Plum", 5)):
                    models.CustomRecapProductSample.objects.create(
                        custom_recap=recap, quantity=quantity, created_by=self.staff,
                        product=self._product(brand, flavor),
                    )
                if number == 1:
                    self._answers(template, recap)

        self.answers = {}

        def keep(mailer):
            self.sent.append(mailer)
            answer = self.answers.get(mailer.tenant_name, True)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with patch.object(ExecutiveSnapshotMailer, "send_now", keep), patch.object(
            executive_snapshot, "render_executive_snapshot_pdf", return_value=b"%PDF"
        ):
            yield

    def _product(self, brand, name):
        kind, _made = ProductType.objects.get_or_create(
            name="Can", tenant=brand, defaults={"created_by": self.staff}
        )
        return Product.objects.create(
            name=name, tenant=brand, product_type=kind, created_by=self.staff
        )

    def _answers(self, template, recap):
        """What the ambassador typed: 40 people tried it and 12 bought."""
        kind = models.CustomRecapFieldType.objects.create(
            name="Number", created_by=self.staff
        )
        section = models.RecapSection.objects.create(
            name="Numbers", tenant=recap.tenant, created_by=self.staff
        )
        for label, value in (("Consumers sampled", "40"), ("Units sold", "12")):
            models.CustomFieldValue.objects.create(
                custom_recap=recap, value=value, created_by=self.staff,
                custom_field=models.CustomField.objects.create(
                    name=label, custom_recap_template=template, custom_field_type=kind,
                    recap_section=section, created_by=self.staff,
                ),
            )

    def _run(self):
        out = io.StringIO()
        try:
            call_command("send_monthly_executive_snapshots", month=MONTH, stdout=out)
        finally:
            self.summary = json.loads(out.getvalue() or "{}")

    def test_every_brand_gets_its_month(self):
        self._run()
        assert (self.summary["checked"], self.summary["sent"]) == (2, 2)
        assert {to for mailer in self.sent for to in mailer.recipients} == {
            f"team{brand.id}@brand.test" for brand in (self.brand_a, self.brand_b)
        }
        letters = {mailer.tenant_name: mailer.envelope().html for mailer in self.sent}
        assert "Store One" in letters[self.brand_a.name]
        assert "Store Bee" in letters[self.brand_b.name]
        assert "Store Bee" not in letters[self.brand_a.name]

    def test_top_doors_count_people_or_else_samples(self):
        data = executive_snapshot.build_executive_snapshot_data(
            self.brand_a, year=2026, month=3
        )
        doors = {
            row["store_name"]: (row["consumers_sampled"], row["units_sold"])
            for row in data["top_doors"]
        }
        assert doors == {"Store One": (40, 12), "Store Two": (25, 0)}

    def test_one_brand_does_not_stop_the_rest(self):
        build = executive_snapshot.build_executive_snapshot_data

        def only_b(tenant, **kwargs):
            if tenant.id == self.brand_a.id:
                raise RuntimeError("no numbers")
            return build(tenant, **kwargs)

        with patch.object(executive_snapshot, "build_executive_snapshot_data", only_b):
            with pytest.raises(CommandError, match=str(self.brand_a.id)):
                self._run()
        assert [mailer.tenant_name for mailer in self.sent] == [self.brand_b.name]
        assert (self.summary["sent"], self.summary["failed"]) == (1, 1)
        config = ExecutiveSnapshotConfig.objects.get(tenant=self.brand_a)
        assert config.last_send_status == "failed"
        # The brand reads this one, so it does not quote the error.
        assert "no numbers" not in config.last_send_error
        # The next run only has the first brand left to send.
        self.sent.clear()
        self._run()
        assert [mailer.tenant_name for mailer in self.sent] == [self.brand_a.name]

    def _names(self):
        names = [mailer.tenant_name for mailer in self.sent]
        self.sent.clear()
        return names

    def test_a_refused_snapshot_fails_the_job_and_goes_out_next_time(self):
        self.answers = {self.brand_a.name: False}
        with pytest.raises(CommandError, match=str(self.brand_a.id)):
            self._run()
        assert sorted(self._names()) == sorted([self.brand_a.name, self.brand_b.name])
        self.answers = {}
        self._run()
        assert self._names() == [self.brand_a.name]
        self._run()
        assert self._names() == []

    def test_a_snapshot_without_an_answer_is_sent_again_as_the_same_one(self, caplog):
        no_answer = TimeoutError("no answer")
        setattr(no_answer, "may_have_gone_out", True)
        self.answers = {self.brand_a.name: no_answer}
        with pytest.raises(CommandError, match=str(self.brand_a.id)):
            self._run()
        assert len(self._names()) == 2
        # An error is what staff are emailed about.
        assert [r for r in caplog.records if r.levelname == "ERROR"]
        config = ExecutiveSnapshotConfig.objects.get(tenant=self.brand_a)
        assert "may not have arrived" in config.last_send_error
        assert config.last_sent_month == ""
        # Google starts the job again after a minute. That the mail service takes
        # it for the same email is tested in utils/tests/test_send_once.py.
        self.answers = {}
        self._run()
        assert self._names() == [self.brand_a.name]
        config.refresh_from_db()
        assert (config.last_send_error, config.last_sent_month) == ("", "2026-03")
        self._run()
        assert self._names() == []

    def test_a_run_that_stopped_while_sending_does_not_send_it_again(self):
        self.answers = {self.brand_b.name: KeyboardInterrupt()}
        with pytest.raises(KeyboardInterrupt):
            executive_snapshot.send_executive_snapshot_email(
                self.brand_b, year=2026, month=3
            )
        assert self._names() == [self.brand_b.name]
        self.answers = {}
        self._run()
        assert self._names() == [self.brand_a.name]
        # A person who presses Send gets it all the same.
        for _again in range(2):
            executive_snapshot.send_executive_snapshot_email(
                self.brand_b, year=2026, month=3, force=True
            )
        assert len(self._names()) == 2
