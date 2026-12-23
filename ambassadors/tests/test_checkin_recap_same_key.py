"""A check-in recap sent again lands on the recap its key filed.

The phone sends the same ``idempotencyKey`` again when an answer was lost, a
photo went up late, or a "File another" was reopened after the tab closed. The
server updates the recap that key filed: not the newest one, and with
``forceNew`` too. A page saved before this used the waiting recap's key for
"File another"; that is a second recap and must stay one.
"""
from __future__ import annotations

import datetime as _dt
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.cache import cache
from django.db import connections
from django.test import Client as DjangoClient
from django.urls import reverse
from django.utils import timezone as dj_tz

from ambassadors import checkin_web
from ambassadors.models import PayableMileageClaim
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.checkin_tokens import make_checkin_session_token
from events.models import Event, Product, ProductType
from recaps.models import (
    CheckinRecapSubmission,
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapFieldType,
    CustomRecapFile,
    CustomRecapProductSample,
    CustomRecapTemplate,
    FileType,
    RecapSection,
)

pytestmark = pytest.mark.django_db(transaction=True)


class TestSameKeySameRecap(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.actor = self.get_system_user()
        FileType.objects.get_or_create(name="image", defaults={"created_by": self.actor})
        self.text, _ = CustomRecapFieldType.objects.get_or_create(
            name="text", defaults={"created_by": self.actor}
        )
        self.tenant, self.template, self.quote, self.mango = self._brand("Key")
        self.ba = self._person("one")
        self.event = self._event(self.tenant, self.template)
        self.http = DjangoClient()

    # -- made-up data ------------------------------------------------------

    def _brand(self, name):
        uid = uuid.uuid4().hex[:8]
        tenant = self.create_tenant(name=f"{name} {uid}")
        tenant.checkin_code = f"KY-{uid.upper()}"
        tenant.checkin_recap_code = f"KR-{uid.upper()}"
        etype = self.create_event_type("Retail Sampling", tenant)
        tenant.checkin_event_type = etype
        tenant.save()
        template = CustomRecapTemplate.objects.create(
            tenant=tenant,
            name="Sampling",
            event_type=etype,
            created_by=self.actor,
            product_samples=True,
            layout={"productSales": True},
        )
        section = RecapSection.objects.create(
            name="Feedback", tenant=tenant, created_by=self.actor
        )
        quote = CustomField.objects.create(
            name="Shopper quote",
            custom_recap_template=template,
            custom_field_type=self.text,
            recap_section=section,
            created_by=self.actor,
        )
        ptype = ProductType.objects.create(
            name="Drinks", tenant=tenant, created_by=self.actor
        )
        mango = Product.objects.create(
            name="Mango", product_type=ptype, tenant=tenant, created_by=self.actor
        )
        return tenant, template, quote, mango

    def _person(self, label):
        email = f"ba-{label}-{uuid.uuid4().hex[:8]}@test.com"
        return self.create_ambassador(
            self.create_user(
                username=email,
                email=email,
                role=self.roles["ambassador"],
                first_name="Pat",
                last_name="Tester",
            )
        )

    def _event(self, tenant, template, name="Store 1"):
        return Event.objects.create(
            tenant=tenant,
            name=name,
            address=f"{name}, 1 Main St, Radcliff, KY",
            date=checkin_web._event_date_utc(dj_tz.localdate()),
            event_type=template.event_type,
            created_by=self.actor,
        )

    def _post(self, answer, *photos, key=None, another=False, **extra):
        event = extra.pop("event", self.event)
        ba = extra.pop("ba", self.ba)
        code = extra.pop("code", self.tenant.checkin_code)
        body = {
            "session": make_checkin_session_token(event.id, ba.id),
            "fieldValues": [
                {"customFieldId": str(extra.pop("field", self.quote).id), "value": answer}
            ],
            "files": [{"blobName": self._blob(p, event)} for p in photos],
            "forceNew": another,
            **({"idempotencyKey": key} if key else {}),
            **extra,
        }
        return DjangoClient().post(
            reverse("events.public_checkin_recap", kwargs={"code": code}),
            data=body,
            content_type="application/json",
        )

    def _filed(self, *args, **kwargs) -> CustomRecap:
        """Post, expect it filed, and return the newest recap."""
        res = self._post(*args, **kwargs)
        assert res.status_code == 200, res.content
        return CustomRecap.objects.latest("id")

    def _blob(self, name, event=None):
        return f"recap_files/checkin/{(event or self.event).uuid}/{name}.jpg"

    def _recaps(self, event=None, ba=None):
        return CustomRecap.objects.filter(
            event=event or self.event, ambassador=ba or self.ba
        )

    def _quote_on(self, recap):
        return list(
            CustomFieldValue.objects.filter(
                custom_recap=recap, custom_field__name="Shopper quote"
            ).values_list("value", flat=True)
        )

    def _sold_on(self, recap):
        return list(
            CustomFieldValue.objects.filter(
                custom_recap=recap, custom_field__name="Units sold: Mango"
            ).values_list("value", flat=True)
        )

    def _photos_on(self, recap):
        return sorted(
            str(url).rsplit("/", 1)[-1].removesuffix(".jpg")
            for url in CustomRecapFile.objects.filter(custom_recap=recap).values_list(
                "url", flat=True
            )
        )

    # -- the key decides which recap ---------------------------------------

    def test_file_another_sent_again_with_edits_updates_its_own_recap(self):
        first = self._filed("first", "a", key="k-1")
        second = self._filed("second", "b", key="k-2", another=True)
        res = self._post("second, edited", "b", "c", key="k-2", another=True)
        assert res.status_code == 200, res.content
        assert res.json()["already"] is True
        # What tells the page that it was saved, and not only recognised.
        assert res.json()["updated"] is True
        assert self._recaps().count() == 2
        assert self._quote_on(second) == ["second, edited"]
        assert self._photos_on(second) == ["b", "c"]
        assert self._quote_on(first) == ["first"]
        assert self._photos_on(first) == ["a"]

    def test_late_photo_joins_the_recap_it_belongs_to_not_the_newest(self):
        first = self._filed("first", "a", key="k-1")
        second = self._filed("second", "b", key="k-2", another=True)
        assert self._post("first", "a", "late", key="k-1").status_code == 200
        assert self._photos_on(first) == ["a", "late"]
        assert self._quote_on(second) == ["second"]
        assert self._photos_on(second) == ["b"]

    def test_file_another_sent_again_updates_its_recap_when_a_third_is_newer(self):
        self._filed("first", "a", key="k-1")
        second = self._filed("second", "b", key="k-2", another=True)
        third = self._filed("third", "c", key="k-3", another=True)
        assert self._post("second", "b", "late", key="k-2", another=True).status_code == 200
        assert self._photos_on(second) == ["b", "late"]
        assert self._photos_on(third) == ["c"]
        assert self._quote_on(third) == ["third"]
        assert self._recaps().count() == 3

    @pytest.mark.parametrize("another", [False, True])
    def test_the_same_send_twice_doubles_nothing(self, another):
        self._filed("first", "a", key="k-1")
        send = {
            "key": "k-2",
            "another": another,
            "productSamples": [{"productId": self.mango.id, "quantity": 40}],
            "productSales": [{"productId": self.mango.id, "quantity": 12}],
        }
        recap = self._filed("same", "b", **send)
        before = self._recaps().count()
        assert self._post("same", "b", **send).status_code == 200
        assert self._recaps().count() == before
        assert self._quote_on(recap) == ["same"]
        assert self._photos_on(recap).count("b") == 1
        assert self._sold_on(recap) == ["12"]
        assert list(
            CustomRecapProductSample.objects.filter(custom_recap=recap).values_list(
                "quantity", flat=True
            )
        ) == [40]

    def test_new_key_files_another_or_updates_the_newest_as_before(self):
        self._filed("first", "a", key="k-1")
        second = self._filed("second", "b", key="k-2", another=True)
        assert self._recaps().count() == 2
        assert self._post("edited", "b", key="k-3").status_code == 200
        assert self._recaps().count() == 2
        assert self._quote_on(second) == ["edited"]

    def test_feel_free_recap_keeps_its_shift_name_when_sent_again(self):
        self.tenant.name = "Feel Free"
        self.tenant.request_url_name = "bl00-feel-free"
        # Its miles are looked up by shift name, so a wrong name also refuses it.
        self.tenant.checkin_storage_units = [{"market": "Louisville"}]
        self.tenant.save()
        for shift in ("", "Second shift", "Third shift"):
            PayableMileageClaim.objects.create(
                tenant=self.tenant,
                ambassador=self.ba,
                event=self.event,
                shift_label=shift,
                payable_miles=10,
            )
        self._filed("first", "a", key="k-1")
        second = self._filed("second", "b", key="k-2", another=True)
        third = self._filed("third", "c", key="k-3", another=True)
        assert self._post("second", "b", key="k-2", another=True).status_code == 200
        second.refresh_from_db()
        third.refresh_from_db()
        assert second.name == "Store 1 · Second shift"
        assert third.name == "Store 1 · Third shift"

    # -- units sold ---------------------------------------------------------

    @pytest.mark.parametrize("another", [False, True])
    def test_units_sold_stay_when_the_copy_sent_again_leaves_them_out(self, another):
        sold = [{"productId": self.mango.id, "quantity": 12}]
        self._filed("first", "a", key="k-1")
        recap = self._filed("x", "b", key="k-2", another=another, productSales=sold)
        # An older page keeps no units sold with a recap that waits.
        assert self._post("x", "b", "late", key="k-2", another=another).status_code == 200
        assert self._sold_on(recap) == ["12"]
        # An empty list is an answer: none sold.
        res = self._post("x", "b", key="k-2", another=another, productSales=[])
        assert res.status_code == 200
        assert self._sold_on(recap) == []

    # -- pages saved before this -------------------------------------------

    @pytest.mark.parametrize("recap_only", [False, True])
    def test_old_page_files_another_with_the_first_recaps_key(self, recap_only):
        code = (
            self.tenant.checkin_recap_code if recap_only else self.tenant.checkin_code
        )
        first = self._filed("first", "a", key="k-old", code=code)
        res = self._post("second", "b", key="k-old", another=True, code=code)
        assert res.status_code == 200, res.content
        assert "already" not in res.json()
        assert self._recaps().count() == 2
        second = self._recaps().order_by("-id").first()
        assert self._quote_on(first) == ["first"]
        assert self._photos_on(first) == ["a"]
        assert self._quote_on(second) == ["second"]
        # Its answer was lost: the same send again is the same recap.
        assert (
            self._post("second", "b", key="k-old", another=True, code=code).status_code
            == 200
        )
        # The first recap's late photo still finds the first recap.
        assert (
            self._post("first", "a", "late", key="k-old", code=code).status_code == 200
        )
        assert self._recaps().count() == 2
        assert self._photos_on(first) == ["a", "late"]
        assert self._photos_on(second) == ["b"]
        assert self._quote_on(second) == ["second"]

    def test_file_another_filed_before_this_change_is_found_by_its_plain_key(self):
        self._filed("first", "a", key="k-1")
        second = self._filed("second", "b", key="k-2", another=True)
        CheckinRecapSubmission.objects.filter(recap=second).update(key="k-2")
        assert self._post("second", "b", "late", key="k-2", another=True).status_code == 200
        assert self._recaps().count() == 2
        assert self._photos_on(second) == ["b", "late"]
        # Other answers and photos under that key are another recap.
        assert self._post("third", "c", key="k-2", another=True).status_code == 200
        assert self._recaps().count() == 3
        assert self._quote_on(second) == ["second"]

    def test_same_photo_with_other_answers_is_another_recap_on_an_old_page(self):
        first = self._filed("first", "a", key="k-old")
        assert self._post("second", "a", key="k-old", another=True).status_code == 200
        assert self._recaps().count() == 2
        assert self._quote_on(first) == ["first"]

    # -- a page that gives every recap its own key --------------------------

    def _staff_edit(self, recap, answer):
        CustomFieldValue.objects.filter(
            custom_recap=recap, custom_field=self.quote
        ).update(value=answer)

    def _samples_on(self, recap):
        return list(
            CustomRecapProductSample.objects.filter(custom_recap=recap).values_list(
                "quantity", flat=True
            )
        )

    @pytest.mark.parametrize("newer", [False, True])
    def test_late_photo_is_added_and_a_staff_correction_stays(self, newer):
        counts = {
            "productSamples": [{"productId": self.mango.id, "quantity": 40}],
            "productSales": [{"productId": self.mango.id, "quantity": 12}],
        }
        recap = self._filed("sent", "a", key="k-1", ownKey=True, **counts)
        second = None
        if newer:
            second = self._filed("second", "b", key="k-2", another=True, ownKey=True)
        self._staff_edit(recap, "corrected")
        CustomRecap.objects.filter(pk=recap.pk).update(total_engagements=77)
        recap.refresh_from_db()
        before = self._recaps().count()
        for _ in range(2):  # its answer was lost once
            res = self._post(
                "sent", "a", "late", key="k-1", another=newer,
                ownKey=True, latePhotos=True, **counts,
            )
            assert res.status_code == 200, res.content
            assert res.json().get("updated", False) is newer
        assert self._recaps().count() == before
        assert self._photos_on(recap) == ["a", "late"]
        assert self._quote_on(recap) == ["corrected"]
        assert self._sold_on(recap) == ["12"]
        assert self._samples_on(recap) == [40]
        filed_at = recap.submitted_at
        recap.refresh_from_db()
        assert (recap.total_engagements, recap.submitted_at) == (77, filed_at)
        if second is not None:
            assert self._photos_on(second) == ["b"]

    @pytest.mark.parametrize("another", [False, True])
    def test_an_edit_reaches_its_recap_whatever_was_corrected_since(self, another):
        recap = self._filed("sent", "a", key="k-1", another=another, ownKey=True)
        newest = self._filed("newest", "b", key="k-2", another=True, ownKey=True)
        self._staff_edit(recap, "corrected")
        for again in (True, False):
            answer = f"edited {again}"
            res = self._post(answer, "c", key="k-1", another=again, ownKey=True)
            assert res.status_code == 200, res.content
            assert self._quote_on(recap) == [answer]
        assert self._photos_on(recap) == ["a", "c"]
        assert self._quote_on(newest) == ["newest"]
        assert self._recaps().count() == 2

    @pytest.mark.parametrize("another", [False, True])
    def test_late_photo_of_an_approved_recap_is_refused(self, another):
        recap = self._filed("sent", "a", key="k-1", another=another, ownKey=True)
        CustomRecap.objects.filter(pk=recap.pk).update(approved=True)
        res = self._post(
            "sent", "a", "late", key="k-1", another=another, ownKey=True, latePhotos=True
        )
        assert res.status_code == 400
        assert res.json()["error"] == "recap_approved"
        assert self._photos_on(recap) == ["a"]

    def test_late_photo_of_a_deleted_recap_leaves_the_others_alone(self):
        first = self._filed("first", "a", key="k-1", ownKey=True)
        second = self._filed("second", "b", key="k-2", another=True, ownKey=True)
        CustomFieldValue.objects.filter(custom_recap=second).delete()
        CustomRecapFile.objects.filter(custom_recap=second).delete()
        second.delete()
        CheckinRecapSubmission.objects.update(
            created_at=dj_tz.now() - _dt.timedelta(minutes=10)
        )
        res = self._post("second", "b", "late", key="k-2", ownKey=True, latePhotos=True)
        assert res.status_code == 200, res.content
        assert self._quote_on(first) == ["first"]
        assert self._photos_on(first) == ["a"]
        again = self._recaps().exclude(pk=first.pk).get()
        assert self._quote_on(again) == ["second"]
        assert self._photos_on(again) == ["b", "late"]

    # -- what follows a filed recap ----------------------------------------

    @pytest.fixture
    def mail(self, monkeypatch, settings):
        """The kind of every email that would leave, and to whom."""
        sent = []
        settings.RECAP_REVIEW_COPY_EMAILS = ["review@staff.test"]
        settings.CHECKIN_RECAP_NOTIFY_EMAILS = ["crew@staff.test"]
        monkeypatch.setattr(
            "tenants.support._resolve_ignite_recipients", lambda: ["ops@staff.test"]
        )
        monkeypatch.setattr(
            "utils.mailer.MailDrivers.send",
            lambda _self, envelope: sent.append((envelope.to_emails[0], envelope.subject)),
        )
        return sent

    @pytest.fixture
    def steps(self, monkeypatch):
        """The steps that run on a filed recap besides the emails."""
        ran = []
        for path in (
            "events.walkin_link.try_link_orphan_event",
            "recaps.store_signals.extract_and_save_recap_store_signals",
            "events.recap_store_geocoder.resolve_event_store_location",
            "recaps.store_numbers.fill_quietly",
            "recaps.recap_ai.start_recap_ai",
        ):
            name = path.rsplit(".", 1)[-1]
            monkeypatch.setattr(path, lambda *_a, _name=name, **_k: ran.append(_name))
        return ran

    EVERYBODY = {"review@staff.test", "crew@staff.test", "ops@staff.test"}

    def test_late_photo_tells_nobody_again_and_runs_every_other_step(self, mail, steps):
        sampled = CustomField.objects.create(
            name="Consumers sampled", custom_recap_template=self.template,
            custom_field_type=self.text, recap_section=self.quote.recap_section,
            created_by=self.actor,
        )
        # More people than one visit can have, so the numbers alert goes out too.
        answers = [{"customFieldId": str(sampled.id), "value": "5000"}]
        recap = self._filed("", "a", key="k-1", ownKey=True, fieldValues=answers)
        assert {to for to, _subject in mail} == self.EVERYBODY and len(mail) == 3
        assert len(steps) == 5
        first_steps = list(steps)
        recap.refresh_from_db()
        flags = recap.data_quality_flags
        assert flags
        CustomRecap.objects.filter(pk=recap.pk).update(
            data_quality_flags="", finalize_status="failed"
        )
        mail.clear()
        steps.clear()

        res = self._post(
            "", "a", "late", key="k-1", ownKey=True, latePhotos=True, fieldValues=answers
        )
        assert res.status_code == 200, res.content
        assert self._photos_on(recap) == ["a", "late"]
        assert mail == []
        assert steps == first_steps
        recap.refresh_from_db()
        assert (recap.data_quality_flags, recap.finalize_status) == (flags, "ok")

    def test_an_edit_and_a_recap_filed_again_still_tell_people(self, mail, steps):
        recap = self._filed("sent", "a", key="k-1", ownKey=True)
        told = {to for to, _subject in mail}
        assert told == {"review@staff.test", "crew@staff.test"}
        mail.clear()
        assert self._post("edited", "a", key="k-1", ownKey=True).status_code == 200
        assert {to for to, _subject in mail} == told
        # Its recap is gone, so the late photo files it again.
        CustomFieldValue.objects.filter(custom_recap=recap).delete()
        CustomRecapFile.objects.filter(custom_recap=recap).delete()
        recap.delete()
        CheckinRecapSubmission.objects.update(
            created_at=dj_tz.now() - _dt.timedelta(minutes=10)
        )
        mail.clear()
        res = self._post("sent", "a", "late", key="k-1", ownKey=True, latePhotos=True)
        assert res.status_code == 200, res.content
        assert {to for to, _subject in mail} == told

    def test_late_photo_leaves_a_saved_draft_and_reported_hours(self):
        from ambassadors.models import WalkupRecapDraft
        from ambassadors.walkup_draft import SHIFT_SCOPE

        recap = self._filed("sent", "a", key="k-1", ownKey=True)
        hours = {
            "state": "not_started", "reportedStart": "10:00 AM",
            "reportedEnd": "2:00 PM", "note": "",
        }
        recap.refresh_from_db()
        CustomRecap.objects.filter(pk=recap.pk).update(
            submit_checks={**recap.submit_checks, "clockAtSubmit": hours}
        )
        WalkupRecapDraft.objects.create(
            event=self.event, ambassador=self.ba, scope=SHIFT_SCOPE, payload={"v": 1}
        )
        res = self._post("sent", "a", "late", key="k-1", ownKey=True, latePhotos=True)
        assert res.status_code == 200, res.content
        recap.refresh_from_db()
        assert recap.submit_checks["clockAtSubmit"] == hours
        assert WalkupRecapDraft.objects.filter(event=self.event).exists()
        # An edit brings its own answers, so both go as before.
        assert self._post("edited", "a", key="k-1", ownKey=True).status_code == 200
        recap.refresh_from_db()
        assert recap.submit_checks["clockAtSubmit"]["reportedStart"] == ""
        assert not WalkupRecapDraft.objects.filter(event=self.event).exists()

    # -- a photo staff took off --------------------------------------------

    @pytest.mark.parametrize(
        ("late", "expected"),
        [
            (["late"], ["b", "late"]),
            # No list, or one that cannot be right: every photo sent is kept.
            (None, ["a", "b", "late"]),
            ([], ["a", "b", "late"]),
            ("late", ["a", "b", "late"]),
            (["late", "never-sent"], ["a", "b", "late"]),
        ],
    )
    def test_late_photo_does_not_bring_back_a_removed_one(self, late, expected):
        recap = self._filed("sent", "a", "b", key="k-1", ownKey=True)
        CustomRecapFile.objects.filter(custom_recap=recap, url=self._blob("a")).delete()
        if isinstance(late, list):
            late = [self._blob(name) for name in late]
        for _ in range(2):  # its answer was lost once
            res = self._post(
                "sent", "a", "b", "late", key="k-1", ownKey=True, latePhotos=True,
                **({} if late is None else {"latePhotoBlobs": late}),
            )
            assert res.status_code == 200, res.content
        assert self._photos_on(recap) == expected

    def test_the_late_list_is_not_used_when_the_recap_is_filed_again(self):
        late = [self._blob("late")]
        res = self._post(
            "sent", "a", "late", key="k-1", ownKey=True, latePhotos=True, latePhotoBlobs=late
        )
        assert res.status_code == 200, res.content
        assert self._photos_on(self._recaps().get()) == ["a", "late"]

    def test_late_photo_is_taken_when_staff_removed_the_receipt(self, monkeypatch):
        from recaps.receipt_gate import RecapNeedsAReceipt

        recap = self._filed("sent", "a", "receipt", key="k-1", ownKey=True)
        CustomRecapFile.objects.filter(
            custom_recap=recap, url=self._blob("receipt")
        ).delete()

        def no_receipt(*_args, **_kwargs):
            raise RecapNeedsAReceipt(5)

        monkeypatch.setattr(
            "recaps.receipt_gate.assert_custom_recap_has_receipt", no_receipt
        )
        photos = ("a", "receipt", "late")
        res = self._post("edited", *photos, key="k-1", ownKey=True)
        assert res.status_code == 400
        res = self._post(
            "sent", *photos, key="k-1", ownKey=True, latePhotos=True,
            latePhotoBlobs=[self._blob("late")],
        )
        assert res.status_code == 200, res.content
        assert self._photos_on(recap) == ["a", "late"]

    # -- recaps the link may not change ------------------------------------

    @pytest.mark.parametrize("another", [False, True])
    def test_approved_recap_is_refused_like_any_edit(self, another):
        self._filed("first", "a", key="k-1")
        recap = self._filed("x", "b", key="k-2", another=another)
        CustomRecap.objects.filter(pk=recap.pk).update(approved=True)
        count = self._recaps().count()
        res = self._post("changed", "c", key="k-2", another=another)
        assert res.status_code == 400
        assert res.json()["error"] == "recap_approved"
        assert self._recaps().count() == count
        assert self._quote_on(recap) == ["x"]
        assert "c" not in self._photos_on(recap)
        # Still that recap's key, so asking again gets the same answer.
        assert self._post("changed", "c", key="k-2", another=another).status_code == 400

    @pytest.mark.parametrize("another", [False, True])
    def test_deleted_recap_is_filed_again_like_any_edit(self, another):
        recap = self._filed("x", "a", key="k-1", another=another)
        CustomFieldValue.objects.filter(custom_recap=recap).delete()
        CustomRecapFile.objects.filter(custom_recap=recap).delete()
        recap.delete()
        CheckinRecapSubmission.objects.update(
            created_at=dj_tz.now() - _dt.timedelta(minutes=10)
        )
        again = self._filed("x", "a", key="k-1", another=another)
        assert self._recaps().count() == 1
        assert self._quote_on(again) == ["x"]

    @pytest.mark.parametrize("another", [False, True])
    def test_another_persons_key_does_not_reach_their_recap(self, another):
        theirs = self._filed("theirs", "a", key="k-1", another=another)
        other = self._person("two")
        assert (
            self._post("mine", "b", key="k-1", another=another, ba=other).status_code
            == 200
        )
        assert self._recaps(ba=other).count() == 1
        assert self._recaps().count() == 1
        assert self._quote_on(theirs) == ["theirs"]
        assert self._photos_on(theirs) == ["a"]

    @pytest.mark.parametrize("another", [False, True])
    def test_key_does_not_reach_a_recap_on_another_event_or_brand(self, another):
        here = self._filed("here", "a", key="k-1", another=another)
        next_door = self._event(self.tenant, self.template, name="Store 2")
        tenant, template, field, _ = self._brand("Other")
        other_brand = self._event(tenant, template, name="Store 3")
        res = self._post("there", "b", key="k-1", another=another, event=next_door)
        assert res.status_code == 200, res.content
        res = self._post(
            "brand", "c", key="k-1", another=another,
            event=other_brand, code=tenant.checkin_code, field=field,
        )
        assert res.status_code == 200, res.content
        assert self._quote_on(here) == ["here"]
        assert self._photos_on(here) == ["a"]
        assert self._quote_on(self._recaps(next_door).get()) == ["there"]
        assert self._quote_on(self._recaps(other_brand).get()) == ["brand"]

    @pytest.mark.parametrize("another", [False, True])
    def test_recap_staff_gave_to_someone_else_is_left_alone(self, another):
        recap = self._filed("x", "a", key="k-1", another=another)
        other = self._person("two")
        CustomRecap.objects.filter(pk=recap.pk).update(ambassador=other)
        assert self._post("y", "b", key="k-1", another=another).status_code == 200
        assert self._quote_on(recap) == ["x"]
        assert self._photos_on(recap) == ["a"]
        assert self._quote_on(self._recaps().get()) == ["y"]

    # -- two at once, and a request that died ------------------------------

    def _submit_at_once(self, submission, *, another):
        gate = threading.Barrier(2)

        def send(_):
            try:
                row = CheckinRecapSubmission.objects.get(pk=submission.pk)
                gate.wait(timeout=20)
                return checkin_web.submit_checkin_recap(
                    event=self.event,
                    ambassador=self.ba,
                    template=self.template,
                    field_values=[{"customFieldId": self.quote.id, "value": "x"}],
                    files=[{"blobName": self._blob("b")}],
                    total_engagements=None,
                    product_samples=[{"productId": self.mango.id, "quantity": 40}],
                    product_sales=[{"productId": self.mango.id, "quantity": 12}],
                    force_new=another,
                    submission=row,
                ).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            return set(pool.map(send, range(2)))

    @pytest.mark.parametrize("filed_before", [False, True])
    def test_two_copies_at_the_same_moment_are_one_recap(self, filed_before):
        self._filed("first", "a", key="k-1")
        if filed_before:
            recap = self._filed("x", "b", key="k-2", another=True)
            row = CheckinRecapSubmission.objects.get(recap=recap)
        else:
            row = CheckinRecapSubmission.objects.create(
                key="new:k-2", ambassador=self.ba, event=self.event
            )
        ids = self._submit_at_once(row, another=True)
        assert len(ids) == 1
        assert self._recaps().count() == 2
        recap = CustomRecap.objects.get(pk=ids.pop())
        assert self._quote_on(recap) == ["x"]
        assert self._photos_on(recap) == ["b"]
        assert self._sold_on(recap) == ["12"]
        assert CustomRecapProductSample.objects.filter(custom_recap=recap).count() == 1
        row.refresh_from_db()
        assert row.recap == recap

    def test_two_copies_through_the_link_are_one_recap(self):
        self._filed("first", "a", key="k-1")
        gate = threading.Barrier(2)

        def send(_):
            try:
                gate.wait(timeout=20)
                return self._post("x", "b", key="k-2", another=True).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            codes = sorted(pool.map(send, range(2)))
        # The second is told to ask again, or arrived after and updated it.
        assert codes in ([200, 200], [200, 503])
        assert self._recaps().count() == 2

    def test_fault_after_the_recap_is_saved_does_not_file_it_twice(self, monkeypatch):
        self._filed("first", "a", key="k-1")

        def boom(_recap_id, **_kwargs):
            raise RuntimeError("stopped here")

        with monkeypatch.context() as patched:
            patched.setattr("ambassadors.finalize_recap.enqueue_finalize_recap", boom)
            res = self._post("x", "b", key="k-2", another=True)
        assert res.status_code == 500
        assert self._recaps().count() == 2
        assert self._post("x", "b", key="k-2", another=True).status_code == 200
        assert self._recaps().count() == 2
