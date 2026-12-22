"""Text a model wrote and the server kept, as each kind of login reads it."""

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from brand_chat.models import BrandChatTurn
from brand_insights.models import BrandInsight
from recaps import models
from recaps.client_report import build_client_monthly_report_pdf
from tenants.models import (
    InsightReport,
    Insights,
    TenantProgramBrief,
    TenantSentimentSnapshot,
)
from utils.tests.client_access_base import ClientAccessCase

TEXT = (
    "Shoppers liked the peach. Quinn Zimmerman ran it, "
    "write to quinn.private@test.com or 312-555-0142."
)
INSIGHTS = "query L($t: ID) { latestInsights(tenantId: $t) { reports { title content } } }"
CHAT = """query C($t: ID!) { brandChat(tenantId: $t) {
  turns { question answer sources { label detail } links { label url } } } }"""
BRIEF = """query B($t: ID!, $s: String!, $e: String!) {
  programBrief(tenantId: $t, startDate: $s, endDate: $e) {
    brief { paragraph bullets quote } } }"""
SENTIMENT = """query S($t: ID!) { tenantSentiment(tenantId: $t) {
  summary themes { label } quotes { text } } }"""
FINDINGS = """query F($t: ID!) { tenantStoreInsights(tenantId: $t) {
  recommendations { subject text } } }"""


@pytest.mark.django_db(transaction=True)
class TestSavedText(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _args(self, _brands):
        self.args = {"t": to_base64("TenantType", self.brand_a.id)}
        self.today = self.now.date()

    async def _check(self, query, **extra):
        """The brand reads the text without the person; staff read all of it."""
        data = await self.ask(self.client_a, query, **self.args, **extra)
        self.assert_no_private(data)
        assert "liked the peach" in json.dumps(data)
        staff = json.dumps(await self.ask(self.staff, query, **self.args, **extra))
        assert "Quinn Zimmerman" in staff and "312-555-0142" in staff
        return data

    @pytest.mark.asyncio
    async def test_insight_runs(self):
        def _save():
            run = Insights.objects.create(
                tenant=self.brand_a, from_date=self.today, to_date=self.today,
                total_feedback_count=0,
            )
            InsightReport.objects.create(
                insights=run, title="Quinn Zimmerman", content=TEXT, priority="high"
            )

        await sync_to_async(_save)()
        await self._check(INSIGHTS)

    @pytest.mark.asyncio
    async def test_brand_chat_answers(self):
        def _save():
            for user in (self.client_a, self.staff):
                BrandChatTurn.objects.create(
                    tenant=self.brand_a, user=user, conversation=uuid.uuid4(),
                    question="Who ran it?", answer=TEXT,
                    sources=[{"label": "Recaps", "detail": "Quinn Zimmerman"}],
                    links=[{"label": "Quinn Zimmerman", "url": "/stores/3125550142"}],
                )

        await sync_to_async(_save)()
        turn = (await self._check(CHAT))["brandChat"]["turns"][0]
        assert turn["links"][0]["url"] == "/stores/3125550142"

    @pytest.mark.asyncio
    async def test_program_brief(self):
        await sync_to_async(TenantProgramBrief.objects.create)(
            tenant=self.brand_a, start_date=self.today, end_date=self.today,
            paragraph=TEXT, bullets=["Quinn Zimmerman sold most.", "Peach led."],
            quote="Quinn Zimmerman was great", status="reviewed", generated_at=self.now,
        )
        day = self.today.isoformat()
        data = await self._check(BRIEF, s=day, e=day)
        assert data["programBrief"]["brief"] == {
            "paragraph": "Shoppers liked the peach.",
            "bullets": ["Peach led."], "quote": None,
        }

    @pytest.mark.asyncio
    async def test_store_findings(self):
        await sync_to_async(BrandInsight.objects.create)(
            tenant=self.brand_a, kind="recommendation", code="top_store",
            scope_key="brand", period_start=self.today, period_end=self.today,
            subject="Quinn Zimmerman", template=TEXT, body=TEXT, status="published",
            generated_at=self.now,
        )
        await self._check(FINDINGS)

    def _sentiment(self, *, days_old, sample_size):
        payload = {
            "overall_sentiment": "positive", "positive_pct": 90, "summary": TEXT,
            "themes": [{"label": "Peach", "tone": "positive"}],
            "quotes": [{"text": "Quinn Zimmerman was great", "tone": "positive"}],
        }
        row = TenantSentimentSnapshot.objects.create(
            tenant=self.brand_a, payload=payload, sample_size=sample_size
        )
        TenantSentimentSnapshot.objects.filter(pk=row.pk).update(
            generated_at=self.now - timedelta(days=days_old)
        )

    @pytest.mark.asyncio
    async def test_sentiment(self):
        await sync_to_async(self._sentiment)(days_old=0, sample_size=5)
        await self._check(SENTIMENT)

    @pytest.mark.asyncio
    async def test_an_old_sentiment_read_over_more_comments_stays_with_staff(self):
        """It may quote a recap the brand cannot open, and no new one was made."""
        def _save():
            recap = models.Recap.objects.create(
                name="Recap", event=self.event_1, approved=True,
                created_by=self.staff, updated_by=self.staff,
            )
            models.ConsumerFeedback.objects.create(
                recap=recap, feedback="Loved it", created_by=self.staff
            )
            self._sentiment(days_old=40, sample_size=2)

        await sync_to_async(_save)()
        data = await self.ask(self.client_a, SENTIMENT, **self.args)
        assert data["tenantSentiment"] is None
        assert (await self.ask(self.staff, SENTIMENT, **self.args))["tenantSentiment"]
        await sync_to_async(TenantSentimentSnapshot.objects.update)(sample_size=1)
        await self._check(SENTIMENT)

    def test_the_monthly_client_report(self):
        self._sentiment(days_old=0, sample_size=5)
        with patch("utils.pdf_security.build_weasyprint_html") as page:
            build_client_monthly_report_pdf(
                self.brand_a.id, self.today.year, self.today.month
            )
        html = page.call_args.args[1]
        assert "liked the peach" in html
        self.assert_no_private(html)
