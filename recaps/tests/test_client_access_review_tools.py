"""Review tools on one recap: they answer only for a recap the login can open."""

from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async

from ambassadors.models import Attendance, Source
from recaps import models
from utils.tests.client_access_base import ClientAccessCase

REUSE = """query P($id: ID!, $custom: Boolean!) {
  recapPhotoReuse(recapId: $id, isCustom: $custom) {
    items { fileId fileUrl status label matches { recapId eventDate fileUrl } }
  }
}"""
CHECKS = """query C($id: ID!, $custom: Boolean!) {
  recapReviewChecks(recapId: $id, isCustom: $custom) { code label status detail }
}"""
QUALITY = """query Q($id: ID!, $custom: Boolean!) {
  recapQualityFlags(recapId: $id, isCustom: $custom) {
    score flags { code label severity }
  }
}"""
BATCH = """query B($ids: [ID!]!, $custom: Boolean!) {
  recapReviewFlags(recapIds: $ids, isCustom: $custom) {
    recapId flags { code label }
  }
}"""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("custom", [False, True], ids=["legacy", "custom"])
class TestReviewTools(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _photos(self, _brands):
        self.photo_type = self.create_file_type("Image", extension=".jpg")

    def _recap(self, event, *, custom, photo, approved=True, **kwargs):
        """A recap with nothing filled in and the same photo filed twice."""
        common = {
            "name": "Recap", "event": event, "approved": approved,
            "ambassador": self.ba, "created_by": self.staff,
            "updated_by": self.staff, "total_engagements": 5000, **kwargs,
        }
        if custom:
            template = models.CustomRecapTemplate.objects.create(
                name="Form", tenant=event.tenant, created_by=self.staff,
                event_type=self.create_event_type("Retail", event.tenant),
            )
            recap = models.CustomRecap.objects.create(
                tenant=event.tenant, custom_recap_template=template, **common
            )
            for _ in range(2):
                models.CustomRecapFile.objects.create(
                    name=photo, url=f"recap_files/{photo}", custom_recap=recap,
                    file_type=self.photo_type, created_by=self.staff,
                )
            return recap
        recap = models.Recap.objects.create(**common)
        for _ in range(2):
            models.RecapFile.objects.create(
                name=photo, file=f"recap_files/{photo}", recap=recap,
                file_type=self.photo_type, created_by=self.staff,
            )
        return recap

    async def _answers(self, user, recap, custom):
        """(photo reuse, review checks, quality) hold something about it."""
        args = {"id": str(recap.id), "custom": custom}
        reuse = (await self.ask(user, REUSE, **args))["recapPhotoReuse"]["items"]
        checks = (await self.ask(user, CHECKS, **args))["recapReviewChecks"]
        quality = (await self.ask(user, QUALITY, **args))["recapQualityFlags"]
        batch = await self.ask(user, BATCH, ids=[str(recap.id)], custom=custom)
        return (
            bool(reuse),
            any(c["status"] != "na" for c in checks),
            bool(quality["flags"]) or quality["score"] != 100,
            bool(batch["recapReviewFlags"][0]["flags"]),
        )

    @pytest.mark.asyncio
    async def test_they_follow_what_the_login_can_open(self, custom):
        create = sync_to_async(self._recap)
        shared = await create(self.event_1, custom=custom, photo="a.jpg")
        draft = await create(
            self.event_1, custom=custom, photo="b.jpg", approved=False
        )
        archived = await create(
            self.event_1, custom=custom, photo="c.jpg", archived_at=self.now
        )
        elsewhere = await create(self.event_2, custom=custom, photo="d.jpg")
        for user, allowed in (
            (self.client_b, []),
            (self.client_a, [shared, elsewhere]),
            (self.distributor_user, [shared]),
            (self.ba_user, [shared, draft, archived, elsewhere]),
            (self.other_ba_user, []),
            (self.staff, [shared, draft, archived, elsewhere]),
        ):
            for recap in (shared, draft, archived, elsewhere):
                got = await self._answers(user, recap, custom)
                assert set(got) == {recap in allowed}, (user.email, recap.id, got)

    @pytest.mark.asyncio
    async def test_a_match_on_a_recap_they_cannot_open_is_not_named(self, custom):
        create = sync_to_async(self._recap)
        mine = await create(self.event_1, custom=custom, photo="same.jpg")
        await create(self.event_1, custom=custom, photo="same.jpg", approved=False)
        await create(self.event_1, custom=custom, photo="same.jpg", archived_at=self.now)
        await create(self.event_b, custom=custom, photo="same.jpg")
        visible = await create(self.event_2, custom=custom, photo="same.jpg")
        args = {"id": str(mine.id), "custom": custom}
        for user, expected in (
            (self.client_a, {str(visible.id)}), (self.distributor_user, set()),
        ):
            items = (await self.ask(user, REUSE, **args))["recapPhotoReuse"]["items"]
            assert len(items) == 2
            for item in items:
                assert {m["recapId"] for m in item["matches"]} == expected
                assert item["status"] == ("reused" if expected else "clear")
        staff = (await self.ask(self.staff, REUSE, **args))["recapPhotoReuse"]["items"]
        assert len(staff[0]["matches"]) == 4

    @pytest.mark.asyncio
    async def test_check_in_distance_is_staff_only(self, custom):
        recap = await sync_to_async(self._recap)(
            self.event_1, custom=custom, photo="a.jpg"
        )

        def _punch():
            type(self.event_1).objects.filter(pk=self.event_1.pk).update(
                coordinates=[41.88, -87.63]
            )
            for name, hours in (("clock_in", 0), ("clock_out", 3)):
                source, _ = Source.objects.get_or_create(name=name)
                Attendance.objects.create(
                    ambassador=self.ba, event=self.event_1, source=source,
                    clock_time=self.event_1.start_time + timedelta(hours=hours),
                    coordinates=[41.98, -87.63], created_by=self.staff,
                )

        await sync_to_async(_punch)()
        args = {"id": str(recap.id), "custom": custom}
        for user in (self.client_a, self.distributor_user):
            checks = (await self.ask(user, CHECKS, **args))["recapReviewChecks"]
            assert {c["code"] for c in checks}.isdisjoint(
                {"gps_distance", "clock_out_distance"}
            )
            assert " mi" not in str(checks)
            # The one line a brand's page does show.
            assert any(c["code"] == "duplicate_photos" for c in checks)
            batch = await self.ask(user, BATCH, ids=[str(recap.id)], custom=custom)
            assert " mi" not in str(batch)
        staff = (await self.ask(self.staff, CHECKS, **args))["recapReviewChecks"]
        assert "6.9 mi" in str(staff)
