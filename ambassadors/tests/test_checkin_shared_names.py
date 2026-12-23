"""Check-in, when two product lines of the brand share a product name.

Every brand and number here is made up.
"""

from __future__ import annotations

import pytest

from ambassadors import checkin_web
from ambassadors.tests.two_line_brand import LAGOON, SUMMIT, TwoLineBrand, ticked
from recaps.models import CustomFieldValue, FileType
from recaps.shared_names import RecapLines, SharedNames

OLD, NEW, KELP = (LAGOON, "Quince"), (SUMMIT, "Quince"), (LAGOON, "Kelp")


@pytest.mark.django_db(transaction=True)
class TestCheckinWithSharedNames(TwoLineBrand):
    @pytest.fixture(autouse=True)
    def person(self, setup):
        self.ba = self.create_ambassador(
            self.create_user(
                username="ba@example.test",
                email="ba@example.test",
                role=self.setup_default_roles()["ambassador"],
            )
        )
        FileType.objects.get_or_create(name="image", defaults={"created_by": self.sys})
        for form in (self.form, self.summit_form):
            form.layout = {**form.layout, "productSales": True}
            form.save()

    def filed(self, *, poured=None, sold=None, form=None, event=None):
        """File one recap at check-in; ``(recap, {field name: value})``."""
        event = event or self.demo().event
        recap = checkin_web.submit_checkin_recap(
            event=event,
            ambassador=self.ba,
            template=form or self.form,
            field_values=[],
            files=[{"blobName": f"recap_files/checkin/{event.uuid}/table.jpg"}],
            total_engagements=None,
            product_samples=self.rows(poured),
            product_sales=self.rows(sold),
            force_new=True,
        )
        answers = dict(
            CustomFieldValue.objects.filter(custom_recap=recap).values_list(
                "custom_field__name", "value"
            )
        )
        return recap, answers

    def rows(self, counts):
        return [
            {"productId": self.products[pair].id, "quantity": n}
            for pair, n in (counts or {}).items()
        ]

    def read_back(self, recap, answers):
        """What every report makes of the filed sold lines."""
        reader = RecapLines(SharedNames.for_tenant(self.tenant.id), [recap.id])
        return {
            tuple(reader.products(name.split(": ", 1)[1], f"C{recap.id}") or ()): value
            for name, value in answers.items()
        }

    def test_both_lines_keep_their_own_units(self):
        recap, answers = self.filed(sold={OLD: 4, NEW: 9})
        assert answers == {
            f"Units sold: {ticked(*OLD)}": "4",
            f"Units sold: {ticked(*NEW)}": "9",
        }
        assert self.read_back(recap, answers) == {
            (self.products[OLD].id,): "4",
            (self.products[NEW].id,): "9",
        }

    def test_the_line_is_written_only_where_the_recap_does_not_say_it(self):
        assert self.filed(poured={NEW: 5}, sold={NEW: 9})[1] == {"Units sold: Quince": "9"}
        assert self.filed(poured={OLD: 5}, sold={NEW: 9, OLD: 1})[1] == {
            "Units sold: Quince": "1",
            f"Units sold: {ticked(*NEW)}": "9",
        }
        assert self.filed(form=self.summit_form, sold={NEW: 9})[1] == {"Units sold: Quince": "9"}
        assert self.filed(sold={KELP: 2})[1] == {"Units sold: Kelp": "2"}

    def test_the_form_does_not_ask_for_a_filed_line_again(self):
        recap, _answers = self.filed(sold={OLD: 4, NEW: 9, KELP: 1})
        self.field(self.form, "Shopper quote", "text")
        self.field(self.form, "Units sold: Something else")
        form = checkin_web.serialize_template(recap.event) or {}
        asked = [f["name"] for section in form["sections"] for f in section["fields"]]
        assert sorted(asked) == ["Shopper quote", "Units sold: Something else"]
