"""The AI briefs read the shopper-comment counts under the names they are stored
with. They asked for ``mentions``, ``recaps`` and ``likely_pct``, which the counts
do not have, so a brief failed as soon as a brand had one theme or objection.

Rows are written directly; the model is stubbed and nothing uses the network.
"""

from __future__ import annotations

from datetime import date, datetime, time
from unittest import mock

import pytest
from django.core.cache import cache
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from brand_insights import pitch_qbr_data
from events.models import Distributor, Event, State
from pilot.models import CanonicalVisit
from recaps import ai_report_briefs, shelf_voice_hub
from recaps import models as recap_models
from recaps.recap_ai import comment_hashes
from utils.ai_text import AiUnavailable

START, END = date(2026, 5, 1), date(2026, 5, 31)

EXTRACTS = [
    {"themes": ["Great taste"], "objections": ["Too pricey"],
     "competitor_products": ["Rival Cola"], "purchase_intent": "likely", "quotes": []},
    {"themes": ["Great taste"], "objections": ["Too pricey"],
     "competitor_products": [], "purchase_intent": "likely", "quotes": []},
    {"themes": ["Great taste", "Loved the can"], "objections": [],
     "competitor_products": [], "purchase_intent": "unlikely", "quotes": []},
    {"themes": [], "objections": [],
     "competitor_products": [], "purchase_intent": "unknown", "quotes": []},
]
BUYING = "Notes leaned toward buying in 2 of 3 recaps"


@pytest.mark.django_db(transaction=True)
class TestBriefVoiceFacts(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings, monkeypatch):
        settings.OPENAI_API_KEY = ""
        cache.clear()
        system = self.get_system_user()
        self.tenant = self.create_tenant(name="Girl Beer")
        state = State.objects.create(name="California", code="CA", created_by=system)
        for day, extract in enumerate(EXTRACTS, start=10):
            event = self.create_event(
                name=f"Demo {day}", tenant=self.tenant, state=state,
                date=timezone.make_aware(datetime.combine(date(2026, 5, day), time(15))),
            )
            recap = recap_models.Recap.objects.create(
                name="recap", event=event, approved=True,
                created_by=system, updated_by=system,
                competitive_presence="What shoppers said at this demo.",
            )
            recap_models.RecapAiReview.objects.create(
                recap_id=recap.id, is_custom=False, feedback_extract=extract,
                feedback_source_hash=comment_hashes([recap.id], False)[recap.id],
            )
        # The shelf brief and the pitch note need something besides comments.
        hub = {"audited_visits": 3, "on_shelf_count": 3, "osa_rate_pct": 100.0}
        monkeypatch.setattr(shelf_voice_hub, "build_shelf_voice_hub", lambda *a, **k: dict(hub))
        self.prompts: list[str] = []
        self.patch = monkeypatch
        yield
        cache.clear()

    def _build(self, builder, *, answer=True):
        def _model(_system, prompt, **_kwargs):
            self.prompts.append(prompt)
            if not answer:
                raise AiUnavailable("off")
            return {"headline": "Taste leads", "summary": "Shoppers liked it.", "bullets": []}

        self.patch.setattr(ai_report_briefs, "generate_json", _model)
        out = builder(self.tenant.id, start_date=START, end_date=END)
        assert out["ok"] is True
        return out, self.prompts[-1]

    def test_program_brief(self):
        _, facts = self._build(ai_report_briefs.generate_program_executive_brief)
        assert "Top shopper comment themes: Great taste (3 recaps); Loved the can (1 recap)" in facts
        assert "Top shopper objections: Too pricey (2 recaps)" in facts
        assert "Markets in the shopper comments: CA (4 recaps)" in facts
        assert BUYING in facts
        assert "mentions" not in facts and "purchase intent" not in facts

    def test_program_brief_without_the_model(self):
        out, _ = self._build(ai_report_briefs.generate_program_executive_brief, answer=False)
        text = " ".join(out["bullets"])
        assert "Too pricey (2 recaps)" in text
        assert "Great taste in 3 recaps" in text

    def test_shelf_brief(self):
        _, facts = self._build(ai_report_briefs.generate_shelf_merchandising_brief)
        assert "Shopper objections in same window: Too pricey (2 recaps)" in facts
        assert "Competitors named by shoppers: Rival Cola (1 recap)" in facts

    def test_shelf_brief_without_the_model(self):
        out, _ = self._build(ai_report_briefs.generate_shelf_merchandising_brief, answer=False)
        assert "Too pricey (2 recaps)" in " ".join(out["bullets"])

    def test_pitch_note(self):
        _, facts = self._build(ai_report_briefs.generate_retailer_pitch_note)
        assert "Top shopper comment themes: Great taste (3 recaps)" in facts
        assert BUYING in facts

    def test_pitch_note_without_the_model(self):
        out, _ = self._build(ai_report_briefs.generate_retailer_pitch_note, answer=False)
        assert "Great taste in 3 recaps" in " ".join(out["bullets"])

    def test_a_distributor_gets_no_brand_wide_shelf_or_sales_figures(self):
        event = Event.objects.filter(tenant=self.tenant).order_by("id")[0]
        mine = Distributor.objects.create(
            name="North", tenant=self.tenant, created_by=self.get_system_user()
        )
        event.distributor = mine
        event.save()
        for store, linked in (("North Store", event), ("South Store", None)):
            CanonicalVisit.objects.create(
                tenant=self.tenant, event=linked, visit_date=date(2026, 5, 10),
                store_key=store, store_label=store, status=CanonicalVisit.STATUS_COMPLETED,
            )
        seen: list[str] = []

        def _halo(_tenant, *, visits, **_kwargs):
            seen.extend(v.store_label for v in visits)
            return {}

        self.patch.setattr(pitch_qbr_data, "build_pitch_pos_halo", _halo)
        self.patch.setattr(ai_report_briefs, "generate_json", mock.Mock(side_effect=AiUnavailable("off")))
        for dids, stores in ((None, ["North Store", "South Store"]), ([mine.id], ["North Store"])):
            seen.clear()
            pitch = ai_report_briefs.generate_retailer_pitch_note(
                self.tenant.id, start_date=START, end_date=END, distributor_ids=dids
            )
            shelf = ai_report_briefs.generate_shelf_merchandising_brief(
                self.tenant.id, START, END, distributor_ids=dids
            )
            assert sorted(seen) == stores
            assert pitch["ok"] is True
            assert ("on-shelf" in " ".join([pitch["summary"], *pitch["bullets"]])) is (dids is None)
            assert shelf["ok"] is (dids is None)
            assert ("distributor" in str(shelf["reason"])) is (dids is not None)

    def test_no_buying_line_when_no_notes_say(self):
        for review in recap_models.RecapAiReview.objects.all():
            review.feedback_extract = {**review.feedback_extract, "purchase_intent": "unknown"}
            review.save(update_fields=["feedback_extract"])
        _, facts = self._build(ai_report_briefs.generate_program_executive_brief)
        assert "leaned toward buying" not in facts
