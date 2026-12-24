"""Weekly executive summary counts BOTH recap families.

A tenant on a custom recap template files ``CustomRecap`` rows and no legacy
``Recap`` rows. The summary read the legacy table only, so that tenant's week
came out as zero recaps and the email was skipped as empty.
"""

from datetime import datetime, timedelta, timezone as _tz
from unittest import mock

import pytest

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from digest.exec_services import build_executive_summary
from events.models import Request, RequestType
from recaps.models import (
    ConsumerEngagements,
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapFieldType,
    CustomRecapTemplate,
    Recap,
    RecapSection,
)
from utils.abuse.models import AuditLogEntry
from utils.tests.recap_answers import add_signal_answer

NOW = datetime(2026, 11, 14, 12, 0, tzinfo=_tz.utc)


class _ExecSummaryFixtures(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Custom Template Brand")
        self.actor = self.create_user(
            username="actor-exec@test.com",
            email="actor-exec@test.com",
            role=self.roles["spark_admin"],
        )
        ba_user = self.create_user(
            username="ba-exec@test.com",
            email="ba-exec@test.com",
            role=self.roles["ambassador"],
            first_name="Dana",
            last_name="Reyes",
        )
        self.ba = self.create_ambassador(ba_user)
        self.etype = self.create_event_type("Retail Sampling", self.tenant)
        self.template = CustomRecapTemplate.objects.create(
            tenant=self.tenant,
            name="Brand recap",
            event_type=self.etype,
            created_by=self.actor,
        )
        field_type, _ = CustomRecapFieldType.objects.get_or_create(
            name="number", defaults={"created_by": self.actor}
        )
        section = RecapSection.objects.create(
            tenant=self.tenant, name="Numbers", order=0, created_by=self.actor
        )
        self.consumers_field = CustomField.objects.create(
            name="How many consumers sampled?",
            custom_recap_template=self.template,
            custom_field_type=field_type,
            recap_section=section,
            order=0,
            required=False,
            created_by=self.actor,
        )
        self.event = self._event("Store A")

    def _event(self, name, **kwargs):
        return self.create_event(
            name=name,
            tenant=self.tenant,
            address="1 Main St",
            event_type=self.etype,
            date=NOW - timedelta(days=2),
            **kwargs,
        )

    def _custom(self, *, event=None, days_ago=2, consumers=None, filed=True, **kwargs):
        recap = CustomRecap.objects.create(
            name="Recap",
            event=event or self.event,
            ambassador=self.ba,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.actor,
            updated_by=self.actor,
            submitted_at=(NOW - timedelta(days=days_ago)) if filed else None,
            **kwargs,
        )
        CustomRecap.objects.filter(id=recap.id).update(
            created_at=NOW - timedelta(days=days_ago)
        )
        if consumers is not None:
            CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=self.consumers_field,
                value=str(consumers),
                created_by=self.actor,
            )
        return recap

    def _legacy(self, *, days_ago=2, consumers=None, filed=True):
        recap = Recap.objects.create(
            name="Legacy",
            event=self.event,
            ambassador=self.ba,
            created_by=self.actor,
            submited_at=(NOW - timedelta(days=days_ago)) if filed else None,
        )
        Recap.objects.filter(id=recap.id).update(
            created_at=NOW - timedelta(days=days_ago)
        )
        if consumers is not None:
            ConsumerEngagements.objects.create(
                recap=recap, created_by=self.actor, total_consumer=consumers
            )
        return recap

    def _summary(self):
        return build_executive_summary(self.tenant, now=NOW)


@pytest.mark.django_db(transaction=True)
class TestExecutiveSummaryRecapFamilies(_ExecSummaryFixtures):

    def test_a_custom_template_tenant_is_not_reported_as_an_empty_week(self):
        self._custom(consumers=40)
        self._custom(consumers=25)

        summary = self._summary()

        assert summary.is_empty is False
        assert summary.recap_count == 2
        assert summary.consumer_reach == 65
        assert [(r.label, r.primary_metric) for r in summary.top_bas] == [
            ("Dana Reyes", 2)
        ]
        assert summary.top_stores[0].primary_metric == 65
        assert summary.top_stores[0].secondary_metric == "2 samplings"

    def test_legacy_and_custom_recaps_add_up(self):
        self._legacy(consumers=10)
        self._custom(consumers=40)

        summary = self._summary()

        assert summary.recap_count == 2
        assert summary.consumer_reach == 50
        assert summary.top_bas[0].primary_metric == 2

    def test_stubs_archived_excluded_and_deleted_requests_do_not_count(self):
        counted = self._custom(consumers=40)
        # Empty clock-out stubs: a row exists, nothing was filed.
        self._custom(filed=False)
        self._legacy(filed=False)
        # Parked by ops.
        self._custom(consumers=500, archived_at=NOW)
        # Agency-only filing kept out of aggregates.
        self._custom(consumers=500, exclude_from_aggregates=True)
        # Filed against a gig that was since deleted.
        request_type = RequestType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.actor
        )
        deleted_request = Request.objects.create(
            name="Deleted gig",
            address="2 Main St",
            request_type=request_type,
            tenant=self.tenant,
            created_by=self.actor,
            date=NOW - timedelta(days=2),
            deleted_at=NOW,
        )
        self._custom(
            event=self._event("Deleted gig", request=deleted_request), consumers=500
        )
        # Outside the week.
        self._custom(days_ago=30, consumers=500)

        summary = self._summary()

        assert summary.recap_count == 1
        assert summary.consumer_reach == 40
        assert counted.id

    def test_week_over_week_uses_both_families(self):
        self._custom(days_ago=9, consumers=20)
        self._custom(consumers=30)
        self._custom(consumers=30)

        summary = self._summary()

        assert summary.recap_count_delta == 1
        assert summary.consumer_reach_delta == 40

    def test_a_template_with_no_consumer_question_counts_the_recap_only(self):
        self._custom()

        summary = self._summary()

        assert summary.recap_count == 1
        assert summary.consumer_reach == 0


@pytest.mark.django_db(transaction=True)
class TestExecutiveSummaryEmailRenders(_ExecSummaryFixtures):
    """The template crashed at compile time on every Monday send
    (``summary.delta_chip:"recaps"`` is not valid Django template syntax).
    Render the real email from a realistic week -- legacy + custom-template
    recaps, a prior week so the delta chips show -- and assert it renders.
    """

    def _realistic_week(self):
        # Prior week: one custom recap, so both delta chips are populated.
        self._custom(days_ago=9, consumers=20)
        # This week: a custom-template recap pair plus a legacy recap, at
        # two stores.
        self._custom(consumers=40)
        self._custom(event=self._event("Store B"), consumers=25)
        self._legacy(consumers=10)
        return self._summary()

    def _render(self, summary, *, include_ba_names):
        from digest.envelopes import ExecutiveSummaryMailer

        mailer = ExecutiveSummaryMailer(
            summary=summary,
            to_emails=["someone@example.com"],
            web_app_base_url="https://admin.example.com",
            include_ba_names=include_ba_names,
        )
        return mailer.envelope().render_template()

    def test_the_email_renders_with_custom_template_recaps(self):
        summary = self._realistic_week()
        assert summary.recap_count == 3
        assert summary.recap_delta_chip and summary.reach_delta_chip

        html = self._render(summary, include_ba_names=True)

        assert summary.tenant_name in html
        assert summary.recap_delta_chip in html
        assert summary.reach_delta_chip in html
        assert "Top stores by reach" in html
        assert "samplings" in html
        assert "Dana Reyes" in html
        assert "Top ambassadors" in html

    def test_a_client_copy_carries_no_ambassador_names(self):
        summary = self._realistic_week()

        html = self._render(summary, include_ba_names=False)

        assert "Dana Reyes" not in html
        assert "ba-exec@test.com" not in html
        assert "Top ambassadors" not in html
        # The rest of the email is intact.
        assert "Top stores by reach" in html
        assert str(summary.recap_count) in html

    def test_no_cost_per_sample_in_the_email(self):
        html = self._render(self._realistic_week(), include_ba_names=True).lower()
        assert "cost per sample" not in html
        assert "cost-per-sample" not in html

    def test_cron_sends_names_to_staff_only(self):
        from django.core.management import call_command

        from digest.envelopes import ExecutiveSummaryMailer
        from digest.management.commands.send_executive_summary import (
            split_staff_recipients,
        )

        client = self.create_user(
            username="client-exec@brand.com",
            email="client-exec@brand.com",
            role=self.roles["client"],
        )
        staff, others = split_staff_recipients(
            ["actor-exec@test.com", client.email, "stranger@nowhere.com"]
        )
        assert staff == ["actor-exec@test.com"]
        assert others == ["client-exec@brand.com", "stranger@nowhere.com"]

        self._realistic_week()
        rendered: list[tuple[list[str], str]] = []

        def fake_send(mailer):
            rendered.append((mailer.to_emails, mailer.envelope().render_template()))

        with mock.patch(
            "digest.management.commands.send_executive_summary.build_executive_summary",
            return_value=self._summary(),
        ), mock.patch.object(ExecutiveSummaryMailer, "send_now", fake_send):
            call_command(
                "send_executive_summary",
                "--tenant-id",
                str(self.tenant.id),
                "--to",
                f"actor-exec@test.com,{client.email}",
            )

        by_to = {tuple(to): html for to, html in rendered}
        assert "Dana Reyes" in by_to[("actor-exec@test.com",)]
        assert "Dana Reyes" not in by_to[(client.email,)]


@pytest.mark.django_db(transaction=True)
class TestBrandBuild(_ExecSummaryFixtures):
    """What anyone who is not Ignite staff gets: approved recaps that count,
    by event date, over whole days, with no ambassador list."""

    def _brand(self, **kwargs):
        return build_executive_summary(self.tenant, now=NOW, approved_only=True, **kwargs)

    def _ran(self, name, days_ago):
        event = self._event(name)
        type(event).objects.filter(id=event.id).update(date=NOW - timedelta(days=days_ago))
        return event

    def _on(self, name, ran_days_ago, **kwargs):
        return self._custom(event=self._ran(name, ran_days_ago), approved=True, **kwargs)

    def _at_one_store(self):
        """Put every event so far at Kroger 12."""
        from events.models import Event, Retailer

        store = Retailer.objects.create(
            name="Kroger 12", tenant=self.tenant, created_by=self.actor
        )
        Event.objects.filter(tenant=self.tenant).update(retailer=store)

    def _sold(self, recap, units):
        self._answer(recap, "Units sold", units)

    def _answer(self, recap, question, value):
        field, _ = CustomField.objects.get_or_create(
            name=question,
            custom_recap_template=self.template,
            defaults={
                "custom_field_type": self.consumers_field.custom_field_type,
                "recap_section": self.consumers_field.recap_section,
                "order": 1,
                "required": False,
                "created_by": self.actor,
            },
        )
        CustomFieldValue.objects.create(
            custom_recap=recap, custom_field=field, value=str(value), created_by=self.actor
        )

    def test_only_approved_recaps_that_count_and_no_ambassadors(self):
        self._custom(consumers=40, approved=True)
        self._custom(consumers=25)  # waiting for review
        self._custom(consumers=500, approved=True, archived_at=NOW)
        self._custom(consumers=500, approved=True, exclude_from_aggregates=True)
        legacy = self._legacy(consumers=10)
        self._legacy(consumers=300)  # waiting for review
        Recap.objects.filter(id=legacy.id).update(approved=True)
        hidden = self._event("Kept off the dashboard")
        type(hidden).objects.filter(id=hidden.id).update(exclude_from_dashboard=True)
        self._custom(event=hidden, consumers=500, approved=True)

        # A brand is not shown a row for a store nobody named; staff are.
        assert self._brand().top_stores == []
        assert self._summary().top_stores[0].label == "(unknown store)"
        self._at_one_store()
        brand, staff = self._brand(), self._summary()

        assert (brand.recap_count, brand.consumer_reach) == (2, 50)
        assert brand.top_bas == []
        assert [(r.label, r.primary_metric) for r in brand.top_stores] == [
            ("Kroger 12", 50)
        ]
        # Staff read the same week exactly as before: every filed recap.
        assert (staff.recap_count, staff.consumer_reach) == (5, 875)
        assert staff.top_bas[0].label == "Dana Reyes"
        assert staff.conversion_basis is None and staff.approved_only is False

    def test_the_count_is_the_dashboards_count(self):
        from recaps.tenant_overview import (
            _inclusive_dates_to_window,
            _tenant_event_recap_counts_window,
        )

        self._on("First day", 7, consumers=5)
        self._on("Last day", 1, consumers=7)
        self._on("Day before", 8, consumers=100)
        self._on("Today", 0, consumers=100)
        for ran_days_ago, consumers in ((6, 20), (3, 30), (9, 100)):
            legacy = self._legacy(consumers=consumers)
            Recap.objects.filter(id=legacy.id).update(
                approved=True, event=self._ran("Legacy stop", ran_days_ago)
            )

        self._at_one_store()
        brand = self._brand()

        assert brand.period_label == "Week of Nov 07 – Nov 13, 2026"
        window = _inclusive_dates_to_window(
            (NOW - timedelta(days=7)).date(), (NOW - timedelta(days=1)).date()
        )
        _events, recaps = _tenant_event_recap_counts_window(self.tenant.id, window)
        assert brand.recap_count == recaps == 4
        assert brand.consumer_reach == 62
        # One row for the store, whatever days it ran on.
        assert [(r.primary_metric, r.secondary_metric) for r in brand.top_stores] == [
            (62, "4 samplings")
        ]

    def test_photos_and_leads_follow_the_event_not_the_filing_day(self):
        from recaps.models import CustomRecapFile, FileType

        image, _ = FileType.objects.get_or_create(
            name="image", defaults={"created_by": self.actor}
        )

        def with_photo_and_lead(recap, name):
            CustomRecapFile.objects.create(
                name=name,
                custom_recap=recap,
                url=f"recaps/{name}.jpg",
                file_type=image,
                approved=True,
                created_by=self.actor,
            )
            CustomRecap.objects.filter(id=recap.id).update(
                store_signals={
                    "has_signal": True,
                    "reorder_opportunity": {"flagged": True, "detail": f"{name} wants a case"},
                }
            )
            recap.refresh_from_db()
            add_signal_answer(recap)

        # Ran last week, filed today: in. Ran two weeks ago, filed last week: out.
        with_photo_and_lead(self._on("Inside", 6, days_ago=0), "inside")
        with_photo_and_lead(self._on("Outside", 12, days_ago=3), "outside")
        with_photo_and_lead(self._custom(event=self._event("Unapproved")), "unapproved")

        # No media bucket here, so the link itself is stood in for.
        with mock.patch(
            "digest.exec_services._durable_email_photo_url",
            side_effect=lambda f: f"https://media.test/{f.url.name}",
        ):
            brand = self._brand()

        assert brand.recap_count == 1
        assert [p.store for p in brand.photo_thumbnails] == ["Inside"]
        assert [lead.detail for lead in brand.field_leads] == ["inside wants a case"]

    def test_a_lead_or_photo_that_names_an_ambassador_is_left_out(self):
        recap = self._custom(approved=True)
        CustomRecap.objects.filter(id=recap.id).update(
            store_signals={
                "has_signal": True,
                "reorder_opportunity": {
                    "flagged": True,
                    "detail": "Dana Reyes was told to call back about a case",
                },
                "stockout_risk": {"flagged": True, "detail": "Two cans left on shelf"},
            }
        )
        recap.refresh_from_db()
        add_signal_answer(recap)
        assert [lead.detail for lead in self._brand().field_leads] == [
            "Two cans left on shelf"
        ]

    def test_conversion_is_the_dashboards_and_says_what_it_was_made_from(self):
        from events.models import EventType
        from recaps.tenant_overview import tenant_conversion_kpis

        self._sold(self._custom(approved=True, consumers=100), 20)
        # A field event sells and samples too, and is not part of conversion.
        festival = self._event("Festival")
        field_type = EventType.objects.create(
            name="Event Activation", tenant=self.tenant, created_by=self.actor
        )
        type(festival).objects.filter(id=festival.id).update(event_type=field_type)
        self._sold(self._custom(event=festival, approved=True, consumers=300), 5)

        brand = self._brand()
        dashboard = tenant_conversion_kpis(
            self.tenant.id,
            (NOW - timedelta(days=7)).date(),
            (NOW - timedelta(days=1)).date(),
        )

        assert (brand.units_sold, brand.consumer_reach) == (25, 400)
        assert brand.conversion_pct == dashboard["pct"]
        assert brand.conversion_basis == (
            f"{dashboard['sold']:,} sold of {dashboard['engagements']:,} "
            "counted for conversion"
        )

    def _dashboard_pct(self, first_day, last_day):
        from recaps.tenant_overview import tenant_conversion_kpis

        return tenant_conversion_kpis(
            self.tenant.id,
            (NOW - timedelta(days=first_day)).date(),
            (NOW - timedelta(days=last_day)).date(),
        )["pct"]

    def test_staff_conversion_leaves_out_units_with_nobody_reached(self):
        """Units count toward the staff rate only on recaps that reached someone.
        Units sold and people reached still add up every recap."""
        self._sold(self._on("Now", 2, consumers=50), 10)
        self._sold(self._on("Now", 2), 25)
        self._sold(self._on("Before", 9, days_ago=9, consumers=100), 10)
        self._sold(self._on("Before", 9, days_ago=9), 40)
        for consumers, sold in ((50, 10), (None, 30)):
            Recap.objects.filter(id=self._legacy(consumers=consumers).id).update(
                products_sold=sold, approved=True
            )

        staff = self._summary()
        assert (staff.units_sold, staff.consumer_reach) == (75, 100)
        assert staff.conversion_pct == 20.0  # 20 of 100, not 75 of 100
        assert staff.conversion_pct_delta == 10.0  # from 10 of 100

    def test_staff_conversion_divides_dry_demos_by_people_engaged(self):
        """Both weeks. The other numbers are what every filed recap adds up to."""

        def week(ran_days_ago, sampled, dry):
            for consumers, units in sampled:
                recap = self._on("Demo", ran_days_ago, days_ago=ran_days_ago, consumers=consumers)
                self._sold(recap, units)
            for engaged, units in dry:
                recap = self._on("Dry demo", ran_days_ago, days_ago=ran_days_ago)
                self._answer(recap, "Dry demo?", "Yes")
                self._answer(recap, "People engaged", engaged)
                self._sold(recap, units)

        week(2, ((200, 50), (132, 23)), ((40, 5), (30, 4), (22, 3), (20, 1)))
        week(9, ((299, 61),), ((50, 6), (51, 5)))

        staff, brand = self._summary(), self._brand()
        assert (staff.recap_count, staff.consumer_reach, staff.units_sold) == (6, 332, 86)
        assert (staff.recap_count_delta, staff.units_sold_delta) == (3, 14)
        assert staff.conversion_pct == 19.4  # 86 of 444, not 73 of 332
        assert staff.conversion_basis == "86 sold of 444 counted for conversion"
        assert staff.conversion_pct_delta == 1.4  # from 72 of 400
        assert brand.conversion_pct == staff.conversion_pct == self._dashboard_pct(7, 1)

    def test_staff_conversion_reads_every_recap_as_the_dashboard_does(self):
        """Samples given before people sampled, then whatever else was logged. A
        typed 0, a dry demo with nobody engaged, a demo still in review, a field
        event and a demo on another day stay out of the rate, not the totals."""
        from events.models import EventType, Product, ProductType
        from recaps.models import ProductSamples

        can = Product.objects.create(
            tenant=self.tenant,
            name="Can",
            product_type=ProductType.objects.create(
                tenant=self.tenant, name="Drink", created_by=self.actor
            ),
            created_by=self.actor,
        )

        def custom(answers, **kwargs):
            recap = self._on("Demo", kwargs.pop("ran", 2), **kwargs)
            for question, value in answers.items():
                self._answer(recap, question, value)
            return recap

        given = "Total samples given out"
        custom({given: 80, "Units sold": 10}, consumers=40)  # 10 of 80
        custom({"Units sold": 6}, total_engagements=30)  # 6 of 30
        custom({given: 0, "Units sold": 100}, total_engagements=50)
        custom({"Dry demo?": "Yes", "Units sold": 100}, consumers=20)
        custom({"Units sold": 100}, consumers=60, ran=20)
        in_review = custom({"Units sold": 100}, consumers=60)
        CustomRecap.objects.filter(id=in_review.id).update(approved=False)
        festival = custom({"Units sold": 100}, consumers=60)
        type(festival.event).objects.filter(id=festival.event.pk).update(
            event_type=EventType.objects.create(
                name="Event Activation", tenant=self.tenant, created_by=self.actor
            )
        )
        for consumers, samples, engaged in ((50, 0, 0), (None, 25, 0), (None, 0, 15)):
            legacy = self._legacy(consumers=consumers)
            Recap.objects.filter(id=legacy.id).update(
                approved=True, products_sold=8, total_engagements=engaged
            )
            if samples:
                ProductSamples.objects.create(
                    recap=legacy, product=can, quantity=samples, created_by=self.actor
                )

        staff = self._summary()
        assert (staff.recap_count, staff.units_sold) == (10, 540)
        assert staff.conversion_pct == 20.0 == self._dashboard_pct(7, 1)
        assert staff.conversion_basis == "40 sold of 200 counted for conversion"
        assert staff.conversion_pct_delta is None

    def test_staff_conversion_is_blank_with_nothing_to_divide_by(self):
        self._sold(self._on("Now", 2), 25)
        staff = self._summary()
        assert staff.units_sold == 25
        assert (staff.conversion_pct, staff.conversion_basis) == (None, None)
        assert staff.conversion_pct_delta is None and self._dashboard_pct(7, 1) is None

    def test_changes_need_ten_approved_recaps_on_each_side(self):
        for _ in range(9):
            self._on("Before", 9, consumers=10)
        for _ in range(12):
            self._on("Now", 2, consumers=10)
        assert self._brand().recap_count == 12
        assert self._brand().recap_delta_chip is None
        assert self._brand().reach_delta_chip is None

        self._on("Before", 9, consumers=10)
        brand = self._brand()
        assert brand.recap_count_delta == 2
        assert brand.recap_delta_chip == "↑ 20% vs prior week"

    def test_no_change_is_shown_while_either_week_is_still_in_review(self):
        from digest.exec_services import IN_REVIEW_NOTE

        for _ in range(10):
            self._on("Before", 9, consumers=10)
        for _ in range(12):
            self._on("Now", 2, consumers=10)
        assert self._brand().recap_delta_chip == "↑ 20% vs prior week"
        assert self._brand().note is None

        for days_ago in (2, 9):
            waiting = self._custom(event=self._ran("Waiting", days_ago), consumers=10)
            brand = self._brand()
            assert brand.note == IN_REVIEW_NOTE
            assert not any(ch.isdigit() for ch in brand.note)
            assert brand.recap_count == 12
            assert (
                brand.recap_count_delta,
                brand.consumer_reach_delta,
                brand.samples_distributed_delta,
                brand.units_sold_delta,
                brand.conversion_pct_delta,
            ) == (None,) * 5
            CustomRecap.objects.filter(id=waiting.id).update(archived_at=NOW)

        # None of these is a recap that waits for approval.
        self._custom(event=self._ran("Stub", 2), filed=False)
        self._custom(event=self._ran("Archived", 2), archived_at=NOW)
        self._custom(event=self._ran("Older", 30), consumers=10)
        assert self._brand().note is None

        # Staff numbers never carried it.
        self._custom(event=self._ran("Waiting", 2), consumers=10)
        assert self._summary().note is None

    def test_a_store_typed_as_an_ambassadors_name_is_left_out(self):
        from events.models import Retailer

        for store, consumers in (("Dana Reyes", 90), ("Kroger 12", 40)):
            retailer = Retailer.objects.create(
                name=store, tenant=self.tenant, created_by=self.actor
            )
            recap = self._on(store, 2, consumers=consumers)
            type(recap.event).objects.filter(id=recap.event.pk).update(retailer=retailer)
        assert [r.label for r in self._brand().top_stores] == ["Kroger 12"]

    @pytest.mark.asyncio
    async def test_a_distributor_sees_its_own_events_and_an_ambassador_nothing(self):
        from asgiref.sync import sync_to_async
        from django.utils import timezone

        from config.schema_client import schema_clients
        from events.models import Distributor, UserDistributor

        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"

        def arrange():
            north = Distributor.objects.create(
                name="North", tenant=self.tenant, created_by=self.actor
            )
            for name, distributor, consumers in (
                ("Mine", north, 40),
                ("Theirs", None, 300),
            ):
                recap = self._on(name, 2, consumers=consumers)
                type(recap.event).objects.filter(id=recap.event.pk).update(
                    distributor=distributor, date=timezone.now() - timedelta(days=2)
                )
            users = {}
            for name, role in (("brand", "client"), ("broker", "client")):
                users[name] = self.create_user(
                    username=f"{name}@scoped.com",
                    email=f"{name}@scoped.com",
                    role=self.roles[role],
                )
                self.create_tenanted_user(users[name], self.tenant)
            UserDistributor.objects.create(
                name="broker", user=users["broker"], distributor=north, created_by=self.actor
            )
            self.create_tenanted_user(self.ba.user, self.tenant)
            users["ambassador"] = self.ba.user
            return users

        users = await sync_to_async(arrange)()
        query = """query($t: ID, $d: Int!){ executiveSummary(tenantId: $t, windowDays: $d){
            tenantName periodLabel recapCount consumerReach samplesDistributed
            topStores { label primaryMetric secondaryMetric } topBas { label primaryMetric }
            recapCountDeltaChip consumerReachDeltaChip note } }"""

        async def read(user):
            result = await self._execute_query_authenticated(
                query, {"t": str(self.tenant.id), "d": 7}, user, self.endpoint_path
            )
            assert result.errors is None, result.errors
            return result.data["executiveSummary"]

        await sync_to_async(self._at_one_store)()
        brand, broker = await read(users["brand"]), await read(users["broker"])
        assert (brand["recapCount"], brand["consumerReach"]) == (2, 340)
        assert (broker["recapCount"], broker["consumerReach"]) == (1, 40)
        assert [r["primaryMetric"] for r in broker["topStores"]] == [40]
        assert await read(users["ambassador"]) is None

    @pytest.mark.asyncio
    async def test_the_api_gives_a_brand_user_the_brand_build(self):
        from asgiref.sync import sync_to_async
        from django.utils import timezone

        from config.schema_client import schema_clients

        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"

        def arrange():
            event = self._event("This week")
            now = timezone.now()
            type(event).objects.filter(id=event.id).update(date=now - timedelta(days=2))
            for approved, consumers in ((True, 40), (False, 25)):
                recap = self._custom(event=event, consumers=consumers, approved=approved)
                CustomRecap.objects.filter(id=recap.id).update(created_at=now)
            self._at_one_store()
            user = self.create_user(
                username="brand@brand.com",
                email="brand@brand.com",
                role=self.roles["client"],
            )
            self.create_tenanted_user(user, self.tenant)
            return user

        brand_user = await sync_to_async(arrange)()
        query = """query($t: ID){ executiveSummary(tenantId: $t){
            recapCount consumerReach topBas { label } topStores { primaryMetric }
            recapCountDelta recapCountDeltaChip } }"""

        async def read(user):
            result = await self._execute_query_authenticated(
                query, {"t": str(self.tenant.id)}, user, self.endpoint_path
            )
            assert result.errors is None, result.errors
            return result.data["executiveSummary"]

        assert await read(brand_user) == {
            "recapCount": 1,
            "consumerReach": 40,
            "topBas": [],
            "topStores": [{"primaryMetric": 40}],
            "recapCountDelta": None,
            "recapCountDeltaChip": None,
        }
        staff = await read(self.actor)
        assert (staff["recapCount"], staff["consumerReach"]) == (2, 65)
        assert staff["topBas"] == [{"label": "Dana Reyes"}]


@pytest.mark.django_db(transaction=True)
class TestExecutiveSummaryCommandGroups(_ExecSummaryFixtures):
    """Staff and brand recipients each get their own summary."""

    STAFF, BRAND = "actor-exec@test.com", "brand-side@brand.com"

    def _run(self, *args, to):
        import io

        from django.core.management import call_command

        from digest import exec_services
        from digest.envelopes import ExecutiveSummaryMailer

        sent = {}
        builds = []

        def fake_send(mailer):
            envelope = mailer.envelope()
            sent[tuple(mailer.to_emails)] = (envelope.subject, envelope.render_template())

        def pinned(tenant, **kwargs):
            builds.append(kwargs.get("approved_only", False))
            return exec_services.build_executive_summary(tenant, now=NOW, **kwargs)

        out = io.StringIO()
        with mock.patch(
            "digest.management.commands.send_executive_summary.build_executive_summary",
            side_effect=pinned,
        ), mock.patch.object(ExecutiveSummaryMailer, "send_now", fake_send):
            call_command(
                "send_executive_summary",
                "--tenant-id",
                str(self.tenant.id),
                "--to",
                ",".join(to),
                *args,
                stdout=out,
            )
        return sent, builds, out.getvalue()

    def test_each_group_gets_its_own_numbers(self):
        self._custom(consumers=40, approved=True)
        self._custom(consumers=25)

        sent, builds, _out = self._run(to=[self.STAFF, self.BRAND])

        assert builds == [False, True]
        staff_subject, staff_html = sent[(self.STAFF,)]
        brand_subject, brand_html = sent[(self.BRAND,)]
        assert "2 recaps, 65 consumers" in staff_subject
        assert "Recaps Filed" in staff_html and "Dana Reyes" in staff_html
        assert "1 recap, 40 consumers" in brand_subject
        assert "Approved Recaps" in brand_html and "Recaps Filed" not in brand_html
        assert "Dana Reyes" not in brand_html
        assert "65" not in brand_subject
        assert "Recent demos may still be in review" in brand_html
        assert "may still be in review" not in staff_html

    def test_no_brand_build_when_every_recipient_is_staff(self):
        self._custom(consumers=40)
        sent, builds, out = self._run(to=[self.STAFF])
        assert builds == [False]
        assert list(sent) == [(self.STAFF,)]
        assert "brand copy" not in out

    def test_nothing_approved_skips_the_brand_and_still_sends_staff(self):
        self._custom(consumers=40)

        sent, _builds, out = self._run("--skip-empty", to=[self.STAFF, self.BRAND])
        assert list(sent) == [(self.STAFF,)]
        assert "skip brand copy for 1 (no approved recaps in the window)" in out

        sent, _builds, out = self._run(
            "--skip-empty", "--dry-run", to=[self.STAFF, self.BRAND]
        )
        assert sent == {}
        assert "skip brand copy for 1 (no approved recaps in the window)" in out
        assert "would email 1 staff (with BA names) + 0 other (no BA names)" in out

    def test_dry_run_reports_the_brand_numbers(self):
        self._custom(consumers=40, approved=True)
        self._custom(consumers=25)
        sent, _builds, out = self._run("--dry-run", to=[self.STAFF, self.BRAND])
        assert sent == {}
        assert "2 recaps, 65 consumers" in out
        assert "1 approved recaps, 40 consumers" in out
        assert "would email 1 staff (with BA names) + 1 other (no BA names)" in out

    def test_an_empty_week_is_skipped_for_everyone(self):
        sent, _builds, out = self._run("--skip-empty", to=[self.STAFF, self.BRAND])
        assert sent == {}
        assert "skip (empty window)" in out
        assert "Sent: 0 · Skipped: 1" in out


@pytest.mark.django_db(transaction=True)
class TestWeeklyRunSurvivesOneBrand(_ExecSummaryFixtures):
    """One brand's error stops nobody else, and a retry emails nobody twice."""

    STAFF, BRAND = "actor-exec@test.com", "brand-side@brand.com"

    @pytest.fixture(autouse=True)
    def two_brands(self, setup):
        self._custom(consumers=40, approved=True)
        self.second = self.create_tenant(name="Second Brand")
        self.broken: set[tuple[int, bool]] = set()
        self.refused: set[str] = set()
        self.unsure: set[str] = set()

    def _run(self, *args, recipients=None):
        """``(addresses emailed, error)`` for one weekly run."""
        from django.core.management import CommandError, call_command

        from digest import exec_services
        from digest.envelopes import ExecutiveSummaryMailer

        command = "digest.management.commands.send_executive_summary"
        sent: list[tuple[str, str]] = []

        def pinned(tenant, **kwargs):
            if (tenant.id, kwargs.get("approved_only", False)) in self.broken:
                raise ValueError("bad recap")
            summary = exec_services.build_executive_summary(self.tenant, now=NOW, **kwargs)
            summary.tenant_name = tenant.name
            return summary

        def fake_send(mailer):
            if mailer.summary.tenant_name in self.refused:
                return False
            sent.extend((mailer.summary.tenant_name, to) for to in mailer.to_emails)
            if mailer.summary.tenant_name in self.unsure:
                no_answer = TimeoutError("no answer")
                setattr(no_answer, "may_have_gone_out", True)
                raise no_answer
            return True

        with mock.patch(f"{command}.build_executive_summary", side_effect=pinned), mock.patch(
            f"{command}.active_tenants", return_value=[self.tenant, self.second]
        ), mock.patch(
            f"{command}.admin_recipients_for_tenant",
            return_value=recipients or [self.STAFF, self.BRAND],
        ), mock.patch.object(ExecutiveSummaryMailer, "send_now", fake_send):
            try:
                call_command("send_executive_summary", "--skip-empty", *args)
            except CommandError as exc:
                return sent, str(exc)
        return sent, ""

    def test_a_broken_brand_does_not_stop_the_next_one(self):
        self.broken = {(self.tenant.id, False), (self.tenant.id, True)}
        sent, error = self._run()
        assert sent == [("Second Brand", self.STAFF), ("Second Brand", self.BRAND)]
        assert "Custom Template Brand" in error and "bad recap" in error
        assert "Second Brand" not in error

        # The retry sends what failed, and nothing a second time.
        self.broken = set()
        sent, error = self._run()
        assert sent == [
            ("Custom Template Brand", self.STAFF),
            ("Custom Template Brand", self.BRAND),
        ]
        assert error == ""
        assert self._run() == ([], "")

    def test_a_failed_staff_copy_does_not_hold_up_the_brand(self):
        self.broken = {(self.tenant.id, False)}
        sent, error = self._run()
        assert ("Custom Template Brand", self.BRAND) in sent
        assert ("Custom Template Brand", self.STAFF) not in sent
        assert "staff copy" in error

        self.broken = set()
        assert self._run()[0] == [("Custom Template Brand", self.STAFF)]

    def test_an_email_the_mail_service_refused_is_tried_again(self):
        self.refused = {"Second Brand"}
        sent, error = self._run()
        assert {brand for brand, _to in sent} == {"Custom Template Brand"}
        assert "Second Brand" in error

        self.refused = set()
        assert {brand for brand, _to in self._run()[0]} == {"Second Brand"}

    def test_an_email_without_an_answer_is_sent_again_as_the_same_one(self):
        self.unsure = {"Second Brand"}
        sent, error = self._run()
        assert len(sent) == 4
        assert "Second Brand" in error  # so staff hear about it

        entries = AuditLogEntry.objects.filter(tenant_id=self.second.id).order_by("pk")
        first = [e.params["message"] for e in entries.all()]
        self.unsure = set()
        assert {brand for brand, _to in self._run()[0]} == {"Second Brand"}
        assert [e.params["message"] for e in entries.all()] == first
        assert self._run() == ([], "")

    def test_a_dry_run_records_nothing_and_to_always_sends(self):
        assert self._run("--dry-run") == ([], "")
        assert len(self._run()[0]) == 4
        assert len(self._run("--to", self.STAFF)[0]) == 2
        assert len(self._run("--to", self.STAFF)[0]) == 2

    def test_a_distributor_login_gets_no_whole_brand_email(self):
        from events.models import Distributor, UserDistributor

        broker = self.create_user(
            username="broker", email="Broker@Brand.com", role=self.roles["client"]
        )
        north = Distributor.objects.create(
            name="North", tenant=self.tenant, created_by=self.actor
        )
        UserDistributor.objects.create(
            name="b", user=broker, distributor=north, created_by=self.actor
        )
        sent, error = self._run(recipients=[self.BRAND, broker.email])
        assert ("Custom Template Brand", self.BRAND) in sent
        assert ("Custom Template Brand", broker.email) not in sent
        assert error == ""

    def test_the_endpoint_reports_the_failure_and_skips_a_run_in_progress(self, settings):
        from django.test import Client

        settings.INTERNAL_CRON_SECRET = "s3cret"
        url = "/internal/cron/send-executive-summary"
        with mock.patch(
            "digest.cron_views.call_command", side_effect=ValueError("Second Brand failed")
        ):
            response = Client().post(url, HTTP_X_CRON_SECRET="s3cret")
        assert response.status_code == 500
        assert "Second Brand" in response.json()["detail"]

        busy = mock.MagicMock()
        busy.return_value.__enter__.return_value = False
        with mock.patch("digest.cron_views.cron_advisory_lock", busy), mock.patch(
            "digest.cron_views.call_command"
        ) as command:
            response = Client().post(url, HTTP_X_CRON_SECRET="s3cret")
        assert response.json() == {"ok": True, "skipped": "locked"}
        command.assert_not_called()
