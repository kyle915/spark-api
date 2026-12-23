"""Text copied from a recap's answers follows the answers.

``store_signals`` and ``feedback_extract`` are made when a recap is filed. These
tests edit and approve through the website's GraphQL and read through every
page and connector tool that shows the two copies."""

from __future__ import annotations

import json
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ambassadors.models import AmbassadorEvent
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.recap_ai import _source_hash, extract_recap_feedback
from recaps.saved_text import MARK_KEY, make_waiting_tags, read_signals, waiting_tags
from recaps.store_signals import extract_and_save_recap_store_signals
from utils.ai_text import AiUnavailable

from .test_mcp import call, connect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

PASSWORD = "Correct-Horse-Battery-9"
STAFF, BRAND, DISTRIBUTOR = "sam@staff.test", "cara@brand.test", "dina@distributor.test"

COMMENT, NOTE, INTERNAL = "Consumer feedback", "Store notes", "Internal notes"

FIRST = {
    COMMENT: "Too pricey next to Lemonade Co, the aisle was blocked by our own pallet.",
    NOTE: "Down to 4 cans left behind the blocked pallet. Reorder wanted next to the broken fridge.",
}
CORRECTED = {
    COMMENT: "Shoppers enjoyed the lime flavor and will buy again.",
    NOTE: "Down to 9 cans left on the endcap.",
}
OLD_WORDS = ("pallet", "broken fridge", "Lemonade Co", "Too pricey", "too pricey")

TAGS = {
    "themes": ["blocked aisle"],
    "competitor_products": ["Lemonade Co"],
    "objections": ["too pricey"],
    "purchase_intent": None,
    "quotes": ["the aisle was blocked by our own pallet"],
}

CREATE = "mutation($i: CreateCustomRecapInput!){createCustomRecap(input:$i){success message customRecap{uuid}}}"
UPDATE = "mutation($i: UpdateCustomRecapInput!){updateCustomRecap(input:$i){success message}}"
APPROVE = "mutation($i: ApproveCustomRecapInput!){approveCustomRecap(input:$i){success message}}"
SIGN_IN = "mutation($i: ObtainJSONWebTokenInput!){tokenAuth(input:$i){success errors token{token}}}"

PAGES = {
    "account map": (
        "query($t: ID!){accountMapStoreSignals(tenantId:$t){"
        "stockoutRisk reorderOpportunity managerContact managerNote competitorBrand competitorPromo}}"
    ),
    "shelf hub": (
        "query($t: ID!){shelfVoiceHub(tenantId:$t){status stores{stockoutSignal competitorPromo} "
        "competitorPromos{competitorBrand detail}}}"
    ),
    "voice": (
        "query($t: ID!){tenantVoiceIntelligence(tenantId:$t){recapsAnalyzed topObjections{label} "
        "topCompetitors{label} topThemes{label} verbatimQuotes{quote}}}"
    ),
}
TOOLS = (
    ("get_store_signals", {}),
    ("get_voice_intelligence", {}),
    ("get_recommended_next_actions", {}),
    ("get_store_dossier_and_coverage", {"store_query": "Alder"}),
)


def gql(token, query, variables=None, headers=None):
    reply = Client().post(
        "/api/v615204/graphql/clients",
        data=json.dumps({"query": query, "variables": variables or {}}),
        content_type="application/json",
        headers={**({"Authorization": f"JWT {token}"} if token else {}), **(headers or {})},
    ).json()
    assert not reply.get("errors"), reply
    return reply["data"]


def sign_in(email):
    reply = gql(None, SIGN_IN, {"i": {"username": email, "password": PASSWORD}})
    assert reply["tokenAuth"]["success"], reply
    return reply["tokenAuth"]["token"]["token"]


class Brand(AmbassadorsGraphQLTestCase):
    def build(self):
        self.roles = self.setup_default_roles()
        by = self.by = self.get_system_user()
        self.tenant = self.create_tenant(name="Client Brand")
        self.state, _ = event_models.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": by}
        )
        self.kind = event_models.EventType.objects.create(
            name="Retail Sampling", slug="saved-text", tenant=self.tenant, created_by=by
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Form", event_type=self.kind, tenant=self.tenant, created_by=by
        )
        recap_models.FileType.objects.get_or_create(name="Image", defaults={"created_by": by})
        text = recap_models.CustomRecapFieldType.objects.create(name="Text", created_by=by)
        section = recap_models.RecapSection.objects.create(
            name="Notes", tenant=self.tenant, created_by=by
        )
        self.fields = {
            name: recap_models.CustomField.objects.create(
                name=name,
                custom_recap_template=self.template,
                custom_field_type=text,
                recap_section=section,
                created_by=by,
            )
            for name in (COMMENT, NOTE, INTERNAL)
        }
        self.person(STAFF, "spark_admin", member=False, is_staff=True)
        self.person(BRAND, "client")
        distributor_user = self.person(DISTRIBUTOR, "client")
        self.distributor = event_models.Distributor.objects.create(
            name="First Distributor", tenant=self.tenant, created_by=by
        )
        event_models.UserDistributor.objects.create(
            name="rep", user=distributor_user, distributor=self.distributor, created_by=by
        )
        self.ambassador = self.create_ambassador(
            self.person("alex@ambassador.test", "ambassador", first_name="Alex", last_name="Rivers")
        )
        self.staff = sign_in(STAFF)
        return self

    def person(self, email, role, member=True, **extra):
        from gqlauth.models import UserStatus

        user = self.create_user(
            username=email, email=email, role=self.roles[role], password=PASSWORD, **extra
        )
        if member:
            self.create_tenanted_user(user=user, tenant=self.tenant)
        UserStatus.objects.update_or_create(user=user, defaults={"verified": True})
        return user

    def event(self, store, days=3):
        when = timezone.now() - timedelta(days=days)
        shared = {"tenant": self.tenant, "created_by": self.by}
        retailer = event_models.Retailer.objects.create(name=store, **shared)
        place = {
            "address": f"{days} Main St, Fresno, CA",
            "date": when,
            "retailer": retailer,
            "state": self.state,
            "distributor": self.distributor,
        }
        kind, _ = event_models.RequestType.objects.get_or_create(
            name="Retail", tenant=self.tenant, defaults={"created_by": self.by}
        )
        status, _ = event_models.RequestStatus.objects.get_or_create(
            name="Approved", slug="approved", tenant=self.tenant, defaults={"created_by": self.by}
        )
        request = event_models.Request.objects.create(
            name=store, request_type=kind, status=status, **place, **shared
        )
        event = event_models.Event.objects.create(
            name=store,
            start_time=when,
            end_time=when + timedelta(hours=3),
            event_type=self.kind,
            request=request,
            updated_by=self.by,
            **place,
            **shared,
        )
        AmbassadorEvent.objects.create(
            ambassador=self.ambassador, event=event, is_approved=True, updated_by=self.by, **shared
        )
        return event

    def file(self, answers, store="Alder Market", days=3):
        """Filed the way staff file one, with both copies made as a filing does."""
        event = self.event(store, days)
        reply = gql(
            self.staff,
            CREATE,
            {
                "i": {
                    "name": store,
                    "eventId": str(event.id),
                    "customRecapTemplateId": str(self.template.id),
                    "ambassadorId": str(self.ambassador.id),
                    "customFieldValues": [
                        {"customFieldId": str(self.fields[name].id), "value": value}
                        for name, value in answers.items()
                    ],
                }
            },
        )["createCustomRecap"]
        assert reply["success"], reply
        recap = recap_models.CustomRecap.objects.get(uuid=reply["customRecap"]["uuid"])
        extract_and_save_recap_store_signals(recap.pk)
        recap.refresh_from_db()
        return recap

    def save_tags(self, recap, tags=TAGS, digest="made-from-other-answers"):
        recap_models.RecapAiReview.objects.update_or_create(
            recap_id=recap.pk,
            is_custom=True,
            defaults={
                "feedback_extract": tags,
                "feedback_source_hash": digest,
                "extracted_at": timezone.now(),
            },
        )

    def tags(self, recap):
        return (
            recap_models.RecapAiReview.objects.filter(recap_id=recap.pk, is_custom=True)
            .values_list("feedback_extract", flat=True)
            .first()
        )

    def edit(self, recap, answers):
        saved = dict(
            recap_models.CustomFieldValue.objects.filter(custom_recap=recap).values_list(
                "custom_field_id", "id"
            )
        )
        reply = gql(
            self.staff,
            UPDATE,
            {
                "i": {
                    "id": str(recap.id),
                    "name": recap.name,
                    "eventId": str(recap.event_id),
                    "customRecapTemplateId": str(self.template.id),
                    "ambassadorId": str(recap.ambassador_id),
                    "customFieldValues": [
                        {
                            "customFieldId": str(self.fields[name].id),
                            "customFieldValueId": str(saved[self.fields[name].id]),
                            "value": value,
                        }
                        for name, value in answers.items()
                    ],
                }
            },
        )["updateCustomRecap"]
        assert reply["success"], reply

    def approve(self, recap):
        reply = gql(self.staff, APPROVE, {"i": {"id": str(recap.id), "approved": True}})
        assert reply["approveCustomRecap"]["success"], reply

    def pages(self, email):
        """``{page: what this person reads on the website}``."""
        cache.clear()
        token, brand = sign_in(email), str(self.tenant.id)
        seen = {
            name: json.dumps(gql(token, query, {"t": brand}), ensure_ascii=False)
            for name, query in PAGES.items()
        }
        from recaps.store_places import tenant_places

        event_id = event_models.Event.objects.order_by("id").values_list("id", flat=True)[0]
        key = tenant_places(self.tenant.id).for_event_ids([event_id])[event_id]
        seen["store page"] = json.dumps(
            gql(
                token,
                "query($t: ID!,$k: String!){storeProfile(tenantId:$t,storeKey:$k){fieldSignals{"
                "managerContact managerNote reorderDetail competitorBrand competitorDetail stockoutDetail}}}",
                {"t": brand, "k": key},
            )
        )
        return seen

    def tools(self, email):
        """``{connector tool: what this person's assistant reads}``."""
        cache.clear()
        c = Client()
        token = connect(c, email, PASSWORD, self.tenant)["access_token"]
        seen = {}
        for name, args in TOOLS:
            result = call(c, token, name, args)
            assert not result.get("isError"), (name, result)
            seen[name] = json.dumps(result["structuredContent"], ensure_ascii=False)
        return seen

    def all(self, email):
        return {**self.pages(email), **self.tools(email)}


def found(seen, words):
    return {
        name: hits for name, text in seen.items() if (hits := [w for w in words if w in text])
    }


@pytest.fixture
def brand(transactional_db, settings):
    settings.OPENAI_API_KEY = ""
    return Brand().build()


@pytest.fixture(autouse=True)
def _no_background_reading():
    """An edit also starts a reading on a thread of its own, tested in
    ``test_recap_note_ready``. Here it would answer inside another call's mock."""
    with (
        patch("recaps.recap_ai.start_recap_ai"),
        patch("recaps.mutations.start_recap_ai"),
    ):
        yield


# ─── Edits and approvals ────────────────────────────────────────────


def test_a_corrected_answer_replaces_the_saved_text(brand, settings):
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    assert "pallet" in json.dumps(recap.store_signals)

    # A key is set, and saving still never waits for a model.
    settings.OPENAI_API_KEY = "test"
    with (
        patch("recaps.recap_ai.generate_json", side_effect=AssertionError("model call")),
        patch("recaps.store_signals.generate_json", side_effect=AssertionError("model call")),
    ):
        brand.edit(recap, CORRECTED)
    recap.refresh_from_db()
    assert "9 cans left" in recap.store_signals["stockout_risk"]["detail"]
    assert not found({"signals": json.dumps(recap.store_signals)}, OLD_WORDS)
    assert brand.tags(recap) is None

    brand.approve(recap)
    for seen in (brand.all(BRAND), brand.all(DISTRIBUTOR), brand.pages(STAFF)):
        assert found(seen, OLD_WORDS) == {}
        for name in {"account map", "store page", "get_store_signals"} & seen.keys():
            assert "9 cans left" in seen[name], name


def test_approval_refreshes_a_copy_made_from_other_answers(brand):
    recap = brand.file(CORRECTED)
    stale = brand.file(FIRST, store="Cedar Market", days=4).store_signals
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=stale)
    brand.save_tags(recap)

    brand.approve(recap)

    recap.refresh_from_db()
    assert "9 cans left" in recap.store_signals["stockout_risk"]["detail"]
    assert not found({"signals": json.dumps(recap.store_signals)}, OLD_WORDS)
    assert brand.tags(recap) is None


def test_an_edit_elsewhere_keeps_both_copies(brand):
    recap = brand.file(FIRST)
    brand.save_tags(recap, digest=_source_hash([FIRST[COMMENT], FIRST[NOTE]]))
    written = {**recap.store_signals, "stockout_risk": {"flagged": True, "detail": "Low on cans"}}
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=written)

    brand.edit(recap, FIRST)
    brand.approve(recap)

    recap.refresh_from_db()
    assert recap.store_signals == written
    assert brand.tags(recap) == TAGS
    assert "Low on cans" in brand.pages(BRAND)["account map"]


def test_signals_saved_before_the_mark_are_kept(brand):
    """Nothing says which answers they came from, and the rules cannot find
    again what a model read."""
    recap = brand.file(FIRST)
    written = {
        **recap.store_signals,
        "stockout_risk": {"flagged": True, "detail": "Shelf nearly empty by five"},
    }
    del written[MARK_KEY]
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=written)

    brand.approve(recap)
    recap.refresh_from_db()
    assert recap.store_signals == written

    brand.edit(recap, CORRECTED)
    recap.refresh_from_db()
    assert recap.store_signals == written
    # The brand still only gets what the answers say now.
    page = brand.pages(BRAND)["account map"]
    assert "9 cans left" in page and "nearly empty" not in page


def test_a_failed_rebuild_leaves_nothing(brand):
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    with patch("recaps.store_signals._gather_recap_free_text", side_effect=RuntimeError("down")):
        brand.edit(recap, CORRECTED)
    recap.refresh_from_db()
    assert recap.store_signals is None
    assert brand.tags(recap) is None
    # The pages work it out from the answers.
    brand.approve(recap)
    assert "9 cans left" in brand.pages(BRAND)["account map"]


def test_the_background_worker_makes_the_tags_again(brand):
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    with (
        patch("utils.queues.rq_is_enabled", return_value=True),
        patch("utils.queues.Queue.add") as add,
    ):
        brand.edit(recap, CORRECTED)
    assert (extract_recap_feedback, recap.pk, True) in [c.args for c in add.call_args_list]


def test_the_scheduled_job_makes_the_tags_again(brand, settings):
    """Without a background worker, which is how the website runs."""
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    draft = brand.file(FIRST, store="Cedar Market", days=4)
    brand.save_tags(draft)
    for each in (recap, draft):
        brand.edit(each, CORRECTED)
    brand.approve(recap)
    assert "lime" not in brand.pages(BRAND)["voice"]

    settings.OPENAI_API_KEY = "test"
    asked = []

    def model(system, prompt, **kwargs):
        asked.append(prompt)
        return dict(TAGS, themes=["lime flavor"], quotes=["Shoppers enjoyed the lime flavor"])

    def job(*args, answer=model):
        asked.clear()
        out = StringIO()
        with (
            patch("recaps.recap_ai.generate_json", side_effect=answer),
            patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}),
            patch("recaps.feedback_themes.gather_comments", return_value=([], False)),
        ):
            call_command("prebuild_feedback_themes", *args, stdout=out)
        return out.getvalue()

    assert "1 waiting, 0 made" in job("--dry-run")
    assert asked == [] and brand.tags(recap) is None
    # The model does not answer: the recap waits for the next run.
    assert "1 waiting, 0 made" in job(answer=AiUnavailable("busy"))
    # Another brand's run leaves it alone.
    assert "waiting" not in job("--tenant", str(brand.create_tenant(name="Other Brand").id))

    assert "1 waiting, 1 made" in job("--tenant", str(brand.tenant.id))
    assert len(asked) == 1 and "lime flavor" in asked[0]
    assert brand.tags(recap)["quotes"] == ["Shoppers enjoyed the lime flavor"]
    assert "Shoppers enjoyed the lime flavor" in brand.pages(BRAND)["voice"]
    # The recap nobody approved yet costs nothing, and a second run finds none.
    assert brand.tags(draft) is None
    assert "waiting" not in job() and asked == []


def test_the_scheduled_job_gives_up_on_a_comment_that_gives_nothing(brand, settings):
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    brand.edit(recap, {COMMENT: "Good.", NOTE: "Fine."})
    brand.approve(recap)
    settings.OPENAI_API_KEY = "test"
    runs = 0
    with patch("recaps.recap_ai.generate_json", side_effect=AssertionError("model call")):
        while waiting_tags(brand.tenant.id).exists():
            assert make_waiting_tags(until=time.monotonic() + 60) == 0
            runs += 1
            assert runs < 20
    assert runs > 1
    assert brand.tags(recap) is None


def test_a_comment_the_job_gave_up_on_is_tried_again_after_an_edit(brand, settings):
    settings.OPENAI_API_KEY = "test"
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    brand.edit(recap, CORRECTED)
    brand.approve(recap)

    def job(answer):
        with (
            patch("recaps.recap_ai.generate_json", side_effect=answer) as model,
            patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}),
        ):
            make_waiting_tags(until=time.monotonic() + 60)
        return model.call_count

    runs = 0
    while waiting_tags(brand.tenant.id).exists():
        assert job(AiUnavailable("down")) == 1
        runs += 1
        assert runs < 20
    assert job([TAGS]) == 0

    brand.edit(recap, FIRST)
    assert job([TAGS]) == 1
    assert brand.tags(recap)["themes"] == TAGS["themes"]


def test_a_comment_edited_during_the_model_call_waits_for_the_next_run(brand, settings):
    settings.OPENAI_API_KEY = "test"
    recap = brand.file(FIRST)
    brand.save_tags(recap)
    brand.edit(recap, CORRECTED)
    brand.approve(recap)

    def edited_meanwhile(*_args, **_kwargs):
        brand.edit(recap, FIRST)
        return TAGS

    for answer, made in ((edited_meanwhile, 0), (lambda *_a, **_k: TAGS, 1)):
        with (
            patch("recaps.recap_ai.generate_json", side_effect=answer),
            patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}),
        ):
            assert make_waiting_tags(until=time.monotonic() + 60) == made
        assert (brand.tags(recap) is not None) == bool(made)


def test_every_way_to_approve_refreshes_the_copies(brand):
    from pilot.models import CanonicalVisit, VisitSubmissionSource

    old = brand.file(FIRST, store="Old Market", days=9).store_signals

    def stale(store, days):
        recap = brand.file(CORRECTED, store=store, days=days)
        recap_models.CustomRecap.objects.filter(pk=recap.pk).update(
            store_signals=old, submitted_at=timezone.now()
        )
        brand.save_tags(recap)
        return recap

    def check(recap):
        recap.refresh_from_db()
        assert recap.approved
        assert "9 cans left" in recap.store_signals["stockout_risk"]["detail"]
        assert brand.tags(recap) is None

    # On the visit page of a brand's workspace.
    recap = stale("Dogwood Market", 5)
    visit = CanonicalVisit.objects.create(
        tenant=brand.tenant, store_label="Dogwood Market", visit_date=timezone.now().date()
    )
    VisitSubmissionSource.objects.create(
        tenant=brand.tenant, canonical_visit=visit, custom_recap=recap
    )
    reply = gql(
        brand.staff,
        "mutation($v: String!){approveCanonicalVisitRecap(visitUuid:$v){ok error}}",
        {"v": str(visit.uuid)},
        {"X-Spark-Tenant": str(brand.tenant.uuid)},
    )["approveCanonicalVisitRecap"]
    assert reply["ok"], reply
    check(recap)

    # By the command for recaps filed at walk-up events.
    recap = stale("Elm Market", 6)
    shelf_photo(brand, recap)
    with patch(
        "recaps.management.commands.approve_feel_free_walkup_recaps.is_feel_free_tenant",
        return_value=True,
    ):
        call_command(
            "approve_feel_free_walkup_recaps", "--since=2026-01-01", "--apply", stdout=StringIO()
        )
    check(recap)


def test_filing_again_from_the_check_in_page_starts_clean(brand):
    from django.urls import reverse

    from events.checkin_tokens import make_checkin_session_token

    event = brand.event("Birch Market")
    event_models.Event.objects.filter(pk=event.pk).update(walkup_code="CB-AGAIN")

    def file(note):
        reply = Client().post(
            reverse("events.public_checkin_recap", kwargs={"code": "CB-AGAIN"}),
            data={
                "session": make_checkin_session_token(event.id, brand.ambassador.id),
                "fieldValues": [{"customFieldId": brand.fields[NOTE].id, "value": note}],
                "files": [{"blobName": f"recap_files/checkin/{event.uuid}/a.jpg"}],
            },
            content_type="application/json",
        )
        assert reply.status_code == 200, reply.content
        return recap_models.CustomRecap.objects.get(event=event)

    # The background step that reads the answers has not run yet.
    with patch("ambassadors.finalize_recap.enqueue_finalize_recap"):
        recap = file(FIRST[NOTE])
        extract_and_save_recap_store_signals(recap.pk)
        brand.save_tags(recap)
        recap = file(CORRECTED[NOTE])
    assert recap.store_signals is None
    assert brand.tags(recap) is None


def test_a_standard_recap_drops_its_tags_when_a_comment_changes(brand):
    from recaps.saved_text import refresh_saved_text

    event = brand.event("Birch Market")
    recap = recap_models.Recap.objects.create(
        name="standard", event=event, created_by=brand.by, updated_by=brand.by
    )
    comment = recap_models.ConsumerFeedback.objects.create(
        recap=recap, feedback=FIRST[COMMENT], created_by=brand.by, updated_by=brand.by
    )
    review = recap_models.RecapAiReview.objects.create(
        recap_id=recap.pk,
        is_custom=False,
        feedback_extract=TAGS,
        feedback_source_hash=_source_hash([FIRST[COMMENT]]),
        extracted_at=timezone.now(),
    )
    refresh_saved_text(recap)
    review.refresh_from_db()
    assert review.feedback_extract == TAGS

    comment.feedback = CORRECTED[COMMENT]
    comment.save()
    refresh_saved_text(recap)
    review.refresh_from_db()
    assert review.feedback_extract is None


# ─── Rows saved earlier ─────────────────────────────────────────────


def shelf_photo(brand, recap):
    """A read shelf photo, which puts the store on the shelf page."""
    kind = recap_models.FileType.objects.get(name="Image")
    category = recap_models.FileRecapCategory.objects.create(
        name="Shelf photos", tenant=brand.tenant, created_by=brand.by
    )
    photo = recap_models.CustomRecapFile.objects.create(
        custom_recap=recap,
        name="shelf.jpg",
        url="recap_files/shelf.jpg",
        file_type=kind,
        file_recap_category=category,
        created_by=brand.by,
    )
    recap_models.ShelfReading.objects.create(
        custom_recap_file=photo, status="read", product_on_shelf="yes", facings=5
    )


def _bucket(detail, **extra):
    return {"flagged": bool(detail), "detail": detail, **extra}


EARLIER = {
    "has_signal": True,
    "stockout_risk": _bucket("Down to 4 cans left behind the blocked pallet"),
    "reorder_opportunity": _bucket("Reorder wanted next to the broken fridge"),
    "manager_contact": _bucket("Gus is slow to pay", contact="Gus Tillman"),
    "competitor_promo": _bucket("Lemonade Co BOGO, keep this to ourselves", competitor="Lemonade Co"),
}
EARLIER_WORDS = OLD_WORDS + ("slow to pay", "Gus Tillman", "keep this to ourselves")


@pytest.fixture
def earlier(brand):
    """An approved recap whose copies were saved before its answers were
    corrected, and which holds an internal note too."""
    recap = brand.file(
        {**CORRECTED, INTERNAL: "Gus Tillman is slow to pay. Lemonade Co BOGO, keep this to ourselves."}
    )
    brand.approve(recap)
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=EARLIER)
    brand.save_tags(recap)
    shelf_photo(brand, recap)
    return recap


@pytest.mark.parametrize("email", [BRAND, DISTRIBUTOR])
def test_earlier_rows_show_only_what_the_answers_say(brand, earlier, email):
    seen = brand.all(email)
    assert found(seen, EARLIER_WORDS) == {}
    # Worked out from today's answers instead.
    for name in ("account map", "store page", "get_store_signals", "get_store_dossier_and_coverage"):
        assert "9 cans left" in seen[name], name
    # Reading changes nothing that was saved.
    earlier.refresh_from_db()
    assert earlier.store_signals == EARLIER
    assert brand.tags(earlier) == TAGS


def test_staff_pages_read_the_saved_text_as_before(brand, earlier):
    seen = brand.pages(STAFF)
    for words in ("blocked pallet", "broken fridge", "slow to pay", "Gus Tillman"):
        assert words in seen["account map"], words
        assert words in seen["store page"], words
    assert "Lemonade Co" in seen["shelf hub"]
    assert "Too pricey" in seen["voice"] or "too pricey" in seen["voice"]
    assert "blocked by our own pallet" in seen["voice"]


def test_a_question_marked_internal_later_is_left_out(brand):
    recap = brand.file(FIRST)
    brand.approve(recap)
    brand.save_tags(recap, digest=_source_hash([FIRST[COMMENT], FIRST[NOTE]]))
    seen = brand.pages(BRAND)
    assert "pallet" in seen["account map"] and "pallet" in seen["voice"]
    for field in (brand.fields[NOTE], brand.fields[COMMENT]):
        recap_models.CustomField.objects.filter(pk=field.pk).update(name=f"{field.name} (internal)")
    assert found(brand.all(BRAND), OLD_WORDS + ("4 cans",)) == {}


def test_what_the_answers_still_say_is_kept_word_for_word(brand):
    recap = brand.file(
        {
            COMMENT: "Shoppers said it was too pricey next to Lemonade Co. They might buy later.",
            NOTE: "Ask for manager Dana at 312-555-0142 about more space. BOGO on Lemonade Co all week.",
        }
    )
    brand.approve(recap)
    saved = {
        "has_signal": True,
        "stockout_risk": _bucket(""),
        "reorder_opportunity": _bucket("about more space"),
        "manager_contact": _bucket("Ask for manager Dana at [phone] about more space", contact="Dana"),
        "competitor_promo": _bucket("BOGO on Lemonade Co all week", competitor="Lemonade Co"),
    }
    recap_models.CustomRecap.objects.filter(pk=recap.pk).update(store_signals=saved)
    brand.save_tags(
        recap,
        {
            "themes": ["blocked aisle"],
            "competitor_products": ["Lemonade Co", "Cola Co"],
            "objections": ["too pricey"],
            "purchase_intent": "mixed",
            "quotes": ["it was too pricey next to Lemonade Co", "blocked by our own pallet"],
        },
    )
    seen = brand.all(BRAND)
    for words in ("about more space", "Dana", "BOGO on Lemonade Co all week"):
        assert words in seen["account map"], words
    assert "0142" not in json.dumps(seen)
    for words in ("Lemonade Co", "too pricey next to Lemonade Co"):
        assert words in seen["voice"], words
        assert words in seen["get_voice_intelligence"], words
    assert found(seen, ("Cola Co", "blocked")) == {}


def test_the_count_and_the_list_agree_for_a_brand(brand, earlier):
    recap_models.CustomFieldValue.objects.filter(
        custom_recap=earlier, custom_field=brand.fields[NOTE]
    ).update(value="All shelves looked full.")
    count = "query($t: ID!){clientSignalCounts(tenantId:$t){oosCount leadsCount}}"
    cache.clear()
    variables = {"t": str(brand.tenant.id)}
    assert gql(sign_in(BRAND), count, variables)["clientSignalCounts"] == {
        "oosCount": 0,
        "leadsCount": 0,
    }
    cache.clear()
    assert gql(brand.staff, count, variables)["clientSignalCounts"]["oosCount"] == 1


def test_the_low_stock_list_reads_the_current_answers(brand, earlier):
    from events.live_board import compute_upcoming_low_stock_shifts

    soon = timezone.now() + timedelta(hours=20)
    event_models.Event.objects.create(
        name="Next visit",
        tenant=brand.tenant,
        address=earlier.event.address,
        date=soon,
        start_time=soon,
        end_time=soon + timedelta(hours=3),
        event_type=brand.kind,
        retailer=earlier.event.retailer,
        state=brand.state,
        distributor=brand.distributor,
        created_by=brand.by,
        updated_by=brand.by,
    )

    def read(staff):
        cache.clear()
        return repr(
            compute_upcoming_low_stock_shifts([brand.tenant.id], hours=72, include_unapproved=staff)
        )

    assert "9 cans left" in read(False) and "pallet" not in read(False)
    assert "blocked pallet" in read(True)


def test_the_store_playbook_reads_the_current_answers(brand, earlier):
    from recaps.store_playbook import build_store_playbook_for_event

    soon = timezone.now() + timedelta(days=1)
    upcoming = event_models.Event.objects.create(
        name="Next visit",
        tenant=brand.tenant,
        address=earlier.event.address,
        date=soon,
        start_time=soon,
        event_type=brand.kind,
        retailer=earlier.event.retailer,
        state=brand.state,
        created_by=brand.by,
        updated_by=brand.by,
    )
    playbook = build_store_playbook_for_event(upcoming)
    assert playbook is not None
    assert found({"playbook": repr(playbook)}, EARLIER_WORDS) == {}


def test_reading_many_recaps_takes_one_query_for_the_answers(brand):
    recaps = [brand.file(FIRST, store=f"Store {n}", days=n + 2) for n in range(4)]
    saved = {r.pk: {**EARLIER} for r in recaps}

    def queries(staff, rows):
        read_signals({}, tenant_id=brand.tenant.id, staff=staff)
        with CaptureQueriesContext(connection) as ctx:
            read_signals(rows, tenant_id=brand.tenant.id, staff=staff)
        return [q["sql"] for q in ctx if "customfieldvalue" in q["sql"].lower()]

    assert len(queries(False, saved)) == 1
    assert queries(True, saved) == []
    assert len(queries(True, {r.pk: None for r in recaps})) == 1


# ─── Internal questions and the outside model ───────────────────────


def test_internal_answers_are_not_sent_to_the_model(brand, settings):
    recap = brand.file({**CORRECTED, INTERNAL: "Gus Tillman is slow to pay."})
    settings.OPENAI_API_KEY = "test"
    sent = []

    def model(system, prompt, **kwargs):
        sent.append(prompt)
        return dict(TAGS, quotes=["Gus Tillman is slow to pay", "enjoyed the lime flavor"])

    from recaps.recap_ai import reviewer_summary

    with (
        patch("recaps.recap_ai.generate_json", side_effect=model),
        patch("recaps.recap_ai.generate_multimodal", side_effect=model, create=True),
        patch("recaps.recap_ai.moderate_content", return_value={"flagged": False}),
    ):
        extract_recap_feedback(recap.pk, True)
        shown = reviewer_summary(recap.pk, True, generate=True)
    assert len(sent) >= 2
    assert all("lime flavor" in prompt for prompt in sent[:2])
    assert not any("slow to pay" in prompt for prompt in sent)
    assert brand.tags(recap)["quotes"] == ["enjoyed the lime flavor"]
    # Staff still read the note in their own summary.
    assert shown is not None and "slow to pay" in shown["what_happened"]


def test_a_filed_recap_remembers_which_answers_it_read(brand):
    recap = brand.file(FIRST)
    assert recap.store_signals[MARK_KEY]
    assert MARK_KEY not in read_signals(
        {recap.pk: recap.store_signals}, tenant_id=brand.tenant.id, staff=True
    )[recap.pk]
