"""Tests for `audit_recap_data_health` — flags custom recaps whose parsed
KPIs are implausible, running the REAL matcher over real CustomFieldValues.
"""

from datetime import timedelta
import io
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps import models as recap_models
from utils.send_once import NotAccepted


@pytest.mark.django_db(transaction=True)
class TestRecapDataHealth(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Health Tenant")
        self.template = self._template("Health Template")

    # -- helpers (mirror test_tenant_market_performance) -------------------

    def _template(self, name):
        event_type = self.create_event_type(name="Sampling", tenant=self.tenant)
        return recap_models.CustomRecapTemplate.objects.create(
            name=name, event_type=event_type, tenant=self.tenant,
            created_by=self.system_user,
        )

    def _recap(self, name):
        event = self.create_event(name=name, tenant=self.tenant)
        return recap_models.CustomRecap.objects.create(
            name=name, event=event, tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.system_user, updated_by=self.system_user,
        )

    def _field(self, custom_recap, field_name, value):
        ft = recap_models.CustomRecapFieldType.objects.create(
            name="number", created_by=self.system_user
        )
        section = recap_models.RecapSection.objects.create(
            name="KPIs", tenant=self.tenant, created_by=self.system_user
        )
        field = recap_models.CustomField.objects.create(
            name=field_name,
            custom_recap_template=custom_recap.custom_recap_template,
            custom_field_type=ft,
            recap_section=section,
            created_by=self.system_user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=custom_recap, custom_field=field, value=value,
            created_by=self.system_user,
        )

    def _run(self, *args):
        out = io.StringIO()
        call_command("audit_recap_data_health", "--all-time", *args, stdout=out)
        return out.getvalue()

    def test_absurd_consumer_count_is_flagged(self):
        cr = self._recap("SHB-ish")
        self._field(cr, "Consumers Sampled", "1960")  # the classic mash
        log = self._run("--max-consumers", "1000")
        assert "flagged    : 1" in log
        assert f"#{cr.id}" in log
        assert "consumers 1960 > 1000" in log

    def test_clean_recap_is_not_flagged(self):
        cr = self._recap("Clean")
        self._field(cr, "Consumers Sampled", "42")
        self._field(cr, "Cans Sold", "8")
        log = self._run("--max-consumers", "1000", "--max-units", "5000")
        assert "flagged    : 0" in log

    def test_absurd_cans_is_flagged(self):
        cr = self._recap("Cans blowout")
        self._field(cr, "Cans Sold", "9000")
        log = self._run("--max-units", "5000")
        assert "flagged    : 1" in log
        assert "cans 9000 > 5000" in log

    def test_audit_runs_in_constant_queries_without_n_plus_1(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        ft = recap_models.CustomRecapFieldType.objects.create(
            name="number", created_by=self.system_user
        )
        section = recap_models.RecapSection.objects.create(
            name="KPIs", tenant=self.tenant, created_by=self.system_user
        )
        f_consumers = recap_models.CustomField.objects.create(
            name="Consumers Sampled",
            custom_recap_template=self.template,
            custom_field_type=ft,
            recap_section=section,
            created_by=self.system_user,
        )
        f_cans = recap_models.CustomField.objects.create(
            name="Cans Sold",
            custom_recap_template=self.template,
            custom_field_type=ft,
            recap_section=section,
            created_by=self.system_user,
        )
        f_willing = recap_models.CustomField.objects.create(
            name="Consumers Willing to Purchase",
            custom_recap_template=self.template,
            custom_field_type=ft,
            recap_section=section,
            created_by=self.system_user,
        )
        # Confirm one field mapping to verify confirmed_metrics is also loaded once.
        recap_models.RecapFieldMetricMapping.objects.create(
            custom_field=f_cans,
            metric="units_sold_single",
            confirmed_by=self.system_user,
            confirmed_at=timezone.now(),
        )

        # Create 25 recaps x 3 field values (75 CustomFieldValue rows).
        # Unprefetched execution used to fire >125 SQL queries here; prefetched
        # chunk iteration must stay O(1) (<= 6 queries total).
        for idx in range(25):
            cr = self._recap(f"Batch Event {idx}")
            recap_models.CustomFieldValue.objects.bulk_create(
                [
                    recap_models.CustomFieldValue(
                        custom_recap=cr,
                        custom_field=f_consumers,
                        value="50" if idx < 24 else "2400",
                        created_by=self.system_user,
                    ),
                    recap_models.CustomFieldValue(
                        custom_recap=cr,
                        custom_field=f_cans,
                        value="12",
                        created_by=self.system_user,
                    ),
                    recap_models.CustomFieldValue(
                        custom_recap=cr,
                        custom_field=f_willing,
                        value="30",
                        created_by=self.system_user,
                    ),
                ]
            )

        with CaptureQueriesContext(connection) as ctx:
            log = self._run("--max-consumers", "1000", "--max-units", "5000")

        assert "scanned    : 25 custom recap(s)" in log
        assert "flagged    : 1" in log
        assert "consumers 2400 > 1000" in log
        assert len(ctx.captured_queries) <= 6, (
            f"Expected <= 6 SQL queries for 25 recaps, got {len(ctx.captured_queries)}"
        )

    def test_the_digest_goes_out_once_a_week_unless_asked_for(self, monkeypatch):
        cr = self._recap("Flagged Event")
        self._field(cr, "Consumers Sampled", "2500")
        monkeypatch.setattr(
            "tenants.support._resolve_ignite_recipients",
            lambda: ["team@igniteproductions.co", "someone@a-client.example"],
        )
        sent, to = [], set()

        def answer(value):
            monkeypatch.setattr(
                "utils.mailer.Mailer.send_now",
                lambda mailer: (
                    sent.append(mailer.envelope().subject),
                    to.update(mailer.envelope().to_emails),
                    value,
                )[-1],
            )

        # A run without the email, or one that was refused, does not count.
        self._run()
        answer(False)
        with pytest.raises(NotAccepted):
            self._run("--email")
        answer(True)
        assert "Flag digest emailed." in self._run("--email")
        assert len(sent) == 2

        assert "Flag digest skipped" in self._run("--email")
        # Still this week's digest days later; next week's is a new one.
        now = timezone.now()
        monday = now - timedelta(days=(now.astimezone(ZoneInfo("America/Los_Angeles")).weekday()))
        monkeypatch.setattr("utils.send_once.timezone.now", lambda: monday + timedelta(days=5))
        assert "Flag digest skipped" in self._run("--email")
        assert len(sent) == 2
        monkeypatch.setattr("utils.send_once.timezone.now", lambda: monday + timedelta(days=7))
        assert "Flag digest emailed." in self._run("--email")

        # A person asking for it always gets it.
        assert "Flag digest emailed." in self._run("--email", "--force-email")
        type(self.tenant).objects.filter(pk=self.tenant.pk).update(slug="health")
        for _ in range(2):
            assert "Flag digest emailed." in self._run("--email", "--tenant-slug", "health")
        assert len(sent) == 6
        assert to == {"team@igniteproductions.co"}  # staff only

    def test_program_aware_thresholds_and_unapproved_first_triage(self):
        # 1. Festival / Event Activation with 2,400 consumers is valid (<= 10,000), not flagged.
        fest_event = self.create_event(name="Breakaway Music Festival", tenant=self.tenant)
        fest = recap_models.CustomRecap.objects.create(
            name="Breakaway Music Festival",
            event=fest_event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        self._field(fest, "Consumers Sampled", "2400")

        # 2. Costco roadshow with 1,800 consumers is valid (<= 3,500), not flagged.
        club_event = self.create_event(name="Costco Roadshow #481", tenant=self.tenant)
        club = recap_models.CustomRecap.objects.create(
            name="Costco Roadshow #481",
            event=club_event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        self._field(club, "Consumers Sampled", "1800")

        # 3. Approved historical retail recap with 1,800 consumers IS flagged as APPROVED.
        hist = self._recap("Kroger #112 Retail Demo")
        hist.approved = True
        hist.save(update_fields=["approved"])
        self._field(hist, "Consumers Sampled", "1800")

        # 4. Unapproved retail recap with 1,950 consumers IS flagged first as NEEDS REVIEW.
        unapproved = self._recap("Publix #404 Retail Demo")
        self._field(unapproved, "Consumers Sampled", "1950")

        log = self._run("--max-consumers", "1000")
        assert "flagged    : 2" in log
        assert "needs_review: 1" in log
        assert "historical : 1" in log
        assert log.index(f"#{unapproved.id} [NEEDS REVIEW") < log.index(f"#{hist.id} [APPROVED")

        only_unapproved = self._run("--max-consumers", "1000", "--unapproved-only")
        assert "flagged    : 1" in only_unapproved
        assert f"#{unapproved.id}" in only_unapproved
        assert f"#{hist.id}" not in only_unapproved
