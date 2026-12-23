"""How many recaps hold shopper praise, counted from the stored comment tags.

This replaces "% positive", which was the model's own estimate, on the panel
and in the monthly client PDF. Rows are written directly; nothing here calls a
model or the network.
"""

from __future__ import annotations

import sys
from datetime import date, datetime, time
from unittest import mock

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from consumer_mentions.models import MentionThemeVocabulary, RecapMentionTag
from events import models as event_models
from recaps import client_report
from recaps import models as recap_models
from recaps.recap_ai import comment_hashes
from recaps.tenant_sentiment import count_comment_tone
from tenants.models import TenantSentimentSnapshot

START, END = date(2026, 5, 1), date(2026, 5, 31)

THEMES = [
    {"key": "great_taste", "label": "Great taste", "polarity": "praise", "source": "default"},
    {"key": "good_value", "label": "Good value", "polarity": "praise", "source": "default"},
    {"key": "too_sweet", "label": "Too sweet", "polarity": "complaint", "source": "default"},
]
TASTE = {"theme": "great_taste", "quote": "Loved it"}
VALUE = {"theme": "good_value", "quote": "Fair price"}
SWEET = {"theme": "too_sweet", "quote": "Too sweet"}
OTHER_REQUEST = {
    "theme": "other", "label": "Wants bigger cans", "polarity": "request", "quote": "Bigger?",
}

VOICE = """
query Voice($tenantId: ID!, $start: String, $end: String) {
  tenantVoiceIntelligence(tenantId: $tenantId, startDate: $start, endDate: $end) {
    purchaseIntent { likely mixed unlikely unknown likelyPct }
    commentTone { recapsRead praiseRecaps complaintRecaps requestRecaps }
    byRetailer { label recapsCount likelyRecaps intentRecaps likelyPct }
  }
}
"""

# What the page live today sends, and what replaces it.
LIVE_SENTIMENT = """
query Live($tenantId: ID!) {
  tenantSentiment(tenantId: $tenantId) {
    overallSentiment positivePct summary sampleSize themes { label tone }
  }
}
"""
LIVE_SENTIMENT_FRAGMENT = """
query Live($tenantId: ID!) {
  tenantSentiment(tenantId: $tenantId) { summary ...Strip }
}
fragment Strip on TenantSentiment { positivePct }
"""
NEW_SENTIMENT = """
query New($tenantId: ID!) {
  tenantSentiment(tenantId: $tenantId) { summary sampleSize themes { label tone } }
}
"""


@pytest.mark.django_db(transaction=True)
class TestCommentTone(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.OPENAI_API_KEY = ""
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Girl Beer")
        self.other = self.create_tenant(name="Beta Brand")
        self.client_user = self.create_user(
            username="tone-client", email="tone-client@test.com", role=self.roles["client"]
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        MentionThemeVocabulary.objects.create(tenant=self.tenant, themes=THEMES)
        yield
        cache.clear()

    def _recap(self, themes, *, tenant=None, day=date(2026, 5, 12), approved=True):
        tenant = tenant or self.tenant
        when = timezone.make_aware(datetime.combine(day, time(15)))
        event = self.create_event(name=f"{tenant.name} {day}", tenant=tenant, date=when)
        recap = recap_models.Recap.objects.create(
            name="recap", event=event, approved=approved,
            created_by=self.system_user, updated_by=self.system_user,
        )
        recap_models.ConsumerFeedback.objects.create(
            recap=recap, feedback="Shoppers had things to say.", created_by=self.system_user
        )
        if themes is not None:
            RecapMentionTag.objects.create(
                tenant=tenant, recap_key=f"L{recap.id}", source_hash="x", themes=themes
            )
        return recap

    def _six_read(self):
        """Six read: praise on 3, a complaint on 2, a request on 1, nothing on 1."""
        self._recap([TASTE, VALUE])  # two praise themes: still one recap
        self._recap([TASTE])
        self._recap([TASTE, SWEET])  # counts under both
        self._recap([SWEET])
        self._recap([OTHER_REQUEST])  # not promoted: its own polarity
        self._recap([])

    def _snapshot(self, summary):
        TenantSentimentSnapshot.objects.create(
            tenant=self.tenant, year=None, sample_size=40,
            payload={
                "overall_sentiment": "positive", "positive_pct": 80, "summary": summary,
                "themes": [{"label": "Flavor", "tone": "positive"}], "quotes": [],
            },
        )

    # ── the count ─────────────────────────────────────────────────────

    def test_counts_recaps_with_their_base(self):
        self._six_read()
        self._recap(None)  # approved but not read yet: not in the base
        self._recap([TASTE], approved=False)
        self._recap([TASTE], day=date(2026, 4, 30))
        self._recap([TASTE], tenant=self.other)
        expected = {
            "recaps_read": 6, "praise_recaps": 3, "complaint_recaps": 2, "request_recaps": 1,
        }
        assert count_comment_tone(self.tenant.id, START, END) == expected
        # All time takes in April; it still leaves out the pending and the other brand.
        assert count_comment_tone(self.tenant.id) == {
            **expected, "recaps_read": 7, "praise_recaps": 4,
        }

    def test_too_few_read_shows_nothing(self):
        for _ in range(4):
            self._recap([TASTE])
        self._recap(None)
        assert count_comment_tone(self.tenant.id, START, END) is None

    def test_a_recap_with_only_a_competitor_answer_is_not_in_the_base(self):
        for _ in range(6):
            self._recap([TASTE])
        event_type = event_models.EventType.objects.create(
            name="Sampling", slug="tone-sampling", tenant=self.tenant,
            created_by=self.system_user,
        )
        template = recap_models.CustomRecapTemplate.objects.create(
            name="Sampling", event_type=event_type, tenant=self.tenant,
            created_by=self.system_user,
        )
        field = recap_models.CustomField.objects.create(
            name="What competitor products do they drink?",
            custom_recap_template=template,
            custom_field_type=recap_models.CustomRecapFieldType.objects.create(
                name="Text", created_by=self.system_user
            ),
            recap_section=recap_models.RecapSection.objects.create(
                name="Consumers", tenant=self.tenant, created_by=self.system_user
            ),
            created_by=self.system_user,
        )
        when = timezone.make_aware(datetime.combine(date(2026, 5, 12), time(15)))
        for _ in range(6):
            recap = recap_models.CustomRecap.objects.create(
                name="web", approved=True, submitted_at=when, tenant=self.tenant,
                event=self.create_event(name="web", tenant=self.tenant, date=when),
                custom_recap_template=template, created_by=self.system_user,
            )
            recap_models.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=field, value="White Claw",
                created_by=self.system_user,
            )
            RecapMentionTag.objects.create(
                tenant=self.tenant, recap_key=f"C{recap.id}", source_hash="x",
                themes=[], brands=[{"key": "white claw", "name": "White Claw"}],
            )
        counted = count_comment_tone(self.tenant.id, START, END)
        assert counted and (counted["praise_recaps"], counted["recaps_read"]) == (6, 6)

    def test_praise_goes_when_its_comment_is_removed(self):
        recaps = [self._recap([TASTE]) for _ in range(6)]
        blank = recap_models.ConsumerFeedback.objects.filter
        blank(recap=recaps[0]).update(feedback="")
        counted = count_comment_tone(self.tenant.id, START, END)
        assert counted and (counted["praise_recaps"], counted["recaps_read"]) == (5, 5)
        blank(recap=recaps[1]).update(feedback="N/A")
        assert count_comment_tone(self.tenant.id, START, END) is None

    def test_a_distributor_only_counts_its_own_recaps(self):
        self._six_read()
        assert (
            count_comment_tone(self.tenant.id, START, END, distributor_ids=[987654]) is None
        )

    # ── the panel ─────────────────────────────────────────────────────

    async def _ask(self, query, variables=None, tenant=None):
        result = await self._execute_query_authenticated(
            query,
            {"tenantId": str((tenant or self.tenant).id), **(variables or {})},
            self.client_user,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        return result.data

    @pytest.mark.asyncio
    async def test_the_panel_gets_counts_for_the_page_dates(self):
        def seed():
            self._six_read()
            for recap, intent in zip(
                recap_models.Recap.objects.filter(event__tenant=self.tenant),
                ("likely", "likely", "mixed", None),
            ):
                recap_models.RecapAiReview.objects.create(
                    is_custom=False, recap_id=recap.id,
                    feedback_extract={"purchase_intent": intent, "themes": ["Flavor"]},
                    feedback_source_hash=comment_hashes([recap.id], False)[recap.id],
                )

        await sync_to_async(seed)()
        dates = {"start": START.isoformat(), "end": END.isoformat()}
        data = (await self._ask(VOICE, dates))["tenantVoiceIntelligence"]
        assert data["commentTone"] == {
            "recapsRead": 6, "praiseRecaps": 3, "complaintRecaps": 2, "requestRecaps": 1,
        }
        # The page live today still reads likelyPct; it is worked out from the counts.
        assert data["purchaseIntent"] == {
            "likely": 2, "mixed": 1, "unlikely": 0, "unknown": 1, "likelyPct": 66.7,
        }
        for row in data["byRetailer"]:
            assert row["likelyRecaps"] <= row["intentRecaps"] <= row["recapsCount"]

        april = {"start": "2026-04-01", "end": "2026-04-30"}
        data = (await self._ask(VOICE, april))["tenantVoiceIntelligence"]
        assert data["commentTone"] is None

    @pytest.mark.asyncio
    async def test_a_count_that_fails_does_not_take_the_panel_down(self):
        await sync_to_async(self._six_read)()
        with mock.patch(
            "recaps.tenant_sentiment.count_comment_tone", side_effect=RuntimeError("boom")
        ):
            data = (await self._ask(VOICE))["tenantVoiceIntelligence"]
        assert data["commentTone"] is None
        assert data["purchaseIntent"]["likely"] == 0

    @pytest.mark.asyncio
    async def test_the_guessed_share_is_never_sent(self):
        await sync_to_async(self._snapshot)("About 80% liked it. The flavor stood out.")
        with mock.patch("utils.ai_text.generate_json") as model:
            for query in (LIVE_SENTIMENT, LIVE_SENTIMENT_FRAGMENT):
                assert (await self._ask(query))["tenantSentiment"] is None
            new = (await self._ask(NEW_SENTIMENT))["tenantSentiment"]
        model.assert_not_called()
        assert new == {
            "summary": "The flavor stood out.",
            "sampleSize": 40,
            "themes": [{"label": "Flavor", "tone": "positive"}],
        }

    # ── the monthly PDF ───────────────────────────────────────────────

    def _pdf_html(self, **kwargs):
        captured = {}

        class _FakeHTML:
            def __init__(self, *, string, **_kw):
                captured["html"] = string

            def write_pdf(self, *args, **kw):
                return b"%PDF-1.7 fake"

        fake = mock.MagicMock(HTML=_FakeHTML, CSS=lambda **k: object())
        with mock.patch.dict(sys.modules, {"weasyprint": fake}):
            client_report.build_client_monthly_report_pdf(self.tenant.id, 2026, 5, **kwargs)
        return captured["html"]

    def test_the_pdf_shows_the_months_counts_and_labels_the_summary(self):
        self._six_read()
        self._recap([TASTE], day=date(2026, 4, 30))  # another month
        self._snapshot("About 80% liked it. The flavor stood out.")
        html = self._pdf_html()
        assert "Praise in 3 of 6 recaps read" in html
        assert "complaints in 2, requests in 1" in html
        assert "The flavor stood out." in html
        assert "Summary written by AI" in html
        for gone in ("% positive", "80%", "Overall:"):
            assert gone not in html

    def test_the_pdf_leaves_the_section_out_with_nothing_to_show(self):
        self._recap([TASTE])
        assert "What consumers are saying" not in self._pdf_html(include_sentiment=False)
