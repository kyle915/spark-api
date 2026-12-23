"""Comments, the review note and "Not seen in photos" for web check-in recaps.

The model is always mocked. These pin:

* the finishing job reads the shopper comments and has the note ready, never
  fails because of them, and never makes a filing person wait for them
* comments and notes that still match the recap are not sent again
* a note is written again once the recap changes, and an out-of-date one is
  never shown
* a failed call saves nothing, so the button and the next run still work
* "Not seen in photos" stays quiet unless every photo is tagged and one
  product was seen, reaches staff only, and never holds a recap back
"""

from __future__ import annotations

import json
import threading
from io import StringIO
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from ambassadors import finalize_recap
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from photo_library.models import RecapPhotoTag
from recaps import models as recap_models
from recaps import recap_ai
from recaps.recap_review_checks import (
    flagged_review_checks,
    not_seen_in_photos,
    recap_review_checks,
)
from utils.ai_text import AiUnavailable

NOTES = (
    "Consumers loved the mango flavor but said it was too expensive "
    "next to White Claw and they would not buy it today."
)
EXTRACT_OK = {
    "themes": ["mango flavor"],
    "competitor_products": ["White Claw"],
    "objections": ["too expensive"],
    "purchase_intent": "unlikely",
    "quotes": ["too expensive next to White Claw"],
}
SUMMARY_QUERY = """
query Summary($recapId: ID!, $isCustom: Boolean!, $generateIfMissing: Boolean!) {
  recapReviewerSummary(
    recapId: $recapId
    isCustom: $isCustom
    generateIfMissing: $generateIfMissing
  ) {
    whatHappened
    cached
    source
    looksOff { code label severity }
  }
}
"""
NOTE = {
    "what_happened": "Shoppers liked the mango flavor.",
    "follow_up_question": "Can you add a table photo?",
}


def _answers(system, *_args, **_kwargs):
    """The comment read and the note use the same helper; tell them apart."""
    return NOTE if system == recap_ai._SUMMARY_SYSTEM else EXTRACT_OK


def _count(mock, system):
    return sum(1 for call in mock.call_args_list if call.args[0] == system)


class _WebRecapCase(AmbassadorsGraphQLTestCase):
    AI_KEY = "test-key"

    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.OPENAI_API_KEY = self.AI_KEY
        settings.GS_BUCKET_NAME = ""
        cache.clear()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Note Ready Co")
        self.event = self.create_event(name="Demo @ Store", tenant=self.tenant)
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Web recap",
            event_type=self.create_event_type(name="Sampling", tenant=self.tenant),
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.section = recap_models.RecapSection.objects.create(
            name="Notes", tenant=self.tenant, created_by=self.sys
        )
        self.image = recap_models.FileType.objects.create(name="image", created_by=self.sys)
        self.staff = self.create_user(
            username="note-admin", email="note-admin@test.com", role=self.roles["spark_admin"]
        )
        self.recap = self._recap()
        self.comment = self._answer(self.recap, "Consumer feedback", NOTES)

    def _recap(self, **kwargs):
        fields = dict(
            name="web recap",
            event=self.event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            total_engagements=12,
            submitted_at=timezone.now(),
            created_by=self.sys,
        )
        fields.update(kwargs)
        return recap_models.CustomRecap.objects.create(**fields)

    def _answer(self, recap, name, value, kind="text"):
        field_type, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
            name=kind, defaults={"created_by": self.sys}
        )
        field, _ = recap_models.CustomField.objects.get_or_create(
            name=name,
            custom_recap_template=self.template,
            defaults={
                "custom_field_type": field_type,
                "recap_section": self.section,
                "created_by": self.sys,
            },
        )
        return recap_models.CustomFieldValue.objects.create(
            custom_recap=recap, custom_field=field, value=value, created_by=self.sys
        )

    def _review(self, recap=None) -> Any:
        return recap_models.RecapAiReview.objects.filter(
            recap_id=(recap or self.recap).id, is_custom=True
        ).first()

    def _note(self, generate=False, recap=None) -> Any:
        return recap_ai.reviewer_summary((recap or self.recap).id, True, generate=generate)


@pytest.mark.django_db(transaction=True)
class TestFinishingJob(_WebRecapCase):
    @pytest.fixture(autouse=True)
    def quiet(self, setup):
        with (
            patch("recaps.mutations._guard_recap_data_quality", new=AsyncMock()) as self.guard,
            patch(
                "recaps.mutations._notify_recap_ready_for_review_to_admins", new=AsyncMock()
            ) as self.notify,
            patch("ambassadors.checkin_web.notify_checkin_recap_submitted"),
            patch("events.walkin_link.try_link_orphan_event"),
            patch("recaps.store_signals.extract_and_save_recap_store_signals"),
            patch("events.recap_store_geocoder.resolve_event_store_location"),
            patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}),
        ):
            yield

    def _status(self):
        self.recap.refresh_from_db()
        return self.recap.finalize_status

    def test_reads_comments_and_writes_the_note_once(self):
        with patch("recaps.recap_ai.generate_json", side_effect=_answers) as ai:
            assert finalize_recap.run_finalize_recap(self.recap.id) is True
            assert finalize_recap.run_finalize_recap(self.recap.id) is True
        assert _count(ai, recap_ai._EXTRACT_SYSTEM) == 1
        assert _count(ai, recap_ai._SUMMARY_SYSTEM) == 1
        assert all(call.kwargs["service_tier"] == "flex" for call in ai.call_args_list)
        saved = self._review()
        assert "White Claw" in saved.feedback_extract["competitor_products"]
        assert saved.summary["what_happened"] == NOTE["what_happened"]
        assert self._status() == "ok"
        self.recap.refresh_from_db()
        assert self.recap.approved is False

    def test_a_refiled_recap_gets_a_new_note(self):
        with patch("recaps.recap_ai.generate_json", side_effect=_answers) as ai:
            finalize_recap.run_finalize_recap(self.recap.id)
            self.recap.total_engagements = 40
            self.recap.save()
            finalize_recap.run_finalize_recap(self.recap.id)
        assert _count(ai, recap_ai._EXTRACT_SYSTEM) == 1, "the comments did not change"
        assert _count(ai, recap_ai._SUMMARY_SYSTEM) == 2

    def test_an_ai_failure_does_not_fail_or_repeat_the_job(self):
        with patch("recaps.recap_ai.prepare_recap_ai", side_effect=RuntimeError("boom")):
            assert finalize_recap.run_finalize_recap(self.recap.id) is True
        with patch("recaps.recap_ai.generate_json", side_effect=AiUnavailable("no credit")):
            assert finalize_recap.run_finalize_recap(self.recap.id) is True
        assert self._status() == "ok"
        assert self._review() is None

    def test_the_status_is_saved_before_the_ai_steps(self):
        seen = []
        with patch(
            "recaps.recap_ai.prepare_recap_ai", side_effect=lambda *_a: seen.append(self._status())
        ):
            finalize_recap.run_finalize_recap(self.recap.id)
        assert seen == ["ok"]

    def test_an_approved_recap_gets_no_note(self):
        self.recap.approved = True
        self.recap.save()
        with patch("recaps.recap_ai.generate_json", side_effect=_answers) as ai:
            finalize_recap.run_finalize_recap(self.recap.id)
        assert _count(ai, recap_ai._EXTRACT_SYSTEM) == 1
        assert _count(ai, recap_ai._SUMMARY_SYSTEM) == 0

    def test_filing_never_waits_for_the_ai_steps(self):
        """Without the task queue the job runs inside the filing request."""
        release = threading.Event()
        started = threading.Event()
        finished = threading.Event()

        def _slow(*_args):
            started.set()
            release.wait(20)
            finished.set()

        before = set(threading.enumerate())
        with patch("recaps.recap_ai.prepare_recap_ai", side_effect=_slow):
            finalize_recap.enqueue_finalize_recap(self.recap.id)
            returned_first = not finished.is_set()
            assert started.wait(10), "the steps still run, on their own thread"
            release.set()
            for thread in set(threading.enumerate()) - before:
                thread.join(10)
        assert returned_first
        assert self.notify.await_count == 1
        assert self._status() == "ok"


@pytest.mark.django_db(transaction=True)
class TestNoteFollowsTheRecap(_WebRecapCase):
    @pytest.fixture(autouse=True)
    def screened(self, setup):
        with patch(
            "recaps.recap_ai.moderate_content", return_value={"flagged": False}
        ) as self.moderate:
            yield

    def _photo(self, name="a.jpg"):
        return recap_models.CustomRecapFile.objects.create(
            name=name,
            url=f"recap_files/{name}",
            custom_recap=self.recap,
            file_type=self.image,
            created_by=self.sys,
        )

    def test_the_note_goes_stale_only_when_what_was_filed_changes(self):
        photo = self._photo()
        with patch("recaps.recap_ai.generate_json", return_value=NOTE):
            self._note(generate=True)
        assert self._note()["cached"] is True

        # None of these change what was filed.
        self.recap.approved = True
        self.recap.data_quality_flags = "Engagements look high"
        self.recap.save()
        photo.url = "recap_files/converted.jpg"
        photo.save()
        assert self._note()["cached"] is True

        self.comment.value = NOTES + " Two asked for a lime one."
        self.comment.save()
        shown = self._note()
        assert shown["cached"] is False and shown["stale"] is True
        assert NOTE["what_happened"] not in shown["what_happened"]
        assert "12" in shown["what_happened"], "the filed facts are shown instead"

        self.comment.value = NOTES
        self.comment.save()
        assert self._note()["cached"] is True
        self._photo("b.jpg")
        assert self._note()["stale"] is True

    def test_a_failed_call_saves_nothing_and_can_be_tried_again(self):
        for answer in (None, AiUnavailable("no credit")):
            with patch("recaps.recap_ai.generate_json", side_effect=[answer]):
                shown = self._note(generate=True)
            assert shown["source"] == "rules" and shown["cached"] is False
            assert self._review() is None
        with patch("recaps.recap_ai.generate_json", return_value=NOTE):
            assert self._note(generate=True)["source"] == "model"

    def test_a_failed_redo_keeps_a_safety_warning_and_the_old_note_stays_hidden(self):
        self.moderate.return_value = {"flagged": True, "categories": ["violence"]}
        with patch("recaps.recap_ai.generate_json", return_value=NOTE):
            self._note(generate=True)
        self.moderate.return_value = {"flagged": False}
        self.recap.total_engagements = 40
        self.recap.save()
        with patch("recaps.recap_ai.generate_json", return_value=None):
            shown = self._note(generate=True)
        assert "violence" in shown["safety_warning"]
        assert "40" in shown["what_happened"]
        assert "violence" in self._note()["safety_warning"]

    def test_a_safety_warning_is_kept_when_the_note_could_not_be_written(self):
        self.moderate.return_value = {"flagged": True, "categories": ["violence"]}
        with patch("recaps.recap_ai.generate_json", return_value=None):
            self._note(generate=True)
        shown = self._note()
        assert "violence" in shown["safety_warning"]
        assert shown["cached"] is False, "still no note, so the button can write one"

    def test_notes_saved_before_this_change(self):
        review = recap_models.RecapAiReview.objects.create(
            recap_id=self.recap.id,
            is_custom=True,
            summary={"what_happened": "An older note.", "source": "model"},
        )
        # Nothing says whether it still matches the recap, so while the recap
        # waits for review it is written again, once. After that it stays.
        shown = self._note()
        assert shown["what_happened"] != "An older note."
        assert shown["stale"] is True
        recap_models.CustomRecap.objects.filter(id=self.recap.id).update(approved=True)
        assert self._note()["what_happened"] == "An older note."
        recap_models.CustomRecap.objects.filter(id=self.recap.id).update(approved=False)
        # Plain facts an old failed call left behind are not a note.
        review.summary = {"what_happened": "Facts.", "source": "rules"}
        review.save()
        assert self._note()["cached"] is False
        with patch("recaps.recap_ai.generate_json", return_value=NOTE):
            assert self._note(generate=True)["source"] == "model"

    def test_opening_a_changed_recap_starts_one_new_note(self):
        with patch("recaps.recap_ai.generate_json", return_value=NOTE):
            self._note(generate=True)
        self.recap.total_engagements = 40
        self.recap.save()
        variables = {
            "recapId": str(self.recap.id), "isCustom": True, "generateIfMissing": False,
        }

        def _open():
            from asgiref.sync import async_to_sync

            return async_to_sync(self._execute_query_authenticated)(
                SUMMARY_QUERY, variables, self.staff, self.endpoint_path
            )

        with patch("recaps.recap_ai.start_recap_ai") as start:
            first = _open()
            _open()
        assert first.errors is None, first.errors
        assert first.data["recapReviewerSummary"]["cached"] is False
        start.assert_called_once_with(self.recap.id, True)

        cache.clear()
        self.recap.approved = True
        self.recap.save()
        with patch("recaps.recap_ai.start_recap_ai") as start:
            _open()
        start.assert_not_called()


@pytest.mark.django_db(transaction=True)
class TestCommentsStaffChange(_WebRecapCase):
    """A comment staff took out or corrected must not reach the client."""

    @pytest.fixture(autouse=True)
    def read_once(self, setup):
        with (
            patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}) as self.mod,
            patch("recaps.recap_ai.generate_json", side_effect=_answers) as self.ai,
        ):
            recap_ai.extract_recap_feedback(self.recap.id, True)
            assert self._review().feedback_extract["quotes"] == EXTRACT_OK["quotes"]
            yield

    def _change(self, value):
        self.comment.value = value
        self.comment.save()
        self.recap.approved = True
        self.recap.save()

    def _client_sees(self):
        from recaps.voice_intelligence import build_voice_intelligence

        cache.clear()
        voice = build_voice_intelligence(self.tenant.id)
        return voice["recaps_analyzed"], [q["quote"] for q in voice["verbatim_quotes"]]

    def test_the_client_never_gets_a_read_of_other_comments(self):
        self._change(NOTES)
        assert self._client_sees() == (1, EXTRACT_OK["quotes"])
        for value in ("", "Shoppers asked where to buy it near home this weekend."):
            self._change(value)
            assert self._client_sees() == (0, [])

    @pytest.mark.parametrize("why", ["thin", "held", "unavailable"])
    def test_reading_again_drops_the_old_read(self, why):
        self.mod.return_value = {"flagged": why == "held", "categories": []}
        self.ai.side_effect = AiUnavailable("no credit")
        self._change("" if why == "thin" else NOTES + " One wanted a refund.")
        assert recap_ai.extract_recap_feedback(self.recap.id, True) == why
        assert self._review().feedback_extract is None

    @pytest.mark.parametrize("read_meanwhile", [False, True])
    def test_an_edit_during_the_call_is_not_lost(self, read_meanwhile):
        """The old answer is never saved for the new comment. The edit's own
        reading is kept when it finished first, otherwise the job reads it."""
        from recaps.saved_text import waiting_tags

        self._change(NOTES + " One wanted a refund.")
        newer = {**EXTRACT_OK, "objections": ["refund"]}

        def _edited(*_a, **_k):
            self._change(NOTES + " Two wanted a refund.")
            if read_meanwhile:
                self.ai.side_effect = lambda *_a, **_k: newer
                assert recap_ai.extract_recap_feedback(self.recap.id, True) == "saved"
            return EXTRACT_OK

        self.ai.side_effect = _edited
        assert recap_ai.extract_recap_feedback(self.recap.id, True) == "changed"
        saved = self._review().feedback_extract
        assert (saved and saved["objections"]) == (["refund"] if read_meanwhile else None)
        assert waiting_tags(self.tenant.id).exists() == (not read_meanwhile)

    def test_the_catch_up_job_drops_reads_of_removed_comments(self):
        self._change("")
        call_command("read_missed_recap_comments", stdout=StringIO())
        assert self._review().feedback_extract is not None, "counting writes nothing"
        call_command("read_missed_recap_comments", "--apply", stdout=StringIO())
        assert self._review().feedback_extract is None

    @pytest.mark.asyncio
    async def test_a_staff_edit_reads_the_comments_again(self):
        before = set(threading.enumerate())
        result = await self._execute_query_authenticated(
            """mutation Edit($input: UpdateCustomRecapInput!) {
                 updateCustomRecap(input: $input) { success message }
               }""",
            {
                "input": {
                    "id": str(self.recap.id),
                    "eventId": str(self.event.id),
                    "customRecapTemplateId": str(self.template.id),
                    "name": self.recap.name,
                    "customFieldValues": [
                        {
                            "customFieldId": str(self.comment.custom_field.pk),
                            "customFieldValueId": str(self.comment.id),
                            "value": "They said White Claw is what they buy most weeks.",
                        }
                    ],
                }
            },
            self.staff,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        assert result.data["updateCustomRecap"]["success"] is True, result.data
        for thread in set(threading.enumerate()) - before:
            thread.join(5)
        saved = await sync_to_async(self._review)()
        assert saved.feedback_extract["quotes"] == []
        assert saved.feedback_extract["competitor_products"] == ["White Claw"]
        assert _count(self.ai, recap_ai._SUMMARY_SYSTEM) == 0


@pytest.mark.django_db(transaction=True)
class TestCatchUpCommand(_WebRecapCase):
    @pytest.fixture(autouse=True)
    def approved(self, setup):
        recap_models.CustomRecap.objects.update(approved=True)
        with patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}):
            yield

    def _run(self, *args):
        out = StringIO()
        call_command("read_missed_recap_comments", *args, stdout=out)
        assert "mango" not in out.getvalue()
        return out.getvalue()

    def test_counts_by_default_and_writes_only_with_apply(self):
        thin = self._recap(approved=True)
        self._answer(thin, "Consumer feedback", "nice")
        waiting_for_review = self._recap()
        self._answer(waiting_for_review, "Consumer feedback", NOTES)
        archived = self._recap(approved=True, archived_at=timezone.now())
        self._answer(archived, "Consumer feedback", NOTES)

        with patch("recaps.recap_ai.generate_json", return_value=EXTRACT_OK) as ai:
            out = self._run()
            assert "not read yet 1," in out and "too little text 1" in out
            assert "would read 1 of 1" in out
            ai.assert_not_called()
            assert self._review() is None

            assert "read 1, not read 0, left 0" in self._run("--apply")
            assert ai.call_count == 1
            assert self._review().feedback_extract["competitor_products"] == ["White Claw"]
            assert "already read 1," in self._run("--apply")
            assert ai.call_count == 1, "unchanged comments are not sent again"

            self.comment.value = NOTES + " One wanted a refund."
            self.comment.save()
            assert "not read yet 1," in self._run()

    def test_limit_and_brand(self):
        other = self._recap(approved=True)
        self._answer(other, "Consumer feedback", NOTES)
        with patch("recaps.recap_ai.generate_json", return_value=EXTRACT_OK) as ai:
            assert "not read yet 0," in self._run("--tenant", str(self.tenant.id + 999))
            assert "read 1, not read 0, left 1" in self._run("--apply", "--limit", "1")
        assert ai.call_count == 1

    def test_a_failed_call_is_not_saved_as_read(self):
        for _ in range(4):
            extra = self._recap(approved=True)
            self._answer(extra, "Consumer feedback", NOTES)
        with patch("recaps.recap_ai.generate_json", return_value=None) as ai:
            out = self._run("--apply")
        assert "stopped: the AI service is not answering" in out
        assert ai.call_count == 3
        assert not recap_models.RecapAiReview.objects.exists()

    def test_it_pauses_at_the_spending_warning(self):
        from utils.ai_telemetry import is_daily_spend_cap_exceeded, record_ai_usage

        asked = []

        def _reply(*_args, **_kwargs):
            asked.append(is_daily_spend_cap_exceeded())
            return None if asked[-1] else EXTRACT_OK

        limits = {"OPENAI_DAILY_SPEND_WARN_USD": 5.0, "OPENAI_DAILY_SPEND_CAP_USD": 10.0}
        cache.clear()
        with (
            override_settings(**limits),
            patch("utils.ai_telemetry._alert_on_spend"),
            patch("recaps.recap_ai.generate_json", side_effect=_reply),
        ):
            record_ai_usage(kind="seed", model="gpt-6-luna", cost_override_usd=6.0)
            assert "read 0, not read 1, left 1" in self._run("--apply")
            assert asked == [True]
            assert is_daily_spend_cap_exceeded() is False, "other AI work goes on"
        cache.clear()

    def test_it_starts_no_more_recaps_when_the_time_is_up(self):
        with (
            patch("recaps.management.commands.read_missed_recap_comments.time") as clock,
            patch("recaps.recap_ai.generate_json", return_value=EXTRACT_OK) as ai,
        ):
            clock.monotonic.side_effect = [0.0, 600.0]
            out = self._run("--apply", "--max-seconds", "600")
        ai.assert_not_called()
        assert "stopped: out of time" in out and "left 1" in out

    def test_retry_empty_reads_again_only_when_asked(self):
        nothing = {
            "themes": [], "competitor_products": [], "objections": [],
            "purchase_intent": "not_stated", "quotes": [],
        }
        with patch("recaps.recap_ai.generate_json", return_value=nothing):
            self._run("--apply")
        with patch("recaps.recap_ai.generate_json", return_value=EXTRACT_OK) as ai:
            assert "nothing found 1," in self._run("--apply")
            ai.assert_not_called()
            self._run("--apply", "--retry-empty")
            assert ai.call_count == 1
        assert self._review().feedback_extract is not None


@pytest.mark.django_db(transaction=True)
class TestNotSeenInPhotos(_WebRecapCase):
    AI_KEY = ""

    @pytest.fixture(autouse=True)
    def catalog(self, setup):
        kind = event_models.ProductType.objects.create(
            name="Seltzer", tenant=self.tenant, created_by=self.sys
        )
        self.lime, self.mango, self.peach = (
            event_models.Product.objects.create(
                name=name, product_type=kind, tenant=self.tenant, created_by=self.sys
            )
            for name in ("Lime", "Mango", "Peach")
        )
        self.kind = kind

    def _sampled(self, product, quantity=5):
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=self.recap, product=product, quantity=quantity, created_by=self.sys
        )

    def _photo(self, name, *, seen=(), status="tagged", reason="", tag=True):
        photo = recap_models.CustomRecapFile.objects.create(
            name=name,
            url=f"recap_files/{name}",
            custom_recap=self.recap,
            file_type=self.image,
            content_sha256="a" * 64,
            created_by=self.sys,
        )
        if tag:
            RecapPhotoTag.objects.create(
                custom_recap_file=photo,
                tenant=self.tenant,
                status=status,
                excluded_reason=reason,
                product_ids=[p.id for p in seen],
                source_path=photo.url.name,
                source_sha="a" * 64,
            )
        return photo

    def _label(self):
        note = not_seen_in_photos(self.recap.id)
        return note and note["label"]

    def test_names_a_reported_product_no_photo_shows(self):
        self._sampled(self.lime)
        self._sampled(self.mango)
        self._sampled(self.peach, quantity=0)
        self._photo("table.jpg", seen=[self.lime])
        self._photo("receipt.jpg", status="excluded", reason="receipt")
        self._photo("notes.pdf", tag=False)
        assert self._label() == "Not seen in photos: Mango"

    def test_reads_ticked_choices_and_units_sold(self):
        self._answer(
            self.recap,
            "Products Sampled",
            json.dumps(["Seltzer — Lime", "Seltzer — Mango", "Seltzer — Unknown"]),
            kind="multi_select",
        )
        self._answer(self.recap, "Units sold: Peach", "3", kind="number")
        self._photo("table.jpg", seen=[self.lime])
        assert self._label() == "Not seen in photos: Mango, Peach"

    def test_says_nothing_when_all_products_were_seen_across_photos(self):
        self._sampled(self.lime)
        self._sampled(self.mango)
        self._photo("one.jpg", seen=[self.lime])
        self._photo("two.jpg", seen=[self.mango])
        assert self._label() is None

    def test_another_pack_of_the_same_product_counts_as_seen(self):
        packs = event_models.ProductType.objects.create(
            name="Variety pack", tenant=self.tenant, created_by=self.sys
        )
        lime_pack = event_models.Product.objects.create(
            name="Lime", product_type=packs, tenant=self.tenant, created_by=self.sys
        )
        self._sampled(self.lime)
        self._photo("one.jpg", seen=[lime_pack])
        assert self._label() is None

    def test_says_nothing_without_photos_or_until_one_product_is_seen(self):
        self._sampled(self.mango)
        assert self._label() is None
        self._photo("crowd.jpg")
        assert self._label() is None

    def test_says_nothing_while_a_photo_is_untagged_unreadable_or_replaced(self):
        self._sampled(self.mango)
        good = self._photo("one.jpg", seen=[self.lime])
        assert self._label() == "Not seen in photos: Mango"
        cases: list[dict[str, Any]] = [
            {"tag": False},
            {"status": "unreadable"},
            {"status": "excluded", "reason": "moderation"},
        ]
        for extra in cases:
            photo = self._photo("two.jpg", **extra)
            assert self._label() is None, extra
            RecapPhotoTag.objects.filter(custom_recap_file=photo).delete()
            photo.delete()
        good.url = "recap_files/replaced.jpg"
        good.save()
        assert self._label() is None

    def test_a_product_the_tagger_never_looks_for_is_not_mentioned(self):
        self._sampled(self.mango)
        self._photo("one.jpg", seen=[self.lime])
        with patch("photo_library.vision.MAX_CATALOG_IN_PROMPT", 1):
            assert self._label() is None

    def test_a_product_added_after_the_photos_were_tagged_is_not_mentioned(self):
        self._photo("one.jpg", seen=[self.lime])
        late = event_models.Product.objects.create(
            name="Yuzu", product_type=self.kind, tenant=self.tenant, created_by=self.sys
        )
        self._sampled(late)
        assert self._label() is None

    def test_long_lists_are_cut_and_the_reads_do_not_grow(self, django_assert_num_queries):
        for name in ("Berry", "Cherry", "Grape", "Melon"):
            product = event_models.Product.objects.create(
                name=name, product_type=self.kind, tenant=self.tenant, created_by=self.sys
            )
            self._sampled(product)
        for index in range(6):
            self._photo(f"p{index}.jpg", seen=[self.lime])
        with django_assert_num_queries(6):
            label = self._label()
        assert label == "Not seen in photos: Berry, Cherry, Grape and 1 more"

    def test_it_is_a_line_on_the_note_and_never_a_review_check(self):
        before = flagged_review_checks(self.recap.id, True, include_staff_only=True)
        self._sampled(self.lime)
        self._sampled(self.mango)
        self._photo("table.jpg", seen=[self.lime])
        note = self._note()
        assert note["looks_off"][-1] == {
            "code": "not_seen_in_photos",
            "label": "Not seen in photos: Mango",
            "severity": "low",
        }
        assert "photos: Mango" not in note["follow_up_question"]
        # Badges, triage and bulk approve all read these two.
        for staff in (True, False):
            checks = recap_review_checks(self.recap.id, True, include_staff_only=staff)
            assert "not_seen_in_photos" not in {c["code"] for c in checks}
        after = flagged_review_checks(self.recap.id, True, include_staff_only=True)
        assert {f["code"] for f in after} <= {f["code"] for f in before}

        with override_settings(OPENAI_API_KEY="test-key"), patch(
            "recaps.recap_ai.moderate_content", return_value={"flagged": False}
        ), patch("recaps.recap_ai.generate_json", return_value=NOTE) as ai:
            self._note(generate=True)
        assert "Not seen in photos" not in ai.call_args.args[1]

    @pytest.mark.asyncio
    async def test_a_client_never_gets_it(self):
        def _prepare():
            self._sampled(self.mango)
            self._photo("table.jpg", seen=[self.lime])
            recap_models.CustomRecap.objects.update(approved=True)
            client = self.create_user(
                username="note-client", email="note-client@test.com", role=self.roles["client"]
            )
            self.create_tenanted_user(client, self.tenant)
            return client

        client = await sync_to_async(_prepare)()
        variables = {
            "recapId": str(self.recap.id), "isCustom": True, "generateIfMissing": False,
        }
        shown = await self._execute_query_authenticated(
            SUMMARY_QUERY, variables, self.staff, self.endpoint_path
        )
        assert "Not seen in photos: Mango" in str(shown.data)
        hidden = await self._execute_query_authenticated(
            SUMMARY_QUERY, variables, client, self.endpoint_path
        )
        assert hidden.errors is None, hidden.errors
        assert hidden.data["recapReviewerSummary"] is None
