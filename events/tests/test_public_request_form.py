"""The public request form (createRequestByUrl): brand, rows, answer, mail, pace."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from graphql import GraphQLError

from events import models as em
from events.mutations import RequestWithDependenciesMutationService
from events.tests.base import EventsGraphQLTestCase
from tenants.models import BrandGroup, Tenant
from utils.mailer import Mailer

# What the website sends today, word for word.
PAGE_MUTATION = """
mutation CreateRequestByUrl(
  $input: CreateRequestWithDependenciesInput!
  $requestUrlName: String!
) {
  createRequestByUrl(input: $input, requestUrlName: $requestUrlName) {
    success
    message
    request {
      id
      uuid
      name
      address
      status { slug }
      rmmAsigned { firstName lastName email }
    }
  }
}
"""

WIDE_MUTATION = """
mutation Wide(
  $input: CreateRequestWithDependenciesInput!
  $requestUrlName: String!
) {
  createRequestByUrl(input: $input, requestUrlName: $requestUrlName) {
    success
    message
    request {
      name
      notes
      date
      requestorEmail
      clientName
      storeManagerPhone
      caseDropProofToken
      market
      productNames
      products { name }
      storeManagers { name phone }
      coBrands { tenantName }
      requestType { name }
      retailer { name storeContact }
      distributor { name email }
      billingEntity { name }
      location { name }
      timezone { name }
      activityLog { summary }
      events { uuid }
      event { uuid }
      eventsCount
      recapsFiledCount
      recapEventUuid
      recapDismissed
      openShiftsTotal
      openShifts { uuid }
      createdBy { email }
      tenant {
        name
        linkedSheetUrl
        checkinCode
        recapRecipientEmails
        defaultExternalRmm { email }
      }
    }
  }
}
"""

TYPED = {
    "name": "Typed venue name",
    "address": "77 Typed Street, Austin, TX 78701",
    "notes": "Typed notes",
    "requestorEmail": "visitor@shop-mail.test",
    "clientName": "Typed Person",
    "clientEmail": "visitor@shop-mail.test",
    "distributorName": "Typed distributor",
    "distributorEmail": "",
    "retailerName": "Typed retailer",
    "retailerAddress": "77 Typed Street, Austin, TX 78701",
    "retailerStoreContact": "Typed contact",
    "storeManagerName": "Typed manager",
    "storeManagerPhone": "5125550100",
    "accountSpendAmount": "Typed spend",
    "eventAssetsNeeded": "Typed assets",
    "loadInTime": "Typed load in",
    "onsitePoc": "Typed poc",
    "additionalTeamDetails": "Typed team details",
    "casesToBeShipped": "Typed cases",
}


@pytest.mark.django_db(transaction=True)
class TestPublicRequestForm(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self):
        from config.schema_client import schema_clients

        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.manager = self.create_user(
            username="routing@team-mail.test",
            email="routing@team-mail.test",
            first_name="Robin",
            last_name="Routing",
            role=self.roles["client"],
        )
        self.timezone = em.TimeZone.objects.create(
            name="UTC", code="UTC", offset=0, created_by=self.system_user
        )
        state = em.State.objects.create(
            name="Texas", code="TX", created_by=self.system_user
        )
        self.location = em.Location.objects.create(
            name="Austin", zip="78701", state=state, created_by=self.system_user
        )
        self.alpha = self._brand("Alpha Drinks", "alpha-drinks")
        self.beta = self._brand("Beta Drinks", "beta-drinks")
        self.quick = self._brand("Quick Drinks", "quick-drinks")
        Tenant.objects.filter(pk=self.quick["tenant"].pk).update(
            auto_approve_requests=True,
            request_approved_cc_emails="lead@brand-mail.test",
        )
        self.torch = self._brand("Torch THC", "keee-torch-thc")

    def _brand(self, name, slug):
        tenant = self.create_tenant(name=name, slug=slug, request_url_name=slug)
        Tenant.objects.filter(pk=tenant.pk).update(
            linked_sheet_url=f"https://sheets.test/{slug}",
            checkin_code=slug[:12].upper(),
            recap_recipient_emails=f"recaps@{slug}.test",
            default_external_rmm=self.manager,
        )
        self.create_request_status(
            name="Pending", tenant=tenant, slug="pending", is_default=True
        )
        self.create_request_status(
            name="Approved", tenant=tenant, slug="approved", create_event=True
        )
        self.create_event_status(
            name="Pending", tenant=tenant, slug="pending", is_default=True
        )
        self.create_event_status(name="Approved", tenant=tenant, slug="approved")
        kind = em.ProductType.objects.create(
            tenant=tenant, name=f"{name} cans", created_by=self.system_user
        )
        return {
            "tenant": tenant,
            "requestTypeId": self.create_request_type(
                name=f"{name} sampling", tenant=tenant
            ),
            "retailerId": self.create_retailer(
                name=f"{name} store",
                address=f"1 {name} Road, Austin, TX 78701",
                store_contact=f"{name} contact",
                location=self.location,
                tenant=tenant,
            ),
            "distributorId": self.create_distributor(
                name=f"{name} distributor",
                email=f"orders@{slug}.test",
                location=self.location,
                tenant=tenant,
            ),
            "billingEntityId": em.BillingEntity.objects.create(
                name=f"{name} billing", tenant=tenant, created_by=self.system_user
            ),
            "productId": em.Product.objects.create(
                tenant=tenant,
                name=f"{name} lime",
                product_type=kind,
                created_by=self.system_user,
            ),
        }

    def _input(self, brand, **extra):
        return {
            **TYPED,
            "date": "2027-03-20T16:00:00+00:00",
            "startTime": "2027-03-20T16:00:00+00:00",
            "endTime": "2027-03-20T20:00:00+00:00",
            "coordinates": [0.0, 0.0],
            "timezoneId": str(self.timezone.id),
            "requestTypeId": str(brand["requestTypeId"].id),
            "details": [{"isTableNeeded": False}],
            "products": [],
            **extra,
        }

    async def _send(self, brand, *, form=None, query=PAGE_MUTATION, **extra):
        """(answer, mails sent) for one post of the form."""
        self.mails = []

        def keep(mailer, *args, **kwargs):
            envelope = mailer.envelope()
            self.mails.append((type(mailer).__name__, envelope, envelope.render_template()))

        with (
            patch.object(Mailer, "send", autospec=True, side_effect=keep),
            patch("events.mutations.append_torch_public_form_row"),
        ):
            result = await self._execute_mutation(
                query,
                {
                    "input": self._input(brand, **extra),
                    "requestUrlName": form or brand["tenant"].request_url_name,
                },
            )
        assert result.errors is None, result.errors
        return result.data["createRequestByUrl"]

    def _mail_to(self, address):
        return [
            (envelope, body)
            for _name, envelope, body in self.mails
            if address in envelope.to_emails
        ]

    # --- which brand -------------------------------------------------------

    @pytest.mark.asyncio
    async def test_the_form_name_picks_the_brand(self):
        answer = await self._send(
            self.alpha, tenantId=str(self.beta["tenant"].id)
        )
        assert answer["success"] is True, answer["message"]
        row: Any = await em.Request.objects.aget(uuid=answer["request"]["uuid"])
        assert row.tenant_id == self.alpha["tenant"].id

    @pytest.mark.asyncio
    async def test_an_unknown_form_name_is_refused(self):
        answer = await self._send(
            self.beta, form="no-such-form", tenantId=str(self.beta["tenant"].id)
        )
        assert answer["success"] is False
        assert answer["request"] is None
        assert await em.Request.objects.acount() == 0

    @pytest.mark.asyncio
    async def test_an_archived_brand_takes_no_requests(self):
        await Tenant.objects.filter(pk=self.alpha["tenant"].pk).aupdate(
            name="[ARCHIVED] Alpha Drinks"
        )
        answer = await self._send(self.alpha)
        assert answer["success"] is False
        assert "not taking requests" in answer["message"]
        assert await em.Request.objects.acount() == 0
        assert self.mails == []

    # --- rows the caller names --------------------------------------------

    @pytest.mark.asyncio
    async def test_the_brands_own_rows_are_saved(self):
        own = {
            key: str(self.alpha[key].id)
            for key in ("retailerId", "distributorId", "billingEntityId")
        }
        answer = await self._send(
            self.alpha,
            **own,
            locationId=str(self.location.id),
            products=[{"productId": str(self.alpha["productId"].id)}],
        )
        assert answer["success"] is True, answer["message"]
        row: Any = await em.Request.objects.aget(uuid=answer["request"]["uuid"])
        assert row.retailer_id == self.alpha["retailerId"].id
        assert row.distributor_id == self.alpha["distributorId"].id
        assert row.billing_entity_id == self.alpha["billingEntityId"].id
        assert row.location_id == self.location.id
        assert await row.request_product.acount() == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "key",
        ["requestTypeId", "retailerId", "distributorId", "billingEntityId", "productId"],
    )
    async def test_a_row_of_another_brand_reads_like_a_missing_one(self, key):
        def pick(row_id) -> dict[str, Any]:
            if key == "productId":
                return {"products": [{"productId": str(row_id)}]}
            return {key: str(row_id)}

        other = await self._send(self.alpha, **pick(self.beta[key].id))
        missing = await self._send(self.alpha, **pick(99999999))
        assert other["success"] is False
        assert other["message"].endswith("not found.")
        assert missing == other
        assert await em.Request.objects.acount() == 0
        assert self.mails == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["timezoneId", "locationId", "stateId"])
    async def test_a_missing_shared_row_is_refused(self, key):
        answer = await self._send(self.alpha, **{key: "99999999"})
        assert answer["success"] is False
        assert answer["message"].endswith("not found.")

    @pytest.mark.parametrize("owner", ["beta", None])
    def test_a_store_manager_must_be_the_brands(self, owner):
        manager: Any = em.RequestStoreManager.objects.create(
            name="Sam Store",
            phone="5125550111",
            tenant=self.beta["tenant"] if owner else None,
            created_by=self.system_user,
        )
        tenant = self.alpha["tenant"]
        when = "2027-03-20T16:00:00+00:00"
        params = {
            "name": "Shop",
            "address": "1 Road",
            "coordinates": [0.0, 0.0],
            "date": when,
            "start_time": when,
            "end_time": when,
            "request_type_id": self.alpha["requestTypeId"].id,
        }
        service = RequestWithDependenciesMutationService()
        typed: Any = SimpleNamespace(
            tenant_id=tenant.id, details=[], products=[], co_brands=None
        )
        service.input = typed
        service.tenant_id = tenant.id
        service.set_is_public(True)
        with pytest.raises(GraphQLError, match="different tenant"):
            service._save_sync({**params, "store_manager_id": manager.id})
        manager.refresh_from_db()
        assert manager.request_id is None

    @pytest.mark.asyncio
    async def test_a_multi_brand_request_keeps_its_sister_brand(self):
        group = await BrandGroup.objects.acreate(name="Sisters", slug="sisters")
        ids = [self.alpha["tenant"].id, self.beta["tenant"].id]
        await Tenant.objects.filter(pk__in=ids).aupdate(brand_group=group)
        answer = await self._send(
            self.alpha,
            coBrands=[
                {
                    "tenantId": str(self.beta["tenant"].id),
                    "productIds": [str(self.beta["productId"].id)],
                }
            ],
        )
        assert answer["success"] is True, answer["message"]
        assert await em.RequestCoBrand.objects.acount() == 1

    # --- what comes back ---------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("brand", "status"),
        [("alpha", "pending"), ("quick", "approved"), ("torch", "approved")],
    )
    async def test_the_page_gets_what_it_reads(self, brand, status):
        answer = await self._send(getattr(self, brand))
        assert answer["success"] is True, answer["message"]
        request = answer["request"]
        row: Any = await em.Request.objects.aget(uuid=request["uuid"])
        assert request["id"]
        assert request["name"] == row.name == TYPED["name"]
        assert request["address"] == TYPED["address"]
        assert request["status"] == {"slug": status}

    @pytest.mark.asyncio
    async def test_the_routed_name_comes_back_without_the_address(self):
        answer = await self._send(self.alpha)
        assert answer["request"]["rmmAsigned"] == {
            "firstName": "Robin",
            "lastName": "Routing",
            "email": "",
        }

    @pytest.mark.asyncio
    async def test_the_address_stands_in_for_a_blank_name(self):
        self.manager.first_name = self.manager.last_name = ""
        await self.manager.asave()
        answer = await self._send(self.alpha)
        assert answer["request"]["rmmAsigned"]["email"] == self.manager.email

    @pytest.mark.asyncio
    @pytest.mark.parametrize("brand", ["alpha", "quick", "torch"])
    async def test_the_rest_of_the_answer_is_empty(self, brand):
        rows = getattr(self, brand)
        answer = await self._send(
            rows,
            query=WIDE_MUTATION,
            retailerId=str(rows["retailerId"].id),
            distributorId=str(rows["distributorId"].id),
            billingEntityId=str(rows["billingEntityId"].id),
            locationId=str(self.location.id),
            products=[{"productId": str(rows["productId"].id)}],
        )
        assert answer["success"] is True, answer["message"]
        request = dict(answer["request"])
        assert request.pop("name") == TYPED["name"]
        assert request.pop("market") == "Austin, TX"  # read from the typed address
        filled = {key: value for key, value in request.items() if value}
        assert filled == {}

    # --- mail --------------------------------------------------------------

    @pytest.mark.asyncio
    @pytest.mark.parametrize("brand", ["alpha", "quick", "torch"])
    async def test_the_visitors_mail_holds_no_typed_text(self, brand):
        answer = await self._send(getattr(self, brand))
        assert answer["success"] is True, answer["message"]
        (envelope, body), = self._mail_to(TYPED["requestorEmail"])
        assert "Typed" not in body
        assert "Typed" not in envelope.subject
        assert not envelope.cc_emails
        assert getattr(self, brand)["tenant"].name in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize("brand", ["quick", "torch"])
    async def test_the_brands_own_copy_keeps_the_details(self, brand):
        await self._send(getattr(self, brand))
        team = [
            (envelope, body)
            for name, envelope, body in self.mails
            if name == "RequestorRequestApprovedMailer"
            and TYPED["requestorEmail"] not in envelope.to_emails
        ]
        (envelope, body), = team
        assert TYPED["name"] in body or TYPED["retailerName"] in body
        assert TYPED["notes"] in body
        assert TYPED["requestorEmail"] not in (envelope.cc_emails or [])

    @pytest.mark.asyncio
    async def test_the_visitors_mail_names_the_store_picked_from_the_list(self):
        store: Any = self.alpha["retailerId"]
        await self._send(self.alpha, retailerId=str(store.id))
        (_envelope, body), = self._mail_to(TYPED["requestorEmail"])
        assert store.name in body
        assert store.address in body
        assert "Typed" not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize("brand", ["alpha", "quick", "torch"])
    async def test_only_one_plain_address_is_written_to(self, brand):
        typed = "a@shop-mail.test, b@shop-mail.test"
        answer = await self._send(
            getattr(self, brand), requestorEmail=typed, clientEmail=typed
        )
        assert answer["success"] is True, answer["message"]
        for _name, envelope, _body in self.mails:
            everyone = [*envelope.to_emails, *(envelope.cc_emails or [])]
            assert not any("shop-mail" in address for address in everyone)

    # --- pace --------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_one_address_can_send_a_batch_and_no_more(self, settings):
        settings.ABUSE_PUBLIC_REQUEST_PER_10M = 3
        for _ in range(3):
            assert (await self._send(self.alpha))["success"] is True
        answer = await self._send(self.beta)
        assert answer["success"] is False
        assert "wait a few minutes" in answer["message"]
        assert await em.Request.objects.acount() == 3

    def test_the_stock_limits_fit_a_shared_office(self):
        from utils.abuse.policy import limits

        assert limits().public_request_per_10m >= 60
        assert limits().public_request_per_hour >= 200
