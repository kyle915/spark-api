"""The notes and reviews section of an ambassador's profile, asked with the
page's own queries and the ids the page holds: global ones throughout."""
import base64

import pytest

from ambassadors.models import (
    Ambassador,
    AmbassadorNote,
    AmbassadorReview,
    AmbassadorSkill,
    Skill,
)
from events.models import Client
from utils.tests.test_security_log import Base, gql

SECTION = """
query Section($ambassadorId: ID!, $tenantId: ID) {
  ambassadorNotes(first: 50, filters: {ambassadorId: $ambassadorId, tenantId: $tenantId}) {
    edges { node { id uuid note createdAt updatedAt } }
  }
  ambassadorReviews(first: 50, filters: {ambassadorId: $ambassadorId, tenantId: $tenantId}) {
    edges { node { id uuid score review createdAt } }
  }
}
"""


def global_id(kind, row) -> str:
    return base64.b64encode(f"{kind}:{row.pk}".encode()).decode()


def change(name, fields="", **values):
    """The answer to one change, with the input type named after it."""
    kind = name[0].upper() + name[1:]
    query = (
        f"mutation M($input: {kind}Input!) "
        f"{{ {name}(input: $input) {{ success message {fields} }} }}"
    )
    return query, {"input": values}


@pytest.mark.django_db(transaction=True)
class TestProfileNotesAndReviews(Base):
    @pytest.fixture(autouse=True)
    def _profile(self, _people):
        self.other_brand = self.create_tenant(name="Second Sample Brand")
        self.ambassador = self._ambassador("one")
        self.someone_else = self._ambassador("two")
        for brand, who, words in [
            (self.brand, self.ambassador, "Has a cooler"),
            (self.other_brand, self.ambassador, "Other brand"),
            (self.brand, self.someone_else, "Not this person"),
        ]:
            common = dict(ambassador=who, tenant=brand, created_by=self.admin, updated_by=self.admin)
            AmbassadorNote.objects.create(note=words, **common)
            AmbassadorReview.objects.create(review=words, score=4, **common)
        self.who = global_id("AmbassadorType", self.ambassador)
        self.where = global_id("TenantType", self.brand)

    def _ambassador(self, name):
        user = self.create_user(
            f"{name}-{self.brand.pk}", f"{name}-{self.brand.pk}@example.test",
            self.roles["ambassador"], "Sample-pass-1",
        )
        self.create_tenanted_user(user, self.brand)
        return Ambassador.objects.create(
            user=user, address="1 Sample St", is_active=True,
            created_by=self.admin, updated_by=self.admin,
        )

    def _section(self, user=None, **values):
        asked = {"ambassadorId": self.who, "tenantId": self.where, **values}
        body = gql(SECTION, asked, user=user or self.admin).json()
        assert "errors" not in body, body
        return tuple(
            [edge["node"] for edge in body["data"][name]["edges"]]
            for name in ("ambassadorNotes", "ambassadorReviews")
        )

    def _change(self, name, fields="", user=None, **values):
        body = gql(*change(name, fields, **values), user=user or self.admin).json()
        assert "errors" not in body, body
        return body["data"][name]

    def test_the_section_opens_with_this_persons_notes_and_reviews(self):
        notes, reviews = self._section()
        assert [n["note"] for n in notes] == ["Has a cooler"]
        assert [(r["review"], r["score"]) for r in reviews] == [("Has a cooler", 4)]
        assert notes[0]["createdAt"] and reviews[0]["createdAt"]

    def test_with_no_brand_chosen_staff_see_every_brand(self):
        notes, reviews = self._section(tenantId=None)
        assert {n["note"] for n in notes} == {"Has a cooler", "Other brand"}
        assert {r["review"] for r in reviews} == {"Has a cooler", "Other brand"}

    def test_plain_numbers_still_work(self):
        notes, reviews = self._section(
            ambassadorId=str(self.ambassador.pk), tenantId=str(self.brand.pk)
        )
        assert len(notes) == len(reviews) == 1

    def test_a_note_can_be_added_changed_and_deleted(self):
        added = self._change(
            "createAmbassadorNote", ambassadorId=self.who, tenantId=self.where, note="On time"
        )
        assert added["success"], added
        note = next(n for n in self._section()[0] if n["note"] == "On time")
        changed = self._change("updateAmbassadorNote", noteId=note["id"], note="Always on time")
        assert changed["success"], changed
        assert "Always on time" in [n["note"] for n in self._section()[0]]
        deleted = self._change("deleteAmbassadorNote", noteId=note["id"])
        assert deleted["success"], deleted
        assert [n["note"] for n in self._section()[0]] == ["Has a cooler"]
        assert AmbassadorNote.objects.count() == 3

    def test_a_review_can_be_added_and_deleted(self):
        added = self._change(
            "createAmbassadorReview",
            ambassadorId=self.who, tenantId=self.where, score=5, review="Great energy",
        )
        assert added["success"], added
        review = next(r for r in self._section()[1] if r["review"] == "Great energy")
        deleted = self._change("deleteAmbassadorReview", reviewId=review["id"])
        assert deleted["success"], deleted
        assert AmbassadorReview.objects.count() == 3

    def test_one_note_review_or_skill_opens_by_its_id(self):
        skill = AmbassadorSkill.objects.create(
            ambassador=self.ambassador, created_by=self.admin, updated_by=self.admin,
            skill=Skill.objects.create(
                name=f"Sample skill {self.brand.pk}", created_by=self.admin, updated_by=self.admin
            ),
        )
        note, review = AmbassadorNote.objects.earliest("pk"), AmbassadorReview.objects.earliest("pk")
        body = gql(
            """query One($n: ID!, $r: ID!, $s: ID!, $who: ID!) {
              ambassadorNote(noteId: $n) { note }
              ambassadorReview(reviewId: $r) { review }
              ambassadorSkill(ambassadorSkillId: $s) { uuid }
              ambassadorSkills(filters: {ambassadorId: $who}) { edges { node { uuid } } }
            }""",
            {
                "n": global_id("AmbassadorNoteType", note),
                "r": global_id("AmbassadorReviewType", review),
                "s": global_id("AmbassadorSkillType", skill),
                "who": self.who,
            },
            user=self.admin,
        ).json()
        assert "errors" not in body, body
        assert body["data"]["ambassadorNote"]["note"] == note.note
        assert body["data"]["ambassadorReview"]["review"] == review.review
        assert body["data"]["ambassadorSkill"]["uuid"] == str(skill.uuid)
        assert len(body["data"]["ambassadorSkills"]["edges"]) == 1

    def test_every_filter_reads_a_global_id(self):
        client = Client.objects.create(
            name="Sample client", tenant=self.brand, created_by=self.admin, updated_by=self.admin
        )
        skill = Skill.objects.create(
            name=f"Another skill {self.brand.pk}", created_by=self.admin, updated_by=self.admin
        )
        AmbassadorSkill.objects.create(
            ambassador=self.ambassador, skill=skill, created_by=self.admin, updated_by=self.admin
        )
        ids = {
            "client": global_id("ClientType", client),
            "by": global_id("CustomUserType", self.admin),
            "skill": global_id("SkillType", skill),
        }
        added = self._change(
            "createAmbassadorReview", ambassadorId=self.who, tenantId=self.where,
            clientId=ids["client"], score=5, review="For the client",
        )
        assert added["success"], added
        body = gql(
            """query All($client: ID!, $by: ID!, $skill: ID!) {
              ambassadorReviews(filters: {clientId: $client}) { edges { node { review } } }
              ambassadorNotes(filters: {createdById: $by}) { edges { node { note } } }
              ambassadorSkills(filters: {skillId: $skill}) { edges { node { uuid } } }
            }""",
            ids,
            user=self.admin,
        ).json()
        assert "errors" not in body, body
        found = {name: page["edges"] for name, page in body["data"].items()}
        assert [e["node"]["review"] for e in found["ambassadorReviews"]] == ["For the client"]
        assert len(found["ambassadorNotes"]) == 3
        assert len(found["ambassadorSkills"]) == 1

    @pytest.mark.parametrize("wrong", ["not an id", "%%%", "Tm9wZQ=="])
    def test_a_wrong_id_finds_nothing_to_change(self, wrong):
        for name, field in [
            ("updateAmbassadorNote", "noteId"),
            ("deleteAmbassadorNote", "noteId"),
            ("deleteAmbassadorReview", "reviewId"),
        ]:
            answer = self._change(name, **{field: wrong})
            assert not answer["success"] and "not found" in answer["message"]
        assert AmbassadorNote.objects.count() == AmbassadorReview.objects.count() == 3

    def test_a_brand_login_still_reads_and_changes_none_of_it(self):
        notes, reviews = self._section(user=self.client_user)
        assert notes == reviews == []
        note = AmbassadorNote.objects.earliest("pk")
        body = gql(
            *change("deleteAmbassadorNote", noteId=global_id("AmbassadorNoteType", note)),
            user=self.client_user,
        ).json()
        assert "Only Ignite admins" in body["errors"][0]["message"]
        review = AmbassadorReview.objects.earliest("pk")
        refused = self._change(
            "deleteAmbassadorReview", user=self.client_user,
            reviewId=global_id("AmbassadorReviewType", review),
        )
        assert not refused["success"]
        assert AmbassadorNote.objects.count() == AmbassadorReview.objects.count() == 3
