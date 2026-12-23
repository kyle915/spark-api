"""Which photo leads: one rule, checked on every surface that chooses photos.

Each surface gets the same three photos: a blurry one (filed first, on the
newest visit), a clear one and one that was never checked. The blurry one must
come last or not at all. Then the clear and unchecked ones are taken away: the
blurry one is still used, because there is nothing better.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from photo_library.models import RecapPhotoTag
from photo_library.search import Filters, search_photos
from recaps import models as recap_models
from recaps.photo_rank import (
    RANK_CLEAR,
    RANK_LAST_RESORT,
    RANK_NEUTRAL,
    RANK_NEVER,
    RANK_PICK,
    RANK_PINNED,
    featured,
    lead_photo_urls,
    leads_last,
    poor_last,
    rank_of,
    with_feature_rank,
)

DAY = date(2026, 10, 12)
START, END = date(2026, 10, 1), date(2026, 10, 31)

GALLERY = """
query G($tenantId: ID!, $picksOnly: Boolean!) {
  tenantPhotoGallery(tenantId: $tenantId, picksOnly: $picksOnly, first: 60) {
    total
    photos { url leadLast }
  }
}
"""

CARDS = """
query Cards($tenantId: ID) {
  customRecaps(filters: { tenantId: $tenantId }, first: 50) {
    edges { node { uuid heroImageUrl customRecapFiles { url leadLast } } }
  }
}
"""

DETAIL = """
query Detail($id: ID!) {
  customRecap(id: $id) { heroImageUrl customRecapFiles { url leadLast } }
}
"""


# ─── Pure ───────────────────────────────────────────────────────────


def _ranked(name, rank=None, recap=1):
    f = SimpleNamespace(name=name, custom_recap_id=recap)
    if rank is not None:
        f._feature_rank = rank
    return f


def _names(files):
    return [f.name for f in files]


def test_a_file_loaded_without_a_rank_is_neutral():
    assert rank_of(_ranked("plain")) == RANK_NEUTRAL
    assert rank_of(object()) == RANK_NEUTRAL
    assert leads_last(_ranked("plain")) is False


def test_featured_uses_a_poor_photo_only_when_there_is_no_other():
    blurry = _ranked("blurry", RANK_LAST_RESORT)
    receipt = _ranked("receipt", RANK_NEVER)
    first, second = _ranked("first"), _ranked("second")
    clear = _ranked("clear", RANK_CLEAR)
    assert _names(featured([blurry, first, receipt, second, clear])) == [
        "clear",
        "first",
        "second",
    ]
    assert _names(featured([receipt, blurry])) == ["blurry"]
    assert featured([receipt]) == [] and featured([]) == []


def test_poor_last_keeps_every_photo_and_the_order_of_the_rest():
    files = [
        _ranked("receipt", RANK_NEVER),
        _ranked("blurry", RANK_LAST_RESORT),
        _ranked("plain"),
        _ranked("pinned", RANK_PINNED),
        _ranked("clear", RANK_CLEAR),
    ]
    assert _names(poor_last(files)) == ["plain", "pinned", "clear", "blurry", "receipt"]


def test_one_photo_stands_for_each_recap():
    files = [
        _ranked("blurry", RANK_LAST_RESORT, recap=1),
        _ranked("", recap=1),
        _ranked("one", recap=1),
        _ranked("clear", RANK_CLEAR, recap=1),
        _ranked("only", RANK_LAST_RESORT, recap=2),
        _ranked("receipt", RANK_NEVER, recap=3),
    ]
    assert lead_photo_urls(files, lambda f: f.name) == {1: "one", 2: "only"}


# ─── With the database ──────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
class TestPhotoRankDb(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.GS_BUCKET_NAME = "spark-test-bucket"
        settings.OPENAI_API_KEY = ""
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Rank Brand")
        self.admin = self.create_user(
            username="rank-admin",
            email="rank-admin@test.com",
            role=self.roles["spark_admin"],
        )
        self.brand_user = self.create_user(
            username="rank-client",
            email="rank-client@test.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.brand_user, self.tenant)
        self.event_type = event_models.EventType.objects.create(
            name="Retail Sampling",
            slug="rank-retail",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Rank Retail",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.file_type = recap_models.FileType.objects.create(
            name="image", created_by=self.sys
        )
        self.sampling = self._category("Sampling photos")
        self.shelf = self._category("Before & After Shelf / Stock")
        self.receipts = self._category("Receipts")
        self.request_type = event_models.RequestType.objects.create(
            name="Retail", tenant=self.tenant, created_by=self.sys
        )
        self.retailer = event_models.Retailer.objects.create(
            name="Kroger", tenant=self.tenant, created_by=self.sys
        )
        self.texas = event_models.State.objects.filter(
            code="TX"
        ).first() or event_models.State.objects.create(
            name="Texas", code="TX", created_by=self.sys
        )
        self.request = self._request()

    # ── fixtures ──────────────────────────────────────────────────────

    def _category(self, name):
        return recap_models.FileRecapCategory.objects.create(
            name=name, tenant=self.tenant, created_by=self.sys
        )

    def _request(self, address="100 Texas Ave, Houston, TX 77001"):
        return event_models.Request.objects.create(
            name="Kroger demo",
            address=address,
            tenant=self.tenant,
            retailer=self.retailer,
            state=self.texas,
            request_type=self.request_type,
            created_by=self.sys,
        )

    def _recap(self, day=DAY, *, request=None, event=None, **kwargs):
        when = timezone.make_aware(datetime(day.year, day.month, day.day, 18))
        request = request or self.request
        if event is None:
            event = event_models.Event.objects.create(
                name=f"Kroger {day}",
                tenant=self.tenant,
                address=request.address,
                date=when,
                event_type=self.event_type,
                retailer=self.retailer,
                state=self.texas,
                request=request,
                created_by=self.sys,
                updated_by=self.sys,
            )
        kwargs.setdefault("approved", True)
        return recap_models.CustomRecap.objects.create(
            name="r",
            submitted_at=when,
            event=event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.sys,
            **kwargs,
        )

    def _file(self, name, recap, category=None):
        return recap_models.CustomRecapFile.objects.create(
            name=name,
            url=f"recap_files/{name}.jpg",
            custom_recap=recap,
            file_type=self.file_type,
            file_recap_category=category or self.sampling,
            created_by=self.sys,
        )

    def _tag(self, f, **values):
        return RecapPhotoTag.objects.create(
            custom_recap_file=f, tenant=self.tenant, **values
        )

    def _score(self, f, score=None, **values):
        values.setdefault("status", "scored")
        return recap_models.RecapPhotoScore.objects.create(
            custom_recap_file=f, score=score, **values
        )

    def _pick(self, f, choice):
        return recap_models.RecapPhotoStaffPick.objects.create(
            custom_recap_file=f, choice=choice
        )

    def _trio(self, recap, category=None, prefix=""):
        """One recap: blurry filed first, then unchecked, then clear."""
        blurry = self._file(f"{prefix}blurry", recap, category)
        unchecked = self._file(f"{prefix}unchecked", recap, category)
        clear = self._file(f"{prefix}clear", recap, category)
        self._tag(blurry, issues=["blurry"], quality_score=70)
        self._tag(clear, quality_score=80)
        return blurry, unchecked, clear

    def _visits(self, category=None):
        """Three recaps: the blurry photo is on the newest visit."""
        self.clear = self._file("clear", self._recap(DAY), category)
        self.unchecked = self._file(
            "unchecked", self._recap(DAY + timedelta(days=1)), category
        )
        self.blurry = self._file(
            "blurry", self._recap(DAY + timedelta(days=2)), category
        )
        self._tag(self.clear, quality_score=80)
        self._tag(self.blurry, issues=["blurry"], quality_score=70)

    def _only_blurry(self):
        recap_models.CustomRecapFile.objects.exclude(name__endswith="blurry").delete()

    def _rank(self, f):
        return rank_of(
            with_feature_rank(
                recap_models.CustomRecapFile.objects.filter(id=f.id)
            ).get()
        )

    def _run(self, query, variables, user):
        result = async_to_sync(self._execute_query_authenticated)(
            query, variables, user, self.endpoint_path
        )
        assert result.errors is None, result.errors
        return result.data

    @staticmethod
    def _stem(url):
        return url.rsplit("/", 1)[-1].split(".")[0] if url else url

    def _stems(self, items, key="url"):
        return [
            self._stem(i[key] if isinstance(i, dict) else getattr(i, key))
            for i in items
        ]

    # ── the rule ──────────────────────────────────────────────────────

    def test_each_stored_signal_gives_its_rank(self):
        recap = self._recap()
        made = []

        def photo(expected, *, tag=None, score=None, pick=None, category=None):
            f = self._file(f"p{len(made)}", recap, category)
            if tag is not None:
                self._tag(f, **tag)
            if score is not None:
                self._score(f, **score)
            if pick:
                self._pick(f, pick)
            made.append((f, expected, (tag, score, pick)))
            return f

        # No strong signal: never checked, or a middling answer.
        photo(RANK_NEUTRAL)
        photo(RANK_NEUTRAL, tag={"quality_score": 40})
        photo(RANK_NEUTRAL, tag={"quality_score": None})
        photo(RANK_NEUTRAL, score={"score": 31})
        photo(RANK_NEUTRAL, score={"status": "skipped", "skip_reason": "over_limit"})
        photo(
            RANK_NEUTRAL, score={"status": "skipped", "skip_reason": "near_duplicate"}
        )
        # Checked and good.
        photo(RANK_CLEAR, tag={"quality_score": 55})
        photo(RANK_CLEAR, score={"score": 55})
        photo(RANK_PICK, score={"score": 80, "model_pick": True})
        photo(RANK_PINNED, pick="pinned")
        # Staff know the photo: a pin wins over blur.
        photo(RANK_PINNED, tag={"issues": ["blurry"]}, pick="pinned")
        # A photo staff took out never leads, and is not called poor for it.
        photo(RANK_NEUTRAL, score={"score": 90, "model_pick": True}, pick="unpinned")
        # Last resort. The checker's answer beats an old pick by the scorer.
        for issue in ("blurry", "dark", "overexposed", "low_resolution"):
            photo(RANK_LAST_RESORT, tag={"issues": [issue], "quality_score": 90})
        photo(RANK_LAST_RESORT, tag={"quality_score": 30})
        photo(RANK_LAST_RESORT, score={"score": 30})
        photo(
            RANK_LAST_RESORT,
            score={"status": "skipped", "skip_reason": "low_resolution"},
        )
        photo(
            RANK_LAST_RESORT,
            tag={"issues": ["blurry"]},
            score={"score": 80, "model_pick": True},
        )
        # Never, pinned or not.
        photo(RANK_NEVER, category=self.receipts)
        photo(RANK_NEVER, category=self.receipts, pick="pinned")
        photo(RANK_NEVER, tag={"status": "excluded"}, pick="pinned")
        photo(RANK_NEVER, tag={"status": "unreadable"})
        photo(RANK_NEVER, score={"status": "unreadable"})
        photo(
            RANK_NEVER,
            score={"status": "skipped", "skip_reason": "receipt", "kind": "receipt"},
        )
        photo(RANK_NEVER, score={"status": "skipped", "skip_reason": "screenshot"})
        photo(RANK_NEVER, score={"status": "skipped", "skip_reason": "not_an_image"})
        photo(RANK_NEVER, score={"status": "skipped", "skip_reason": "missing_file"})
        read = photo(RANK_NEVER)
        recap_models.ReceiptReading.objects.create(
            custom_recap_file=read, status="read"
        )
        # A photo with no bucket at all is an ordinary photo.
        loose = photo(RANK_NEUTRAL)
        recap_models.CustomRecapFile.objects.filter(id=loose.id).update(
            file_recap_category=None
        )

        ranks = {
            f.id: rank_of(f)
            for f in with_feature_rank(
                recap_models.CustomRecapFile.objects.filter(custom_recap=recap)
            )
        }
        assert len(ranks) == len(made), "the rank never drops or repeats a file"
        wrong = [
            (signal, ranks[f.id], want)
            for f, want, signal in made
            if ranks[f.id] != want
        ]
        assert wrong == []

    def test_search_hides_the_same_poor_photos(self):
        recap = self._recap()
        for name, issues in (
            ("good", []),
            ("soft", ["blurry"]),
            ("tiny", ["low_resolution"]),
        ):
            self._tag(self._file(name, recap), issues=issues, quality_score=70)
        shown = search_photos(self.tenant.id, Filters(hide_issues=True), is_staff=False)
        assert self._stems(shown["photos"]) == ["good"]

    # ── signed-in pages, through the real schema ─────────────────────

    @pytest.mark.parametrize("who", ["brand_user", "admin"])
    def test_gallery_best_photos_run_strongest_first_and_all_photos_keep_their_order(
        self, who
    ):
        user = getattr(self, who)
        self._visits()
        for f in (self.clear, self.unchecked, self.blurry):
            self._score(f, 70, model_pick=True)
        self._score(self._file("plain", self._recap(DAY - timedelta(days=1))), 40)
        pinned = self._file("pinned", self._recap(DAY - timedelta(days=2)))
        self._pick(pinned, "pinned")

        def read(picks_only):
            return self._run(
                GALLERY,
                {"tenantId": str(self.tenant.id), "picksOnly": picks_only},
                user,
            )["tenantPhotoGallery"]

        best = read(True)
        assert best["total"] == 4, "ordering changes no membership"
        assert self._stems(best["photos"]) == ["pinned", "unchecked", "clear", "blurry"]
        assert [p["leadLast"] for p in best["photos"]] == [False, False, False, True]

        everything = read(False)
        assert everything["total"] == 5
        assert self._stems(everything["photos"]) == [
            "blurry",
            "unchecked",
            "clear",
            "plain",
            "pinned",
        ]
        assert [p["leadLast"] for p in everything["photos"]] == [
            True,
            False,
            False,
            False,
            False,
        ]

    @pytest.mark.parametrize("who", ["brand_user", "admin"])
    def test_recap_list_and_detail_carry_lead_last_and_a_good_thumbnail(self, who):
        user = getattr(self, who)
        recap = self._recap()
        self._trio(recap)
        want = [("blurry", True), ("unchecked", False), ("clear", False)]

        def pairs(node):
            return [
                (self._stem(f["url"]), f["leadLast"]) for f in node["customRecapFiles"]
            ]

        node = self._run(CARDS, {"tenantId": str(self.tenant.id)}, user)[
            "customRecaps"
        ]["edges"][0]["node"]
        assert pairs(node) == want
        assert self._stem(node["heroImageUrl"]) == "clear"
        detail = self._run(DETAIL, {"id": str(recap.id)}, user)["customRecap"]
        assert pairs(detail) == want
        assert self._stem(detail["heroImageUrl"]) == "clear"

        self._only_blurry()
        node = self._run(CARDS, {"tenantId": str(self.tenant.id)}, user)[
            "customRecaps"
        ]["edges"][0]["node"]
        assert self._stem(node["heroImageUrl"]) == "blurry", (
            "a card never loses its thumbnail"
        )

    def test_the_rank_adds_no_query_per_recap(self):
        self._trio(self._recap())
        variables = {"tenantId": str(self.tenant.id)}
        self._run(CARDS, variables, self.admin)
        with CaptureQueriesContext(connection) as one:
            self._run(CARDS, variables, self.admin)
        for i in range(9):
            self._trio(self._recap(DAY - timedelta(days=i + 1)), prefix=f"{i}-")
        with CaptureQueriesContext(connection) as ten:
            data = self._run(CARDS, variables, self.admin)
        assert len(data["customRecaps"]["edges"]) == 10
        assert len(ten) == len(one)

    def test_a_recap_reached_through_its_event_gets_the_good_thumbnail(self):
        recap = self._recap()
        self._trio(recap)
        query = """
        query E($id: ID!) {
          event(id: $id) { customRecaps { heroImageUrl customRecapFiles { url leadLast } } }
        }
        """
        with CaptureQueriesContext(connection) as queries:
            data = self._run(query, {"id": str(recap.event.id)}, self.admin)
        ranked = [q for q in queries if "_feature_rank" in q["sql"]]
        assert len(ranked) <= 2, "the rank is read with the files, never file by file"
        (node,) = data["event"]["customRecaps"]
        assert self._stem(node["heroImageUrl"]) == "clear"
        assert {
            self._stem(f["url"]): f["leadLast"] for f in node["customRecapFiles"]
        } == {
            "blurry": True,
            "unchecked": False,
            "clear": False,
        }

    def test_a_single_file_loaded_without_the_rank_still_answers(self):
        from strawberry.types import get_object_definition

        from recaps.types import CustomRecapFile

        blurry, unchecked, _clear = self._trio(self._recap())
        fields = get_object_definition(CustomRecapFile, strict=True).fields
        lead_last = next(
            f for f in fields if f.python_name == "lead_last"
        ).base_resolver
        assert lead_last is not None
        read: Any = lead_last.wrapped_func
        assert async_to_sync(read)(blurry) is True
        assert async_to_sync(read)(unchecked) is False

    # ── one or a few photos chosen by the server ──────────────────────

    def test_weekly_email(self):
        from digest.exec_services import _weekly_photo_thumbnails

        self._visits()
        now = timezone.now()

        def week():
            return self._stems(
                _weekly_photo_thumbnails(
                    self.tenant, now - timedelta(days=7), now + timedelta(days=1)
                )
            )

        assert week() == ["clear", "unchecked"]
        self._only_blurry()
        assert week() == ["blurry"]

    def test_monthly_highlight(self):
        from recaps.month_highlight import _pick_photo

        self._visits()

        def lead():
            photo = _pick_photo(self.tenant.id, START, END, [])
            return self._stem(photo.url) if photo is not None else None

        assert lead() == "clear"
        # A pick the checker called blurry gives way too.
        self._score(self.blurry, 90, model_pick=True)
        assert lead() == "clear"
        self._only_blurry()
        assert lead() == "blurry"
        self._pick(self.blurry, "unpinned")
        assert lead() is None

    def test_executive_snapshot(self):
        from pilot.executive_snapshot import _best_field_photos_for_window

        self._visits()
        self._tag(
            self._file("held-back", self._recap(DAY + timedelta(days=3))),
            status="excluded",
        )

        def chosen():
            return self._stems(
                _best_field_photos_for_window(self.tenant.id, START, END)
            )

        assert chosen() == ["clear", "unchecked"]
        self._only_blurry()
        assert chosen() == ["blurry"]

    def test_client_recap_deck_draft(self):
        from recaps.client_recap_draft import default_photo_ids

        self._visits()
        assert default_photo_ids(self.tenant.id, START, END) == [
            self.unchecked.id,
            self.clear.id,
        ]
        self._only_blurry()
        assert default_photo_ids(self.tenant.id, START, END) == [self.blurry.id]

    def test_buyer_deck_auto_choice(self):
        from brand_insights.photo_wall import resolve_deck_photos

        self._visits(self.shelf)

        def chosen():
            return resolve_deck_photos(
                self.tenant.id, period_start=START, period_end=END
            )[0]

        assert chosen() == [self.unchecked.id, self.clear.id]
        self._only_blurry()
        assert chosen() == [self.blurry.id]
        # Asked for by id, a photo is used as asked.
        ids, _photos = resolve_deck_photos(
            self.tenant.id, requested_photo_ids=[self.blurry.id]
        )
        assert ids == [self.blurry.id]

    def test_multi_brand_portfolio(self):
        from tenants.brand_groups import build_brand_group_portfolio
        from tenants.models import BrandGroup

        group = BrandGroup.objects.create(name="Rank Group")
        self.tenant.brand_group = group
        self.tenant.save()
        self._visits()

        def chosen():
            return self._stems(
                build_brand_group_portfolio(group, START, END)["recent_photos"]
            )

        assert chosen() == ["clear", "unchecked"]
        self._only_blurry()
        assert chosen() == ["blurry"]

    # ── the public program page ───────────────────────────────────────

    def _program_page(self):
        from recaps.program_tokens import make_program_token
        from tenants.models import Tenant

        Tenant.objects.filter(id=self.tenant.id).update(program_share_enabled=True)
        res = Client().get(f"/api/public/program/{make_program_token(self.tenant.id)}")
        assert res.status_code == 200
        body = json.loads(res.content)
        assert "leadLast" not in str(body) and "lead_last" not in str(body)
        return self._stems(body["photos"])

    def test_public_page_puts_poor_photos_last(self):
        self._visits()
        self._trio(self._recap(DAY + timedelta(days=5)), prefix="new-")
        assert self._program_page() == [
            "new-clear",
            "unchecked",
            "clear",
            "new-unchecked",
            "new-blurry",
            "blurry",
        ]
        self._only_blurry()
        assert self._program_page() == ["new-blurry", "blurry"]

    def test_public_page_drops_what_the_totals_leave_out(self):
        self._file("kept", self._recap())
        gone = self._request()
        self._file("deleted-request", self._recap(request=gone))
        event_models.Request.objects.filter(id=gone.id).update(
            deleted_at=timezone.now()
        )
        hidden = self._recap()
        self._file("excluded-event", hidden)
        event_models.Event.objects.filter(id=hidden.event.id).update(
            exclude_from_dashboard=True
        )
        self._file("excluded-recap", self._recap(exclude_from_aggregates=True))
        self._file("receipt", self._recap(), self.receipts)
        self._tag(self._file("held-back", self._recap()), status="excluded")
        self._tag(self._file("broken", self._recap()), status="unreadable")
        assert self._program_page() == ["kept"]

    def test_public_page_drops_older_recaps_of_deleted_requests_and_excluded_events(
        self,
    ):
        def older(name, **event):
            request = self._request()
            recap = self._recap(request=request)
            legacy = recap_models.Recap.objects.create(
                name="old", event=recap.event, approved=True, created_by=self.sys
            )
            recap_models.RecapFile.objects.create(
                name=name,
                file=f"recap_files/{name}.jpg",
                recap=legacy,
                file_type=self.file_type,
                file_recap_category=self.sampling,
                created_by=self.sys,
            )
            return request, recap.event

        older("kept")
        request, _event = older("deleted-request")
        event_models.Request.objects.filter(id=request.id).update(
            deleted_at=timezone.now()
        )
        _request, event = older("excluded-event")
        event_models.Event.objects.filter(id=event.id).update(
            exclude_from_dashboard=True
        )
        assert self._program_page() == ["kept"]

    # ── lists that keep every photo ───────────────────────────────────

    def test_campaign_report_signed_in_public_and_pdf(self):
        from recaps.report_service import build_campaign_report, get_report_request

        recap = self._recap()
        self._file("receipt", recap, self.receipts)
        self._trio(recap)
        self._tag(self._file("held-back", recap), status="excluded")
        request = get_report_request(self.request.id, self.tenant.id)
        assert request is not None
        report = build_campaign_report(request, generated_at="now")
        assert self._stems(report.photos) == ["unchecked", "clear", "blurry", "receipt"]

    def test_store_page_and_its_before_and_after_photos(self):
        from recaps.store_places import tenant_places
        from recaps.store_profile import _build_store_profile_uncached

        first, second = self._recap(DAY), self._recap(DAY + timedelta(days=7))
        self._trio(first, self.shelf, "a-")
        self._trio(second, self.shelf, "b-")
        event_id = first.event.id
        key = tenant_places(self.tenant.id).for_event_ids({event_id})[event_id]
        page = _build_store_profile_uncached(
            self.tenant.id, key, staff=False, today=END
        )
        assert page is not None and page.shelf_before_after is not None
        assert self._stems(page.photos) == [
            "b-unchecked",
            "b-clear",
            "a-unchecked",
            "a-clear",
            "b-blurry",
            "a-blurry",
        ]
        pair = page.shelf_before_after
        assert self._stem(pair.before_photo_url) == "a-unchecked"
        assert self._stem(pair.after_photo_url) == "b-unchecked"

    def test_store_signals(self):
        from recaps.store_signals import _list_account_map_store_signals_uncached

        signals = {
            "stockout_risk": {"flagged": True, "detail": "Two flavors were out"},
            "has_signal": True,
        }
        recap = self._recap(timezone.now().date(), store_signals=signals)
        # A brand reads a saved signal while the answers still say it.
        recap_models.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=recap_models.CustomField.objects.create(
                name="Notes",
                custom_recap_template=self.template,
                custom_field_type=recap_models.CustomRecapFieldType.objects.create(
                    name="Text", created_by=self.sys
                ),
                recap_section=recap_models.RecapSection.objects.create(
                    name="Results", tenant=self.tenant, created_by=self.sys
                ),
                created_by=self.sys,
            ),
            value="Two flavors were out",
            created_by=self.sys,
        )
        self._trio(recap)
        self._tag(self._file("dark-shelf", recap, self.shelf), issues=["dark"])

        def photo():
            rows = _list_account_map_store_signals_uncached(self.tenant.id)
            return [self._stem(r["photo_url"]) for r in rows]

        assert photo() == ["unchecked"], "a clear field photo beats a dark shelf photo"
        self._file("shelf", recap, self.shelf)
        assert photo() == ["shelf"], "shelf photos still come first"

    def test_program_insights_shelf_pair(self):
        from recaps.program_dashboard_insights import compute_program_dashboard_insights

        for prefix, day in (("a-", DAY), ("b-", DAY + timedelta(days=7))):
            recap = self._recap(day)
            self._trio(recap, self.shelf, prefix)
            self._tag(
                self._file(f"{prefix}held-back", recap, self.shelf), status="excluded"
            )
        data = compute_program_dashboard_insights(self.tenant.id, START, END)
        (pair,) = data["shelf_before_after"]
        assert self._stem(pair["before_photo_url"]) == "a-unchecked"
        assert self._stem(pair["after_photo_url"]) == "b-unchecked"
