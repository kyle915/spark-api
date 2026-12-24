"""Coverage for the client weekly digest:

* :func:`recaps.weekly_digest.build_weekly_digest` — assembles the three
  sections (this week at a glance / coming up / needs your approval) over the
  trailing + look-ahead 7-day windows, and
* the ``send_client_weekly_digest`` management command — the weekly cron that,
  per OPTED-IN tenant with recipients, builds that digest and emails it.

Guarantees locked in:

* **Section math.** Events with an approved recap and those recaps (the
  dashboard's two counts for the week), the headline KPIs, the next-7-days list,
  and the pending-approval list are each counted from the right rows — and a
  ``reviewed=True`` request is EXCLUDED from "needs your approval".
* **Opt-in OFF safe default.** A tenant is only touched with BOTH
  ``client_weekly_digest_enabled=True`` AND non-empty recipients. Nothing enabled →
  nothing sent; enabled-but-no-recipients → skipped.
* **Quiet weeks are skipped** unless ``--force``.
* **--dry-run sends nothing.**

Wall-clock independence: ``timezone.now()`` is pinned inside the command module
to a fixed anchor, and fixtures back-date ``created_at`` (``auto_now_add``) /
set ``start_time`` into the target windows — the same trick
test_scheduled_client_reports.py uses. The mailer's ``send`` is mocked so no
real email is sent.
"""

from __future__ import annotations

import datetime
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.envelopes import ClientWeeklyDigestMailer
from recaps.tenant_overview import _tenant_event_recap_counts_window
from recaps.weekly_digest import build_weekly_digest
from tenants.management.commands import send_client_weekly_digest as cmd_mod
from utils.tests.mail_service import mail_service

# Fixed "now": mid-June 2026. Trailing window = Jun 8–15, look-ahead = Jun 15–22.
_FAKE_NOW = timezone.make_aware(datetime.datetime(2026, 6, 15, 10, 30, 0))


def _ago(days: int) -> datetime.datetime:
    return _FAKE_NOW - datetime.timedelta(days=days)


def _ahead(days: int) -> datetime.datetime:
    return _FAKE_NOW + datetime.timedelta(days=days)


@pytest.mark.django_db(transaction=True)
class TestClientWeeklyDigest(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()

        # Enabled + recipients + a busy week -> the one tenant that gets emailed.
        self.enabled_tenant = self.create_tenant(
            name="Girl Beer",
            client_weekly_digest_enabled=True,
            recap_recipient_emails="client@girlbeer.com, ops@girlbeer.com",
        )
        # Enabled but NO recipients -> opted in, must be skipped.
        self.enabled_no_recipients = self.create_tenant(
            name="Quiet Brand",
            client_weekly_digest_enabled=True,
            recap_recipient_emails="",
        )
        # Has recipients but NOT enabled -> opt-in OFF, never emailed.
        self.disabled_tenant = self.create_tenant(
            name="Liquid Death",
            client_weekly_digest_enabled=False,
            recap_recipient_emails="brand@liquiddeath.com",
        )
        # Enabled + recipients but a totally QUIET week -> skipped unless --force.
        self.quiet_enabled = self.create_tenant(
            name="Sleepy Brand",
            client_weekly_digest_enabled=True,
            recap_recipient_emails="zzz@sleepy.com",
        )

        self.req_type = self.create_request_type("Demo", self.enabled_tenant)
        self.req_status = self.create_request_status("Pending", self.enabled_tenant)

        # Seed the enabled tenant's week:
        # 1) an activation that RAN 2 days ago + a recap filed 2 days ago
        self._completed_activation(
            self.enabled_tenant, _ago(2), engagements=50, samples=30, products_sold=5
        )
        # 2) an activation COMING UP in 3 days
        self._upcoming_activation(self.enabled_tenant, _ahead(3))
        # 3) a request still PENDING (reviewed=False), submitted yesterday
        self._request(self.enabled_tenant, _ago(1), reviewed=False)
        # 4) a REVIEWED request — must NOT count toward "needs your approval"
        self._request(self.enabled_tenant, _ago(1), reviewed=True)

    # -- fixture helpers ------------------------------------------------

    def _completed_activation(
        self, tenant, when, *, engagements=0, samples=0, products_sold=0
    ):
        tag = when.strftime("%H%M%S%f")
        event = self.create_event(name=f"ran {tag}", tenant=tenant)
        # Events, recaps and KPIs are all counted by the event's own date.
        event_models.Event.objects.filter(id=event.id).update(
            start_time=when, created_at=when
        )
        recap = recap_models.Recap.objects.create(
            name=f"recap {tag}",
            event=event,
            total_engagements=engagements,
            products_sold=products_sold,
            approved=True,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        recap_models.Recap.objects.filter(id=recap.id).update(created_at=when)

        if samples:
            ptype = event_models.ProductType.objects.create(
                name=f"pt {tag}", tenant=tenant, created_by=self.system_user
            )
            product = event_models.Product.objects.create(
                name=f"p {tag}",
                product_type=ptype,
                tenant=tenant,
                created_by=self.system_user,
            )
            ps = recap_models.ProductSamples.objects.create(
                recap=recap,
                product=product,
                quantity=samples,
                created_by=self.system_user,
                updated_by=self.system_user,
            )
            recap_models.ProductSamples.objects.filter(id=ps.id).update(
                created_at=when
            )
        return event

    def _upcoming_activation(self, tenant, when):
        tag = when.strftime("%H%M%S%f")
        event = self.create_event(name=f"soon {tag}", tenant=tenant)
        # start_time in the look-ahead window; created_at = now (so it does NOT
        # also land in the trailing KPI window).
        event_models.Event.objects.filter(id=event.id).update(
            start_time=when, created_at=_FAKE_NOW
        )
        return event

    def _request(self, tenant, when, *, reviewed: bool):
        return event_models.Request.objects.create(
            name=f"req {when:%H%M%S%f}-{reviewed}",
            address="123 Test St",
            date=when,
            start_time=when,
            tenant=tenant,
            request_type=self.req_type,
            status=self.req_status,
            reviewed=reviewed,
            created_by=self.system_user,
        )

    # -- data builder ---------------------------------------------------

    def test_build_weekly_digest_sections(self):
        d = build_weekly_digest(self.enabled_tenant.id, _FAKE_NOW)

        # Section 1 — this week at a glance: the dashboard's own two counts.
        assert (d.completed_activations, d.recaps_filed) == (
            _tenant_event_recap_counts_window(self.enabled_tenant.id, (d.start, d.end))
        )
        assert d.completed_activations == 1
        assert d.recaps_filed == 1
        assert d.kpis.total_engagements == 50
        assert d.kpis.samples_distributed == 30
        assert d.kpis.products_sold == 5

        # Section 2 — coming up (next 7 days).
        assert d.upcoming_total == 1
        assert len(d.upcoming) == 1

        # Section 3 — needs your approval. The reviewed=True request is excluded,
        # so exactly one pending row.
        assert d.pending_total == 1
        assert len(d.pending) == 1

        assert d.has_content is True

    def test_events_wait_for_an_approved_recap(self):
        """An event with no recap, or one still in review, is not counted, and
        an event with two approved recaps is counted once."""
        event = self._completed_activation(self.enabled_tenant, _ago(2))
        recap_models.Recap.objects.create(
            name="second visit",
            event=event,
            approved=True,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        waiting = self._completed_activation(self.enabled_tenant, _ago(3))
        recap_models.Recap.objects.filter(event=waiting).update(approved=False)
        no_recap = self._completed_activation(self.enabled_tenant, _ago(4))
        recap_models.Recap.objects.filter(event=no_recap).delete()

        d = build_weekly_digest(self.enabled_tenant.id, _FAKE_NOW)
        assert (d.completed_activations, d.recaps_filed) == (2, 3)

        env = ClientWeeklyDigestMailer(
            recipients=["ap@girlbeer.test"], tenant_name="Girl Beer", digest=d
        ).envelope()
        assert "3 approved recaps last week" in env.subject

    def test_quiet_week_has_no_content(self):
        d = build_weekly_digest(self.quiet_enabled.id, _FAKE_NOW)
        assert d.completed_activations == 0
        assert d.recaps_filed == 0
        assert d.upcoming_total == 0
        assert d.pending_total == 0
        assert d.has_content is False

    # -- command: selection / opt-in ------------------------------------

    def test_command_emails_only_enabled_and_recipiented_tenant(self):
        """Only Girl Beer (enabled + recipients + non-quiet) is emailed."""
        sent_instances = []
        real_init = cmd_mod.ClientWeeklyDigestMailer.__init__

        def _spy_init(self, **kwargs):
            real_init(self, **kwargs)
            sent_instances.append(self)

        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=_FAKE_NOW
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "__init__", _spy_init
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", autospec=True, return_value=True
        ) as mock_send:
            call_command("send_client_weekly_digest")

        assert len(sent_instances) == 1
        assert mock_send.call_count == 1
        mailer = sent_instances[0]
        assert mailer.tenant_name == "Girl Beer"
        assert mailer.recipients == ["client@girlbeer.com", "ops@girlbeer.com"]

        env = mailer.envelope()
        assert env.template == "events.templates.emails.client_weekly_digest"
        assert "Girl Beer" in env.subject
        assert "awaiting approval" not in env.subject
        assert "1 approved recap last week" in env.subject
        html = env.render_template()
        assert "Needs your approval" not in html
        assert "Review &amp; approve" not in html
        assert "EVENTS" in html and "APPROVED RECAPS" in html
        assert "ACTIVATIONS RAN" not in html and "RECAPS FILED" not in html
        # Template-based email (no attachments, unlike the monthly PDF report).
        assert not env.attachments
        ctx = env.context
        assert "pending" not in ctx
        # List links name the digest's client so a copied Ignite staffer
        # lands in THIS brand, not their last-selected one.
        assert ctx["links"]["tracker"].endswith(
            f"/requests/list?t={self.enabled_tenant.uuid}"
        )
        assert "/master-tracker" not in ctx["links"]["tracker"]
        assert "spark.igniteproductions.co" not in ctx["links"]["tracker"]

    def test_dry_run_sends_nothing(self):
        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=_FAKE_NOW
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", autospec=True, return_value=True
        ) as mock_send:
            call_command("send_client_weekly_digest", "--dry-run")
        assert mock_send.call_count == 0

    def test_quiet_week_skipped_then_forced(self):
        """A quiet enabled tenant is skipped by default, sent under --force."""
        # Narrow scope to ONLY the quiet enabled tenant.
        for t in (self.enabled_tenant, self.enabled_no_recipients):
            type(t).objects.filter(id=t.id).update(client_weekly_digest_enabled=False)

        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=_FAKE_NOW
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", autospec=True, return_value=True
        ) as mock_send:
            call_command("send_client_weekly_digest")
        assert mock_send.call_count == 0  # quiet -> skipped

        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=_FAKE_NOW
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", autospec=True, return_value=True
        ) as mock_send:
            call_command("send_client_weekly_digest", "--force")
        assert mock_send.call_count == 1  # forced -> sent

    # -- command: once per brand per week --------------------------------

    def _run(self, *args, answer=True, now=_FAKE_NOW):
        """Run the command; return the brand of each email handed over."""
        handed_over = []

        def _send_now(mailer):
            handed_over.append(mailer.tenant_name)
            return answer

        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=now
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", _send_now
        ):
            call_command("send_client_weekly_digest", *args)
        return handed_over

    def test_a_second_run_in_the_same_week_sends_nothing(self):
        assert self._run() == ["Girl Beer"]
        assert self._run() == []
        assert self._run("--force", f"--tenant={self.enabled_tenant.id}") == []
        # A quiet week's brand was never sent, so --force still reaches it.
        assert self._run("--force") == ["Sleepy Brand"]
        # The next week is a new digest.
        assert self._run("--force", now=_ahead(7)) == ["Girl Beer", "Sleepy Brand"]

    def test_a_catch_up_run_for_a_monday_is_that_weeks_digest(self):
        assert self._run("--as-of=2026-06-15", now=_ahead(3)) == ["Girl Beer"]
        assert self._run(now=_ahead(3)) == []

    def test_a_refused_digest_is_sent_by_the_next_run(self):
        with pytest.raises(CommandError, match=str(self.enabled_tenant.id)):
            self._run(answer=False)
        assert self._run() == ["Girl Beer"]

    @pytest.mark.parametrize("took_it", [True, False])
    def test_a_digest_without_an_answer_arrives_once_when_the_job_starts_again(self, took_it):
        """The error says to start the job again, so that has to work."""
        with (
            mock.patch.object(cmd_mod.timezone, "now", return_value=_FAKE_NOW),
            mail_service() as mail,
        ):
            mail.down, mail.takes_it = True, took_it
            with pytest.raises(CommandError, match="Start the job again within a day"):
                call_command("send_client_weekly_digest")
            mail.down = False
            call_command("send_client_weekly_digest")
            call_command("send_client_weekly_digest")
        assert mail.to() == self.enabled_tenant.recap_recipient_emails.split(", ")

    def test_a_digest_nobody_knows_about_fails_every_start_of_that_week(self, caplog):
        """After a day it is not sent again, so the job must not look fine."""
        with (
            mock.patch.object(cmd_mod.timezone, "now", return_value=_FAKE_NOW) as now,
            mail_service() as mail,
        ):
            mail.down = True
            with pytest.raises(CommandError):
                call_command("send_client_weekly_digest")
            mail.down, now.return_value = False, _ahead(1)
            for _ in range(2):
                caplog.clear()
                with pytest.raises(CommandError, match=str(self.enabled_tenant.id)):
                    call_command("send_client_weekly_digest")
                assert "Girl Beer" in caplog.text
        assert mail.inbox == []

    def test_one_address_on_request_always_gets_its_copy(self):
        one = ("--only-email=ops@girlbeer.com", f"--tenant={self.enabled_tenant.id}")
        assert self._run(*one) == ["Girl Beer"]
        # That copy is not this week's digest: everyone else still gets theirs.
        assert self._run() == ["Girl Beer"]
        assert self._run(*one) == ["Girl Beer"]

    def test_no_enabled_tenants_sends_nothing(self):
        for t in (
            self.enabled_tenant,
            self.enabled_no_recipients,
            self.quiet_enabled,
        ):
            type(t).objects.filter(id=t.id).update(client_weekly_digest_enabled=False)

        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=_FAKE_NOW
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", autospec=True, return_value=True
        ) as mock_send:
            call_command("send_client_weekly_digest")
        assert mock_send.call_count == 0

    def test_enabled_tenant_without_recipients_is_skipped(self):
        """An opted-in tenant with no recipients is skipped, never emailed."""
        # Only the no-recipients enabled tenant remains in scope.
        for t in (self.enabled_tenant, self.quiet_enabled):
            type(t).objects.filter(id=t.id).update(client_weekly_digest_enabled=False)

        with mock.patch.object(
            cmd_mod.timezone, "now", return_value=_FAKE_NOW
        ), mock.patch.object(
            cmd_mod.ClientWeeklyDigestMailer, "send_now", autospec=True, return_value=True
        ) as mock_send:
            call_command("send_client_weekly_digest")
        assert mock_send.call_count == 0

    def test_client_base_url_skips_retired_spark_host(self, settings):
        from recaps.envelopes import _client_base_url

        settings.CLIENT_FRONTEND_URL = "https://spark.igniteproductions.co"
        settings.ADMIN_FRONTEND_URL = "https://admin.igniteproductions.co"
        assert _client_base_url() == "https://admin.igniteproductions.co"

        settings.CLIENT_FRONTEND_URL = "https://client.igniteproductions.co"
        assert _client_base_url() == "https://client.igniteproductions.co"
