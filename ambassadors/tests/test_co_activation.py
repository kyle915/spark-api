"""Multi-brand activations: one BA form, one recap per brand.

Builds the FAMUS / Alcohol Armor / Wook Water group with the real setup
command, then files a Wook Water + FAMUS co-activation through the walk-up
write path and checks each brand only ever holds its own numbers.
"""

from __future__ import annotations

import base64
from io import BytesIO
from typing import Any

import pytest
from django.core.management import call_command
from django.utils import timezone
from graphql import GraphQLError
from PIL import Image

from ambassadors import checkin_web
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.co_brands import co_brand_lines, replace_request_co_brands, resolve_co_brands
from events.models import (
    Event,
    EventType,
    Location,
    Product,
    RequestCoBrand,
    RequestType,
    Retailer,
)
from recaps import co_activation
from recaps.models import (
    CheckinRecapSubmission,
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapFile,
    CustomRecapProductSample,
    CustomRecapTemplate,
    FileType,
)
from recaps.pdf import build_recap_pdf_html
from recaps.queries import CustomRecapQueriesService
from tenants.brand_groups import build_brand_group_compare, user_can_compare
from tenants.models import BrandGroup, BrandGroupAccess, Tenant
from tenants.types import _brand_group_for


def _field(template, name_part: str) -> CustomField:
    return CustomField.objects.get(
        custom_recap_template=template, name__icontains=name_part
    )


def _inked_signature() -> str:
    image = Image.new("L", (80, 40), 255)
    for x in range(8, 72):
        image.putpixel((x, 18), 15)
    buf = BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class _CoActivationBase(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.admin = self.create_user(
            username="admin-co@igniteproductions.co",
            email="admin-co@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_superuser=True,
        )
        call_command("setup_brand_group", apply=True, skip_images=True, stdout=_Sink())
        self.ww = Tenant.objects.get(slug="wook-water")
        self.famus = Tenant.objects.get(slug="famus-energy")
        self.aa = Tenant.objects.get(slug="alcohol-armor")
        ba_user = self.create_user(
            username="ba-co@test.com", email="ba-co@test.com", role=self.roles["ambassador"]
        )
        self.ba = self.create_ambassador(ba_user)
        FileType.objects.get_or_create(name="image", defaults={"created_by": self.admin})

        retail_ww = EventType.objects.get(tenant=self.ww, name="Retail Sampling")
        self.ww_tpl = CustomRecapTemplate.objects.get(tenant=self.ww, event_type=retail_ww)
        self.fm_tpl = CustomRecapTemplate.objects.get(
            tenant=self.famus, event_type__name="Retail Sampling"
        )
        self.event = self.create_event(
            name="Publix #1201",
            tenant=self.ww,
            address="100 Main St, Charlotte, NC 28202",
            event_type=retail_ww,
            date=timezone.now(),
        )

    def _blob(self, name: str) -> str:
        return f"recap_files/checkin/{self.event.uuid}/{name}.jpg"

    def _submit(self, co_brands):
        values = [
            {"customFieldId": str(_field(self.ww_tpl, "foot traffic").id), "value": "400"},
            {"customFieldId": str(_field(self.ww_tpl, "Sample format").id), "value": "Full can / bottle"},
            {"customFieldId": str(_field(self.ww_tpl, "consumers sampled").id), "value": "60"},
            {"customFieldId": str(_field(self.ww_tpl, "single cans").id), "value": "8"},
        ]
        return checkin_web.submit_checkin_recap(
            event=self.event,
            ambassador=self.ba,
            template=self.ww_tpl,
            field_values=values,
            files=[{"blobName": self._blob("host")}],
            total_engagements=None,
            co_brands=co_brands,
        )

    def _famus_entry(self) -> dict[str, Any]:
        product = Product.objects.filter(tenant=self.famus).order_by("id").first()
        return {
            "tenantId": str(self.famus.id),
            "fieldValues": [
                {"customFieldId": str(_field(self.fm_tpl, "consumers sampled").id), "value": "25"},
                {"customFieldId": str(_field(self.fm_tpl, "single cans").id), "value": "3"},
                # A shared-section id is ignored on a brand entry.
                {"customFieldId": str(_field(self.fm_tpl, "foot traffic").id), "value": "9999"},
                {"customFieldId": str(_field(self.fm_tpl, "First name").id), "value": "Alex"},
                {"customFieldId": str(_field(self.fm_tpl, "Last initial").id), "value": "m"},
                {"customFieldId": str(_field(self.fm_tpl, "Signature").id), "value": _inked_signature()},
            ],
            "productSamples": [{"productId": str(product.id), "quantity": 25}],
            "files": [{"blobName": self._blob("famus")}],
        }

    def _values(self, recap) -> dict[str, str]:
        return {
            v.custom_field.name: v.value
            for v in recap.custom_field_value.select_related("custom_field")
        }



@pytest.mark.django_db(transaction=True)
class TestCoActivation(_CoActivationBase):
    def test_setup_builds_group_programs_and_codes(self):
        group = BrandGroup.objects.get(slug="famus-alcohol-armor-wook-water")
        assert set(group.member_tenants().values_list("slug", flat=True)) == {
            "famus-energy",
            "alcohol-armor",
            "wook-water",
        }
        codes = {t.slug: t.checkin_code for t in (self.ww, self.famus, self.aa)}
        assert codes["wook-water"].startswith("WW-")
        assert codes["famus-energy"].startswith("FM-")
        assert codes["alcohol-armor"].startswith("AA-")
        for tenant in (self.ww, self.famus, self.aa):
            assert sorted(EventType.objects.filter(tenant=tenant).values_list("name", flat=True)) == [
                "Event Activation",
                "Retail Sampling",
            ]
            assert tenant.insights_trend_series == Tenant.TREND_SERIES_SALES
            assert tenant.auto_approve_requests is True
            assert "baesha@igniteproductions.co" in tenant.request_approved_cc_emails

        call_command("setup_brand_group", apply=True, skip_images=True, stdout=_Sink())
        for tenant in (self.ww, self.famus, self.aa):
            tenant.refresh_from_db()
            assert tenant.checkin_code == codes[tenant.slug]

    def test_co_activation_writes_one_recap_per_brand(self):
        host = self._submit([self._famus_entry()])
        host.refresh_from_db()
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)

        assert host.co_activation_key and slice_recap.co_activation_key == host.co_activation_key
        assert slice_recap.tenant_id == self.famus.id
        assert slice_recap.event.tenant_id == self.famus.id
        assert slice_recap.event.co_activation_host_id == self.event.id
        # Request auto-approve is on for the group; recaps still wait for review.
        assert self.ww.auto_approve_requests is True
        assert host.approved is False
        assert slice_recap.approved is False

        host_values = self._values(host)
        slice_values = self._values(slice_recap)
        assert host_values["Total number of consumers sampled"] == "60"
        assert slice_values["Total number of consumers sampled"] == "25"
        assert slice_values["First name"] == "Alex"
        assert slice_values["Last initial"] == "M"
        assert slice_values["Signature"].startswith("data:image/png;base64,")
        assert "Signature" not in host_values
        assert slice_values["Estimated store foot traffic"] == "400"
        assert host.total_engagements == 60
        assert slice_recap.total_engagements == 25
        assert slice_recap.custom_recap_product_sample.get().quantity == 25
        blobs = set(slice_recap.custom_recap_files.values_list("url", flat=True))
        assert self._blob("famus") in blobs and self._blob("host") in blobs
        assert self._blob("famus") not in set(host.custom_recap_files.values_list("url", flat=True))

        assert co_activation.co_activation_brand_names(host) == ["FAMUS Energy"]
        assert co_activation.co_activation_brand_names(slice_recap) == ["Wook Water"]

    def test_an_answer_cannot_name_a_photo_from_another_shift(self):
        field = _field(self.fm_tpl, "single cans")
        for sent, kept in (
            ("recap_files/checkin/some-other-event/a.jpg", False),
            (self._blob("answer"), True),
        ):
            entry: dict[str, Any] = self._famus_entry()
            entry["fieldValues"][1]["value"] = sent
            assert entry["fieldValues"][1]["customFieldId"] == str(field.id)
            self._submit([entry])
            values = CustomFieldValue.objects.filter(custom_field=field)
            assert [row.value for row in values] == ([sent] if kept else [])

    def test_a_famus_slice_without_a_signature_is_refused(self):
        from recaps.signoff import SignoffIncomplete

        entry = self._famus_entry()
        signature_id = str(_field(self.fm_tpl, "Signature").id)
        entry["fieldValues"] = [
            row for row in entry["fieldValues"] if row["customFieldId"] != signature_id
        ]
        with pytest.raises(SignoffIncomplete):
            self._submit([entry])
        assert not CustomRecap.objects.filter(ambassador=self.ba).exists()

    def test_dropping_co_brand_removes_slice_and_copy_event(self):
        host = self._submit([self._famus_entry()])
        copy_event_id = CustomRecap.objects.get(co_activation_parent=host).event_id
        checkin_web.submit_checkin_recap(
            event=self.event,
            ambassador=self.ba,
            template=self.ww_tpl,
            field_values=[
                {"customFieldId": str(_field(self.ww_tpl, "consumers sampled").id), "value": "60"},
            ],
            files=[{"blobName": self._blob("host")}],
            total_engagements=None,
            co_brands=[],
        )
        host.refresh_from_db()
        assert not CustomRecap.objects.filter(co_activation_parent=host).exists()
        assert not Event.objects.filter(id=copy_event_id).exists()
        assert host.co_activation_key is None

    # -- photos that follow a filed recap -----------------------------------

    def _late(self, host, host_photos, co_brands, late=None):
        """Photos sent after ``host`` was filed, with the answers it was filed with."""
        claim, _ = CheckinRecapSubmission.objects.get_or_create(
            key="late-1",
            ambassador=self.ba,
            event=self.event,
            defaults={"recap": host},
        )
        return checkin_web.submit_checkin_recap(
            event=self.event,
            ambassador=self.ba,
            template=self.ww_tpl,
            field_values=[
                {"customFieldId": str(_field(self.ww_tpl, "consumers sampled").id), "value": "60"},
            ],
            files=[{"blobName": self._blob(name)} for name in host_photos],
            total_engagements=None,
            co_brands=co_brands,
            submission=claim,
            late_photos=True,
            late_photo_blobs=late and [self._blob(name) for name in late],
        )

    def _photos(self, recap):
        return sorted(
            url.rsplit("/", 1)[-1].removesuffix(".jpg")
            for url in recap.custom_recap_files.values_list("url", flat=True)
        )

    def test_late_photos_leave_the_sister_brands_answers(self):
        host = self._submit([self._famus_entry()])
        host.refresh_from_db()
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)
        # Staff corrected both since then, on the sister brand's recap too.
        CustomFieldValue.objects.filter(
            custom_recap=slice_recap, custom_field=_field(self.fm_tpl, "single cans")
        ).update(value="4")
        CustomRecapProductSample.objects.filter(custom_recap=slice_recap).update(quantity=26)
        CustomRecap.objects.filter(pk=slice_recap.pk).update(total_engagements=26)
        slice_recap.refresh_from_db()
        answers = self._values(slice_recap)
        rows = set(slice_recap.custom_field_value.values_list("id", flat=True))

        entry = self._famus_entry()
        entry["files"].append({"blobName": self._blob("famus-late")})
        entry["files"].append({"blobName": "recap_files/checkin/another-shift/x.jpg"})
        for _ in range(2):  # its answer was lost once
            again = self._late(host, ["host", "host-late"], [entry])
            assert again.pk == host.pk
        assert self._photos(host) == ["host", "host-late"]
        assert self._photos(slice_recap) == ["famus", "famus-late", "host", "host-late"]
        filed = slice_recap.submitted_at
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)
        assert (slice_recap.submitted_at, slice_recap.total_engagements) == (filed, 26)
        assert self._values(slice_recap) == answers and answers[
            _field(self.fm_tpl, "single cans").name
        ] == "4"
        assert set(slice_recap.custom_field_value.values_list("id", flat=True)) == rows
        assert slice_recap.custom_recap_product_sample.get().quantity == 26
        late = slice_recap.custom_recap_files.get(url=self._blob("famus-late"))
        assert late.approved is False
        assert late.file_recap_category.tenant_id == self.famus.id

    @pytest.mark.parametrize("sent", [None, [], "other", "unreadable"])
    def test_late_photos_never_drop_or_add_a_sister_brand(self, sent):
        host = self._submit([self._famus_entry()])
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)
        if sent == "other":
            sent = [{"tenantId": str(self.aa.id), "fieldValues": [], "files": []}]
        elif sent == "unreadable":
            sent = [{"tenantId": str(self.famus.id), "files": ["famus-late", None]}]
        self._late(host, ["host", "host-late"], sent)
        assert CustomRecap.objects.get(co_activation_parent=host).pk == slice_recap.pk
        assert self._photos(slice_recap) == ["famus", "host", "host-late"]

    def test_late_photos_do_not_bring_back_what_staff_removed(self):
        host = self._submit([self._famus_entry()])
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)
        CustomRecapFile.objects.filter(
            custom_recap=slice_recap, url=self._blob("famus")
        ).delete()
        entry = self._famus_entry()
        entry["files"].append({"blobName": self._blob("famus-late")})
        self._late(host, ["host"], [entry], late=["famus-late"])
        assert self._photos(host) == ["host"]
        assert self._photos(slice_recap) == ["famus-late", "host"]

    def test_late_photo_of_a_sister_brand_when_the_host_has_none_left(self):
        host = self._submit([self._famus_entry()])
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)
        CustomRecapFile.objects.filter(custom_recap=host).delete()
        entry = self._famus_entry()
        entry["files"].append({"blobName": self._blob("famus-late")})
        self._late(host, ["host"], [entry], late=["famus-late"])
        assert self._photos(host) == []
        assert self._photos(slice_recap) == ["famus", "famus-late", "host"]

    def test_late_photo_is_taken_when_staff_cleared_the_sign_off(self):
        event = self.create_event(
            name="Publix #1202",
            tenant=self.famus,
            address="200 Main St, Charlotte, NC 28202",
            event_type=self.fm_tpl.event_type,
            date=timezone.now(),
        )
        claim = CheckinRecapSubmission.objects.create(
            key="signed-1", ambassador=self.ba, event=event
        )

        def send(*names, **extra):
            return checkin_web.submit_checkin_recap(
                event=event,
                ambassador=self.ba,
                template=self.fm_tpl,
                field_values=self._famus_entry()["fieldValues"],
                files=[
                    {"blobName": f"recap_files/checkin/{event.uuid}/{name}.jpg"}
                    for name in names
                ],
                total_engagements=None,
                submission=claim,
                **extra,
            )

        recap = send("a")
        initial = CustomFieldValue.objects.get(
            custom_recap=recap, custom_field=_field(self.fm_tpl, "Last initial")
        )
        CustomFieldValue.objects.filter(pk=initial.pk).update(value="")
        assert send("a", "late", late_photos=True).pk == recap.pk
        assert self._photos(recap) == ["a", "late"]
        initial.refresh_from_db()
        assert initial.value == ""

    def test_recap_pdf_labels_co_activation_and_keeps_host_store(self):
        location = Location.objects.create(
            name="Charlotte", code="CLT", zip="28202", created_by=self.admin
        )
        self.event.location = location
        self.event.retailer = Retailer.objects.create(
            name="Publix",
            address="100 Main St, Charlotte, NC 28202",
            store_contact="",
            location=location,
            tenant=self.ww,
            created_by=self.admin,
        )
        self.event.save(update_fields=["location", "retailer"])
        host = self._submit([self._famus_entry()])
        slice_recap = CustomRecap.objects.get(co_activation_parent=host)

        host_html = build_recap_pdf_html(host, [], public_share=True)
        slice_html = build_recap_pdf_html(slice_recap, [], public_share=True)

        assert "Co-activation with FAMUS Energy" in host_html
        assert "Co-activation with Wook Water" in slice_html
        assert "<span>City</span><strong>Charlotte</strong>" in slice_html
        assert "<span>Retailer</span><strong>Publix</strong>" in slice_html
        assert "<span>Total Engagements</span><strong>25</strong>" in slice_html
        assert "<span>Total Engagements</span><strong>60</strong>" in host_html

        checkin_web.submit_checkin_recap(
            event=self.event,
            ambassador=self.ba,
            template=self.ww_tpl,
            field_values=[
                {"customFieldId": str(_field(self.ww_tpl, "consumers sampled").id), "value": "60"},
            ],
            files=[{"blobName": self._blob("host")}],
            total_engagements=None,
            co_brands=[],
        )
        host.refresh_from_db()
        assert "Co-activation" not in build_recap_pdf_html(host, [], public_share=True)

    def test_needs_review_lists_host_only(self):
        host = self._submit([self._famus_entry()])
        service = CustomRecapQueriesService()
        famus_review = service.get_filtered_queryset(tenant_id=self.famus.id, approved=False)
        assert not famus_review.exists()
        ww_review = service.get_filtered_queryset(tenant_id=self.ww.id, approved=False)
        assert list(ww_review.values_list("id", flat=True)) == [host.id]
        assert [r.id for r in co_activation.activation_recaps(host)][0] == host.id

    def test_compare_keeps_each_brand_on_its_own_numbers(self):
        host = self._submit([self._famus_entry()])
        CustomRecap.objects.filter(co_activation_key=host.co_activation_key).update(approved=True)
        data = build_brand_group_compare(self.ww.brand_group, None, None)
        rows = {row["name"]: row for row in data["brands"]}
        assert rows["Wook Water"]["consumers_sampled"] == 60
        assert rows["Wook Water"]["units_sold"] == 8
        assert rows["FAMUS Energy"]["consumers_sampled"] == 25
        assert rows["FAMUS Energy"]["units_sold"] == 3
        assert rows["Alcohol Armor"]["recaps"] == 0
        assert data["co_activations"] == 1
        assert data["activations"] == 1

        co_only = build_brand_group_compare(self.ww.brand_group, None, None, True)
        assert {r["name"]: r["recaps"] for r in co_only["brands"]}["Wook Water"] == 1

    def test_compare_access(self):
        client = self.create_user(
            username="client-co@test.com", email="client-co@test.com", role=self.roles["client"]
        )
        group_id = self.ww.brand_group_id
        assert user_can_compare(self.admin.id, group_id, is_admin=True)
        assert not user_can_compare(client.id, group_id, is_admin=False)
        BrandGroupAccess.objects.create(brand_group_id=group_id, user=client)
        assert user_can_compare(client.id, group_id, is_admin=False)

    def test_brand_group_type_and_walkup_options(self):
        group = _brand_group_for(self.ww)
        assert [b.name for b in group.brands] == ["Alcohol Armor", "FAMUS Energy", "Wook Water"]
        assert [b.is_self for b in group.brands] == [False, False, True]

        options = checkin_web.serialize_co_brand_options(self.event)
        assert [b["name"] for b in options["brands"]] == ["Alcohol Armor", "FAMUS Energy"]
        famus = options["brands"][1]
        assert {s["name"] for s in famus["sections"]} == {
            "Brand Results",
            "Brand Feedback",
            "Store sign-off",
        }
        armor = options["brands"][0]
        assert "Store sign-off" not in {s["name"] for s in armor["sections"]}
        assert len(famus["products"]) == Product.objects.filter(tenant=self.famus).count()

    def test_request_co_brand_validation(self):
        request = self.create_request(
            name="Co-activation request",
            date=timezone.now().date(),
            address="100 Main St, Charlotte, NC 28202",
            client=None,
            distributor=None,
            retailer=None,
            request_type=RequestType.objects.get(tenant=self.ww, name="Retail Sampling"),
            tenant=self.ww,
        )
        famus_sku = Product.objects.filter(tenant=self.famus).first()
        aa_sku = Product.objects.filter(tenant=self.aa).first()

        with pytest.raises(GraphQLError):
            resolve_co_brands(self.ww.id, [{"tenantId": self.ww.id, "productIds": []}])
        with pytest.raises(GraphQLError):
            resolve_co_brands(self.ww.id, [{"tenantId": self.famus.id, "productIds": []}])
        with pytest.raises(GraphQLError):
            resolve_co_brands(self.ww.id, [{"tenantId": self.famus.id, "productIds": [aa_sku.id]}])
        outsider = self.create_tenant(name="Outsider")
        with pytest.raises(GraphQLError):
            resolve_co_brands(self.ww.id, [{"tenantId": outsider.id, "productIds": [famus_sku.id]}])

        replace_request_co_brands(
            request,
            [
                {"tenantId": self.famus.id, "productIds": [famus_sku.id]},
                {"tenantId": self.aa.id, "productIds": [aa_sku.id]},
            ],
        )
        assert RequestCoBrand.objects.filter(request=request).count() == 2
        assert co_brand_lines(request) == [
            f"Alcohol Armor: {aa_sku.name}",
            f"FAMUS Energy: {famus_sku.name}",
        ]
        replace_request_co_brands(request, None)
        assert RequestCoBrand.objects.filter(request=request).count() == 2
        replace_request_co_brands(request, [])
        assert not RequestCoBrand.objects.filter(request=request).exists()


APPROVE_CUSTOM_RECAP = """
mutation Approve($id: ID!, $approved: Boolean!) {
  approveCustomRecap(input: { id: $id, approved: $approved }) {
    success
    customRecap { approved coActivation { isPrimary brandNames } }
  }
}
"""

COMPARE = """
query Compare($tenantId: ID!) {
  canCompareBrands(tenantId: $tenantId)
  brandGroupCompare(tenantId: $tenantId) {
    groupName
    activations
    coActivations
    brands { name consumersSampled unitsSold conversionPct }
    notes
  }
}
"""

TENANT_PUBLIC = """
query Public($slug: String!) {
  tenantPublic(requestUrlName: $slug) {
    name
    brandGroup { name brands { name requestUrlName isSelf } }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestCoActivationGraphQL(_CoActivationBase):
    endpoint_path = "/api/v1/graphql/clients"

    @pytest.fixture(autouse=True)
    def schema_setup(self, setup):
        from config.schema_client import schema_clients

        self.schema = schema_clients

    @pytest.mark.asyncio
    async def test_approving_host_approves_and_mails_every_brand(self):
        from asgiref.sync import sync_to_async
        from unittest import mock

        # The off-thread finalize re-enters sync_to_async and would block the
        # async test's executor for its 90s timeout.
        with mock.patch("ambassadors.checkin_web._finalize_recap_offthread"):
            host = await sync_to_async(lambda: self._submit([self._famus_entry()]))()
        with mock.patch("recaps.mutations._kick_recap_approved_notify") as kick:
            kick.return_value = None

            async def _noop(*_a, **_k):
                return None

            kick.side_effect = _noop
            result = await self._execute_mutation_authenticated(
                APPROVE_CUSTOM_RECAP,
                {"id": str(host.id), "approved": True},
                self.admin,
                self.endpoint_path,
            )
        assert result.errors is None, result.errors
        payload = result.data["approveCustomRecap"]
        assert payload["success"] is True
        assert payload["customRecap"]["coActivation"] == {
            "isPrimary": True,
            "brandNames": ["FAMUS Energy"],
        }
        slice_recap = await sync_to_async(CustomRecap.objects.get)(co_activation_parent=host)
        assert slice_recap.approved is True
        mailed = [call.args[0].tenant_id for call in kick.call_args_list]
        assert sorted(mailed) == sorted([self.ww.id, self.famus.id])

    @pytest.mark.asyncio
    async def test_compare_query_is_staff_or_granted_only(self):
        from asgiref.sync import sync_to_async

        client = await sync_to_async(self.create_user)(
            username="client-gql@test.com", email="client-gql@test.com", role=self.roles["client"]
        )
        await sync_to_async(self.create_tenanted_user)(client, self.ww)
        denied = await self._execute_mutation_authenticated(
            COMPARE, {"tenantId": str(self.ww.id)}, client, self.endpoint_path
        )
        assert denied.errors is None, denied.errors
        assert denied.data == {"canCompareBrands": False, "brandGroupCompare": None}

        staff = await self._execute_mutation_authenticated(
            COMPARE, {"tenantId": str(self.ww.id)}, self.admin, self.endpoint_path
        )
        assert staff.errors is None, staff.errors
        assert staff.data["canCompareBrands"] is True
        names = [b["name"] for b in staff.data["brandGroupCompare"]["brands"]]
        assert names == ["Alcohol Armor", "FAMUS Energy", "Wook Water"]

    @pytest.mark.asyncio
    async def test_public_tenant_exposes_brand_group(self):
        result = await self._execute_mutation(
            TENANT_PUBLIC, {"slug": "wook-water"}, self.endpoint_path
        )
        assert result.errors is None, result.errors
        group = result.data["tenantPublic"]["brandGroup"]
        assert [b["requestUrlName"] for b in group["brands"]] == [
            "alcohol-armor",
            "famus-energy",
            "wook-water",
        ]
        assert [b["isSelf"] for b in group["brands"]] == [False, False, True]


class _Sink:
    def write(self, *_args, **_kwargs):
        return None

    def flush(self):
        return None
