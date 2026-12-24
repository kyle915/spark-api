"""Jobs that go brand by brand stop before Cloud Run cuts them off.

What is left is found again by the next run, so nothing is lost.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.test import Client
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from digest.models import from_next_brand, record_cron_run, remember_next_brand
from events import geocoding
from events.models import Event, EventType, Request, RequestType
from recaps import models as recap_models
from scripts.sync_cloud_scheduler import _catalogue

pytestmark = pytest.mark.django_db


class _Clock:
    """Every piece of work takes seven minutes."""

    now = 1000.0

    def monotonic(self):
        return self.now

    def work(self, answer=None):
        def do(*_args, **_kwargs):
            self.now += 420
            return answer

        return mock.Mock(side_effect=do)


@pytest.fixture
def clock(settings, monkeypatch):
    settings.INTERNAL_CRON_SECRET = "key"
    clock = _Clock()
    monkeypatch.setattr("time.monotonic", clock.monotonic)
    return clock


def _fire(job_id: str) -> dict:
    response = Client().post(_catalogue()[job_id].build_uri(""), headers={"X-Cron-Secret": "key"})
    assert response.status_code == 200, response.content
    return response.json()


class TestTime(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def four_brands(self, db):
        self.ids = [self.create_tenant(name=f"Brand {n}").id for n in range(4)]

    def test_client_summaries(self, clock):
        write = clock.work((mock.Mock(), None))
        with (
            mock.patch("recaps.weekly_summary.generate_summary_draft", write),
            mock.patch(
                "recaps.weekly_summary._recap_counts", return_value={i: 1 for i in self.ids}
            ),
        ):
            first = _fire("monthly-client-drafts")
            weekly = _fire("weekly-client-summaries")
        assert (first["written"], first["next_run"], first["failed"]) == (2, 2, 0)
        # Four weeks share one budget.
        assert (weekly["written"], weekly["next_run"]) == (2, 14)

    def test_store_insights(self, clock):
        with (
            mock.patch(
                "brand_insights.service.generate_for_tenant", clock.work({"written": 1})
            ),
            mock.patch(
                "brand_insights.service.tenants_with_recent_recaps", return_value=self.ids
            ),
        ):
            answer = _fire("brand-insights")
            assert (answer["written"], answer["next_run"]) == (2, 2)
            # The next run begins with the brands this one had no time for.
            again = _fire("brand-insights")
        assert [r["tenant_id"] for r in again["tenants"]] == self.ids[2:]

    def _approved_recaps(self):
        user, when = self.get_system_user(), timezone.now()
        for tid in self.ids:
            kind = EventType.objects.create(
                name="Demo", slug=f"demo-{tid}", tenant_id=tid, created_by=user
            )
            recap_models.CustomRecap.objects.create(
                name="Demo", approved=True, submitted_at=when, tenant_id=tid, created_by=user,
                custom_recap_template=recap_models.CustomRecapTemplate.objects.create(
                    name="Demo", event_type=kind, tenant_id=tid, created_by=user
                ),
                event=Event.objects.create(
                    name="Demo", tenant_id=tid, address="1 Main St", date=when,
                    event_type=kind, created_by=user, updated_by=user,
                ),
            )

    def test_comment_summaries_reach_the_last_brand(self, clock):
        self._approved_recaps()
        read = clock.work(([], False))
        with mock.patch("recaps.feedback_themes.gather_comments", read):
            for _ in self.ids:
                assert "time limit reached" in _fire("prebuild-feedback-themes")["log"]
        assert [c.args[0] for c in read.call_args_list] == self.ids

    def test_comment_summaries_build_only_a_few_a_run(self, settings):
        settings.INTERNAL_CRON_SECRET = "key"
        self._approved_recaps()
        with (
            mock.patch("recaps.feedback_themes.gather_comments", return_value=(["c"] * 50, 0)),
            mock.patch("recaps.feedback_themes.source_hash", return_value="new"),
            mock.patch("recaps.comment_insights.get_competitor_mentions"),
            mock.patch("recaps.comment_insights.get_product_regions"),
            mock.patch(
                "recaps.feedback_themes.get_feedback_themes", return_value={"status": "ready"}
            ) as build,
        ):
            for _ in self.ids:
                assert "built 5," in _fire("prebuild-feedback-themes")["log"]
        # Five date ranges a brand.
        assert [c.args[0] for c in build.call_args_list[::5]] == self.ids

    def test_knowledge_refresh(self, clock):
        with (
            mock.patch("product_knowledge.refresh.tenants_to_refresh", return_value=self.ids),
            mock.patch("product_knowledge.cron.call_command", clock.work()),
        ):
            answer = _fire("refresh-product-knowledge")
        assert [r["tenant_id"] for r in answer["refreshed"]] == self.ids[:2]

    def test_knowledge_refresh_leaves_out_a_brand_that_is_running(self, clock):
        from contextlib import contextmanager

        @contextmanager
        def lock(name):
            yield name != f"refresh-product-knowledge:{self.ids[0]}"

        with (
            mock.patch("product_knowledge.refresh.tenants_to_refresh", return_value=self.ids),
            mock.patch("product_knowledge.cron.call_command"),
            mock.patch("product_knowledge.cron.cron_advisory_lock", lock),
        ):
            answer = _fire("refresh-product-knowledge")
        assert [r["tenant_id"] for r in answer["refreshed"]] == self.ids[1:]

    def _requests(self, count):
        user = self.get_system_user()
        kind = RequestType.objects.create(name="Demo", tenant_id=self.ids[0], created_by=user)
        for n in range(count):
            Request.objects.create(
                name="Demo", address=f"{n + 1} Main Street, Austin, TX 78701",
                date=timezone.now(), tenant_id=self.ids[0], created_by=user, request_type=kind,
            )

    def test_account_map(self, clock):
        self._requests(3)
        look_up = clock.work((geocoding.NOT_FOUND, None, "none"))
        with (
            mock.patch.object(geocoding, "geocoding_status", return_value="") as check,
            mock.patch.object(geocoding, "lookup_address", look_up),
            mock.patch(
                "events.recap_store_geocoder._normalize_query_with_openai", return_value={}
            ),
        ):
            assert "2 left for the next run" in _fire("geocode-account-map")["log"]
        assert (look_up.call_count, check.call_count) == (1, 1)

    def test_event_positions(self, clock):
        user, when = self.get_system_user(), timezone.now()
        kind = EventType.objects.create(name="Demo", tenant_id=self.ids[0], created_by=user)
        for n in range(3):
            Event.objects.create(
                name="Demo", address=f"{n + 1} Main Street, Austin, TX 78701", date=when,
                tenant_id=self.ids[0], event_type=kind, created_by=user, updated_by=user,
            )
        look_up = clock.work((geocoding.NOT_FOUND, None, "none"))
        with (
            mock.patch.object(geocoding, "geocoding_status", return_value=""),
            mock.patch.object(geocoding, "lookup_address", look_up),
        ):
            assert "2 left for the next run" in _fire("geocode-events")["log"]
        assert look_up.call_count == 1


@pytest.mark.django_db(transaction=True)
def test_the_next_run_starts_where_the_last_one_stopped():
    assert from_next_brand("a-job", [3, 1, 2]) == [1, 2, 3]
    remember_next_brand("a-job", 2)
    record_cron_run("a-job", status=200)
    assert from_next_brand("a-job", [3, 1, 2]) == [2, 3, 1]
    assert from_next_brand("another-job", [3, 1, 2]) == [1, 2, 3]


@pytest.mark.parametrize(
    "job_id,check",
    [
        ("geocode-events", "events.geocoding.geocoding_status"),
        ("geocode-account-map", "events.geocoding.geocoding_status"),
        (
            "propose-recap-retailers",
            "recaps.management.commands.propose_recap_retailers.places_status",
        ),
    ],
)
def test_no_paid_map_check_when_there_is_nothing_to_look_up(settings, job_id, check):
    settings.INTERNAL_CRON_SECRET = "key"
    with mock.patch(check, return_value="") as paid:
        _fire(job_id)
    assert paid.call_count == 0
