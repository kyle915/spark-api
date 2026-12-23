"""GraphQL tests for R12 Dedicated Flavor / SKU Launch Scorecard (+ R10 Territory)."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import uuid

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.utils import timezone

from ambassadors.models import AmbassadorEvent
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from events.retailer_aliases import alias_key
from recaps import models as recap_models
from recaps.sku_scorecard import _scrub_quote
from tenants.models import TenantedUser
from utils.ai_text import AiUnavailable


SKU_SCORECARD_QUERY = """
query TenantSkuScorecard(
  $tenantId: ID!
  $startDate: String
  $endDate: String
  $states: [String!]
  $chains: [String!]
  $productIds: [ID!]
  $limit: Int
) {
  tenantSkuScorecard(
    tenantId: $tenantId
    startDate: $startDate
    endDate: $endDate
    states: $states
    chains: $chains
    productIds: $productIds
    limit: $limit
  ) {
    totalSkus
    totalDemos
    totalSamples
    totalUnitsSold
    unattributedUnitsSold
    retailers {
      retailerName
      demosCount
      samplesCount
      unitsSold
      unitsPerDemo
      conversionPct
    }
    startDate
    endDate
    items {
      productId
      productName
      category
      imageUrl
      demosCount
      samplesCount
      unitsSold
      unitsPerDemo
      conversionPct
      firstTimePct firstTimeBase
      themesSource
      topRetailers {
        retailerName
        demosCount
        samplesCount
        unitsSold
        unitsPerDemo
        conversionPct
      }
      feedbackThemes {
        category
        label
        sentiment
        mentionCount
        quote
      }
      sampleQuotes {
        text
        retailerName
        state
        eventDate
      }
    }
  }
}
"""


def _completion(payload: dict) -> dict:
    return {"choices": [{"message": {"content": json.dumps(payload)}}]}


@pytest.mark.django_db(transaction=True)
class TestTenantSkuScorecard(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        cache.clear()
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        settings.OPENAI_API_KEY = ""
        settings.OPENAI_MODEL_SMALL = "gpt-6-luna"
        settings.OPENAI_MODEL = "gpt-6-luna"

        self.schema = schema_clients
        self.endpoint = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        uid = str(uuid.uuid4())[:8]

        self.tenant = self.create_tenant(
            name="Scorecard Beverage", slug=f"scorecard-{uid}"
        )
        self.other_tenant = self.create_tenant(
            name="Other Brand", slug=f"other-scorecard-{uid}"
        )
        self.location = self.create_location(
            name="ATX", code="ATX", zip_code="78701", tenant=self.tenant
        )
        self.tx_state, _ = event_models.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.sys}
        )
        self.fl_state, _ = event_models.State.objects.get_or_create(
            code="FL", defaults={"name": "Florida", "created_by": self.sys}
        )

        self.client_row = self.create_client(
            name="Client", email=f"c-{uid}@example.com", tenant=self.tenant
        )
        self.distributor = self.create_distributor(
            name="Distro",
            email=f"d-{uid}@example.com",
            location=self.location,
            tenant=self.tenant,
        )
        self.status = self.create_request_status(
            name="Scheduled", tenant=self.tenant, create_event=True
        )
        self.retail_type = self.create_request_type("Retail Sampling", self.tenant)
        self.event_type = event_models.EventType.objects.create(
            name="Retail Sampling",
            slug=f"retail-sampling-{uid}",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Retail Template",
            event_type=self.event_type,
            tenant=self.tenant,
            product_samples=True,
            created_by=self.sys,
        )
        self.section = recap_models.RecapSection.objects.create(
            name="Summary", tenant=self.tenant, created_by=self.sys
        )
        self.text_field_type, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
            name="text", defaults={"created_by": self.sys}
        )
        self.num_field_type, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
            name="number", defaults={"created_by": self.sys}
        )

        # Fields for custom recaps
        self.f_sold_tropical = recap_models.CustomField.objects.create(
            name="Units sold: Tropical Punch",
            custom_recap_template=self.template,
            custom_field_type=self.num_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.f_sold_lime = recap_models.CustomField.objects.create(
            name="Units sold: Classic Lime",
            custom_recap_template=self.template,
            custom_field_type=self.num_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.f_sold_total = recap_models.CustomField.objects.create(
            name="Total cans sold",
            custom_recap_template=self.template,
            custom_field_type=self.num_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.f_sampled = recap_models.CustomField.objects.create(
            name="Consumers sampled",
            custom_recap_template=self.template,
            custom_field_type=self.num_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.f_first_time = recap_models.CustomField.objects.create(
            name="First time consumers",
            custom_recap_template=self.template,
            custom_field_type=self.num_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.f_feedback = recap_models.CustomField.objects.create(
            name="Consumer feedback & quotes",
            custom_recap_template=self.template,
            custom_field_type=self.text_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        # Plain Notes and BA Name must NEVER be read as consumer quotes.
        self.f_plain_notes = recap_models.CustomField.objects.create(
            name="Notes",
            custom_recap_template=self.template,
            custom_field_type=self.text_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )
        self.f_ba_name = recap_models.CustomField.objects.create(
            name="BA Name",
            custom_recap_template=self.template,
            custom_field_type=self.text_field_type,
            recap_section=self.section,
            created_by=self.sys,
        )

        # Catalog SKUs
        self.ptype = event_models.ProductType.objects.create(
            name="12oz Can", tenant=self.tenant, created_by=self.sys
        )
        self.tropical = event_models.Product.objects.create(
            name="Tropical Punch",
            image="products/tropical.png",
            product_type=self.ptype,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.lime = event_models.Product.objects.create(
            name="Classic Lime",
            image="products/lime.png",
            product_type=self.ptype,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.mango = event_models.Product.objects.create(
            name="Mango Chill",
            product_type=self.ptype,
            tenant=self.tenant,
            created_by=self.sys,
        )

        # Users
        self.client_user = self.create_user(
            username=f"sc-client-{uid}@brand.com",
            email=f"sc-client-{uid}@brand.com",
            role=self.roles["client"],
            password="password123",
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.other_client = self.create_user(
            username=f"sc-other-{uid}@other.com",
            email=f"sc-other-{uid}@other.com",
            role=self.roles["client"],
            password="password123",
        )
        self.create_tenanted_user(self.other_client, self.other_tenant)

        self.inactive_client = self.create_user(
            username=f"sc-inactive-{uid}@brand.com",
            email=f"sc-inactive-{uid}@brand.com",
            role=self.roles["client"],
            password="password123",
        )
        TenantedUser.objects.create(
            user=self.inactive_client, tenant=self.tenant, is_active=False
        )

        self.admin_user = self.create_user(
            username=f"sc-admin-{uid}@igniteproductions.co",
            email=f"sc-admin-{uid}@igniteproductions.co",
            role=self.roles["spark_admin"],
            password="password123",
        )

        self.ba_user = self.create_user(
            username=f"sc-ba-{uid}@example.com",
            email=f"sc-ba-{uid}@example.com",
            first_name="Jordan",
            last_name="Rivera",
            role=self.roles["ambassador"],
            password="password123",
        )
        self.ba = self.create_ambassador(self.ba_user, phone="512-555-0199")

        self.booked_ba_user = self.create_user(
            username=f"sc-booked-{uid}@example.com",
            email=f"sc-booked-{uid}@example.com",
            first_name="Taylor",
            last_name="Brooks",
            role=self.roles["ambassador"],
            password="password123",
        )
        self.booked_ba = self.create_ambassador(self.booked_ba_user, phone="512-555-0188")

        self.today = timezone.localdate()
        self.start = (self.today - timedelta(days=29)).isoformat()
        self.end = self.today.isoformat()

    def _retailer(self, name: str):
        return self.create_retailer(
            name=name,
            address="100 Main St",
            store_contact="mgr",
            location=self.location,
            tenant=self.tenant,
        )

    def _make_event_and_custom_recap(
        self,
        *,
        retailer,
        state,
        day_offset: int = 0,
        approved: bool = True,
        archived: bool = False,
        exclude_from_aggregates: bool = False,
        exclude_from_dashboard: bool = False,
        deleted_request: bool = False,
        ambassador=None,
        external_ba_name: str | None = None,
    ):
        day = self.today - timedelta(days=day_offset)
        when = timezone.make_aware(datetime(day.year, day.month, day.day, 12, 0))
        req = self.create_request(
            name=f"req-{retailer.name}-{day_offset}",
            date=when,
            address=f"100 Main St, Austin, {state.code}",
            client=self.client_row,
            distributor=self.distributor,
            retailer=retailer,
            request_type=self.retail_type,
            tenant=self.tenant,
            status=self.status,
            state=state,
        )
        event = req.event_set.first() or self.create_event(
            name=f"ev-{retailer.name}", tenant=self.tenant
        )
        event_models.Event.objects.filter(id=event.id).update(
            date=when,
            state=state,
            retailer=retailer,
            request=req,
            exclude_from_dashboard=exclude_from_dashboard,
        )
        if deleted_request:
            event_models.Request.objects.filter(id=req.id).update(
                deleted_at=timezone.now()
            )
        recap = recap_models.CustomRecap.objects.create(
            name=f"recap-{retailer.name}-{day_offset}",
            approved=approved,
            archived_at=timezone.now() if archived else None,
            exclude_from_aggregates=exclude_from_aggregates,
            event=event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            retailer=retailer,
            state=state,
            ambassador=ambassador,
            external_ba_name=external_ba_name,
            total_engagements=0,
            created_by=self.sys,
        )
        return event, recap

    def _add_cfv(self, recap, field, value: str):
        return recap_models.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=field,
            value=value,
            created_by=self.sys,
        )

    @pytest.mark.asyncio
    async def test_sku_metrics_non_splitting_retailers_aliases_and_visibility_gates(self):
        def _seed():
            heb_101 = self._retailer("HEB #101")
            h_e_b_202 = self._retailer("H-E-B #202")
            wf = self._retailer("Whole Foods")
            sprouts = self._retailer("Sprouts")
            target = self._retailer("Target")
            publix = self._retailer("Publix")
            kroger = self._retailer("Kroger")

            event_models.RetailerAlias.objects.create(
                tenant=self.tenant,
                alias_key=alias_key("H-E-B"),
                alias_name="H-E-B",
                canonical_name="HEB",
                status=event_models.RetailerAlias.STATUS_ACCEPTED,
            )

            # 1) Multi-SKU custom recap WITH explicit per-SKU sold lines at HEB #101 (TX)
            _e1, r1 = self._make_event_and_custom_recap(
                retailer=heb_101, state=self.tx_state, day_offset=1
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r1, product=self.tropical, quantity=50, created_by=self.sys
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r1, product=self.lime, quantity=30, created_by=self.sys
            )
            self._add_cfv(r1, self.f_sold_tropical, "20")
            self._add_cfv(r1, self.f_sold_lime, "6")
            self._add_cfv(r1, self.f_sampled, "80")
            self._add_cfv(r1, self.f_first_time, "40")
            self._add_cfv(
                r1,
                self.f_feedback,
                "Tropical Punch has a crisp refreshing taste and great price at $3.49!",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Classic Lime can packaging looks cool and I will buy it again.",
            )

            # 2) Multi-SKU custom recap WITHOUT per-SKU sold lines (only aggregate total) ->
            # MUST NOT split aggregate total across SKUs!
            _e2, r2 = self._make_event_and_custom_recap(
                retailer=h_e_b_202, state=self.tx_state, day_offset=2
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r2, product=self.tropical, quantity=20, created_by=self.sys
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r2, product=self.lime, quantity=20, created_by=self.sys
            )
            self._add_cfv(r2, self.f_sold_total, "10")

            # 3) Legacy Recap single-SKU fallback for Tropical Punch at Whole Foods (TX)
            e3, _r3_placeholder = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=3, approved=False
            )
            legacy_event = self.create_event(
                name="Legacy WF", tenant=self.tenant, date=timezone.now(), state=self.tx_state, retailer=wf
            )
            legacy_recap = recap_models.Recap.objects.create(
                name="legacy-wf",
                approved=True,
                event=legacy_event,
                retailer=wf,
                state=self.tx_state,
                products_sold=10,
                total_engagements=20,
                created_by=self.sys,
            )
            recap_models.ProductSamples.objects.create(
                recap=legacy_recap, product=self.tropical, quantity=30, created_by=self.sys
            )
            recap_models.ConsumerEngagements.objects.create(
                recap=legacy_recap, total_consumer=30, first_time_consumers=15, created_by=self.sys
            )
            recap_models.ConsumerFeedback.objects.create(
                recap=legacy_recap,
                quotes="Tropical Punch flavor is smooth and not too sweet.",
                created_by=self.sys,
            )

            # 4) Extra retailers for Tropical Punch to verify Top-5 cap (Sprouts, Target, Publix, Kroger)
            for idx, (ret, st, qty, sold) in enumerate(
                [
                    (sprouts, self.fl_state, 10, 4),
                    (target, self.fl_state, 10, 3),
                    (publix, self.fl_state, 10, 2),
                    (kroger, self.fl_state, 10, 1),
                ],
                start=4,
            ):
                _ex, rx = self._make_event_and_custom_recap(
                    retailer=ret, state=st, day_offset=idx
                )
                recap_models.CustomRecapProductSample.objects.create(
                    custom_recap=rx, product=self.tropical, quantity=qty, created_by=self.sys
                )
                self._add_cfv(rx, self.f_sold_tropical, str(sold))

            # 5) Excluded recaps (MUST NEVER COUNT): unapproved, archived, exclude_from_aggregates,
            # exclude_from_dashboard, soft-deleted request, out-of-window.
            for bad_kwargs in (
                {"approved": False},
                {"archived": True},
                {"exclude_from_aggregates": True},
                {"exclude_from_dashboard": True},
                {"deleted_request": True},
                {"day_offset": 60},
            ):
                _eb, rb = self._make_event_and_custom_recap(
                    retailer=wf, state=self.tx_state, **bad_kwargs
                )
                recap_models.CustomRecapProductSample.objects.create(
                    custom_recap=rb, product=self.tropical, quantity=999, created_by=self.sys
                )
                self._add_cfv(rb, self.f_sold_tropical, "999")

        await sync_to_async(_seed)()

        # Full query
        res = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        sc = res.data["tenantSkuScorecard"]
        assert sc["totalSkus"] == 2
        assert sc["totalSamples"] == 190  # Tropical: 50+20+30+40=140, Lime: 30+20=50
        assert sc["totalUnitsSold"] == 46  # Tropical: 20+0+10+10=40, Lime: 6+0=6
        assert sc["unattributedUnitsSold"] == 10  # r2 multi-SKU recap logged 10 total sold without per-SKU split

        trop = sc["items"][0]
        assert trop["productName"] == "Tropical Punch"
        assert trop["category"] == "12oz Can"
        assert "tropical.png" in trop["imageUrl"]
        assert trop["demosCount"] == 7
        assert trop["samplesCount"] == 140
        assert trop["unitsSold"] == 40
        assert trop["unitsPerDemo"] == 5.7
        assert trop["conversionPct"] == 32.1  # (40 + 5 weighted from r2) / 140 * 100
        # r1 poured two products and has one answer for both (40 of 80 new to
        # the brand), so neither product gets a share, nor does one poured alone.
        assert [i["firstTimePct"] for i in sc["items"]] == [None, None]
        assert [i["firstTimeBase"] for i in sc["items"]] == [0, 0]
        assert trop["themesSource"] == "deterministic"
        assert len(trop["topRetailers"]) == 5
        # HEB #101 + H-E-B #202 fold into "HEB"
        assert trop["topRetailers"][0]["retailerName"] == "HEB"
        assert trop["topRetailers"][0]["demosCount"] == 2
        assert trop["topRetailers"][0]["samplesCount"] == 70
        assert trop["topRetailers"][0]["unitsSold"] == 20
        assert trop["topRetailers"][1]["retailerName"] == "Whole Foods Market"
        assert trop["topRetailers"][1]["unitsSold"] == 10

        from recaps.data_portability import _dataset_skus

        headers, rows = await sync_to_async(_dataset_skus)(
            self.tenant, start=None, end=None, states=None, chains=None
        )
        assert not [h for h in headers if "First" in h]
        assert rows and {len(row) for row in rows} == {len(headers)}

        lime = sc["items"][1]
        assert lime["productName"] == "Classic Lime"
        assert lime["samplesCount"] == 50
        assert lime["unitsSold"] == 6
        assert lime["conversionPct"] == 22.0  # (6 + 5 weighted from r2) / 50 * 100

        # Window-level retailers capture combined-total multi-SKU sales (HEB: 26 + 10 = 36).
        ret_by_name = {r["retailerName"]: r for r in sc["retailers"]}
        assert ret_by_name["HEB"]["unitsSold"] == 36
        assert ret_by_name["HEB"]["demosCount"] == 2
        assert ret_by_name["HEB"]["conversionPct"] == 30.0  # 36 / (80 + 40) * 100

        # R10 Territory filter: states=["TX"] and chains=["Whole Foods"]
        tx_wf = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {
                "tenantId": str(self.tenant.id),
                "startDate": self.start,
                "endDate": self.end,
                "states": ["tx"],
                "chains": ["Whole Foods"],
            },
            self.client_user,
            self.endpoint,
        )
        assert tx_wf.errors is None, tx_wf.errors
        tx_data = tx_wf.data["tenantSkuScorecard"]
        assert tx_data["totalSkus"] == 1
        assert tx_data["totalSamples"] == 30
        assert tx_data["totalUnitsSold"] == 10
        assert tx_data["items"][0]["topRetailers"][0]["retailerName"] == "Whole Foods Market"

        # productIds filter
        only_lime = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {
                "tenantId": str(self.tenant.id),
                "startDate": self.start,
                "endDate": self.end,
                "productIds": [str(self.lime.id)],
            },
            self.client_user,
            self.endpoint,
        )
        assert only_lime.errors is None, only_lime.errors
        assert only_lime.data["tenantSkuScorecard"]["totalSkus"] == 1
        assert only_lime.data["tenantSkuScorecard"]["items"][0]["productName"] == "Classic Lime"

    @pytest.mark.asyncio
    async def test_authorization_and_tenant_isolation(self):
        unauth = await self._execute_mutation(
            SKU_SCORECARD_QUERY, {"tenantId": str(self.tenant.id)}, self.endpoint
        )
        assert unauth.errors

        amb = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.ba_user,
            self.endpoint,
        )
        assert amb.errors

        foreign = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.other_client,
            self.endpoint,
        )
        assert foreign.errors

        inactive = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.inactive_client,
            self.endpoint,
        )
        assert inactive.errors

        admin_res = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.admin_user,
            self.endpoint,
        )
        assert admin_res.errors is None, admin_res.errors

    @pytest.mark.asyncio
    async def test_ai_small_model_cache_fallback_and_zero_pii_quotes(self, monkeypatch, settings):
        def _seed_pii_and_comments():
            heb = self._retailer("HEB")
            ev, r1 = self._make_event_and_custom_recap(
                retailer=heb,
                state=self.tx_state,
                day_offset=1,
                ambassador=self.ba,
                external_ba_name="Casey External",
            )
            AmbassadorEvent.objects.create(
                event=ev,
                ambassador=self.booked_ba,
                tenant=self.tenant,
                is_approved=True,
                created_by=self.sys,
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r1, product=self.tropical, quantity=40, created_by=self.sys
            )
            # 3 clean shopper comments for AI grouping (including period-terminated BA sign-offs)
            self._add_cfv(
                r1,
                self.f_feedback,
                "Tropical Punch tastes super refreshing and crisp! - Jordan",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Tropical Punch was a huge hit with shoppers — Jordan.",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Good Tropical Punch demo - Taylor.",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Shoppers loved the bright Tropical Punch can design on the shelf.",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Great price for Tropical Punch at $3.49, would buy again.",
            )
            # PII / internal comments that MUST be scrubbed or dropped
            self._add_cfv(
                r1,
                self.f_feedback,
                "Jordan Rivera and Taylor Brooks said email me at ba@example.com or 512-555-0199.",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Drop off at 450 Oak Avenue Suite 200, pay via Venmo @jordanba $25/hr.",
            )
            self._add_cfv(
                r1,
                self.f_feedback,
                "Casey External handled the shift.",
            )
            # Plain Notes and BA Name fields must never appear
            self._add_cfv(r1, self.f_plain_notes, "SECRET-PLAIN-NOTES-DO-NOT-SHOW")
            self._add_cfv(r1, self.f_ba_name, "Jordan Rivera")

        await sync_to_async(_seed_pii_and_comments)()

        settings.OPENAI_API_KEY = "test-key"
        calls = []

        def fake_post(url, payload, headers, timeout):
            calls.append(payload)
            return _completion(
                {
                    "themes": [
                        {
                            "category": "taste",
                            "label": "Refreshing tropical flavor",
                            "sentiment": "positive",
                            "comments": [1, 3],
                            "quote": 1,
                        },
                        {
                            "category": "packaging",
                            "label": "Eye-catching can design",
                            "sentiment": "positive",
                            "comments": [2],
                            "quote": 2,
                        },
                    ]
                }
            )

        monkeypatch.setattr("utils.ai_text._post_json", fake_post)

        # First call invokes OPENAI_MODEL_SMALL
        res1 = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res1.errors is None, res1.errors
        assert len(calls) == 1
        assert calls[0]["model"] == "gpt-6-luna"

        outbound_prompt = json.dumps(calls[0])
        for forbidden in (
            "ba@example.com",
            "512-555-0199",
            "450 Oak Avenue",
            "Venmo",
            "@jordanba",
            "$25/hr",
            "SECRET-PLAIN-NOTES-DO-NOT-SHOW",
            "Jordan",
            "Taylor",
            "Casey",
        ):
            assert forbidden not in outbound_prompt

        item = res1.data["tenantSkuScorecard"]["items"][0]
        assert item["themesSource"] == "ai"
        assert item["feedbackThemes"][0]["mentionCount"] == 2
        assert item["feedbackThemes"][0]["category"] == "taste"
        assert "Jordan" not in (item["feedbackThemes"][0]["quote"] or "")

        # Verify zero PII in sampleQuotes and trailing "- Jordan" / "— Jordan." / "- Taylor." stripped
        quotes_text = "\n".join(q["text"] for q in item["sampleQuotes"])
        assert "Tropical Punch tastes super refreshing and crisp!" in quotes_text
        assert "Tropical Punch was a huge hit with shoppers" in quotes_text
        assert "Good Tropical Punch demo" in quotes_text
        for forbidden in (
            "Jordan",
            "Taylor",
            "Casey",
            "ba@example.com",
            "512-555-0199",
            "450 Oak Avenue",
            "Venmo",
            "@jordanba",
            "[removed]",
            "SECRET-PLAIN-NOTES-DO-NOT-SHOW",
        ):
            assert forbidden not in quotes_text

        # Second identical call hits Django cache (zero additional OpenAI calls)
        res2 = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res2.errors is None, res2.errors
        assert len(calls) == 1
        assert res2.data["tenantSkuScorecard"]["items"][0]["themesSource"] == "ai"

        # When cache cleared and AI raises AiUnavailable, deterministic fallback activates cleanly
        cache.clear()

        def fail_post(url, payload, headers, timeout):
            raise AiUnavailable("timeout")

        monkeypatch.setattr("utils.ai_text._post_json", fail_post)
        res3 = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res3.errors is None, res3.errors
        item3 = res3.data["tenantSkuScorecard"]["items"][0]
        assert item3["themesSource"] == "deterministic"
        assert {t["category"] for t in item3["feedbackThemes"]} >= {"taste", "price", "packaging"}

    def test_scrub_quote_period_signoffs_and_single_letter_guard(self):
        assert (
            _scrub_quote("Great event — Jordan.", ["Jordan Rivera"], {"jordan", "rivera"})
            == "Great event"
        )
        assert (
            _scrub_quote("Good demo - Sarah.", ["Sarah Jenkins"], {"sarah", "jenkins"})
            == "Good demo"
        )
        assert (
            _scrub_quote("Nice — O’Connor.", ["Sean O'Connor"], {"sean", "o'connor"})
            == "Nice"
        )
        assert (
            _scrub_quote("Great event — Jordan?", ["Jordan Rivera"], {"jordan", "rivera"})
            == "Great event"
        )
        assert (
            _scrub_quote("Great event — Jordan R.", ["Jordan Rivera"], {"jordan", "rivera"})
            == "Great event"
        )
        assert (
            _scrub_quote("Great event — Jordan, BA.", ["Jordan Rivera"], {"jordan", "rivera"})
            == "Great event"
        )
        assert (
            _scrub_quote("Great event — Jordan (BA)", ["Jordan Rivera"], {"jordan", "rivera"})
            == "Great event"
        )
        assert (
            _scrub_quote("Awesome! — J.", ["Jordan Rivera"], {"j", "jordan", "rivera"})
            == "Awesome! — J."
        )
        assert (
            _scrub_quote("Awesome! — J. R.", ["Jordan Rivera"], {"j", "jordan", "rivera"})
            == "Awesome! — J. R."
        )

    @pytest.mark.asyncio
    async def test_chains_filter_expands_accepted_retailer_aliases(self):
        def _seed():
            heb = self._retailer("HEB #101")
            h_e_b = self._retailer("H-E-B")
            wf = self._retailer("Whole Foods")
            event_models.RetailerAlias.objects.create(
                tenant=self.tenant,
                alias_key=alias_key("H-E-B"),
                alias_name="H-E-B",
                canonical_name="HEB",
                status=event_models.RetailerAlias.STATUS_ACCEPTED,
            )
            for idx, (ret, qty, sold) in enumerate([(heb, 20, 5), (h_e_b, 30, 7), (wf, 50, 11)], start=1):
                _ev, rec = self._make_event_and_custom_recap(
                    retailer=ret, state=self.tx_state, day_offset=idx
                )
                recap_models.CustomRecapProductSample.objects.create(
                    custom_recap=rec, product=self.tropical, quantity=qty, created_by=self.sys
                )
                self._add_cfv(rec, self.f_sold_tropical, str(sold))

        await sync_to_async(_seed)()

        by_canonical = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {
                "tenantId": str(self.tenant.id),
                "startDate": self.start,
                "endDate": self.end,
                "chains": ["HEB"],
            },
            self.client_user,
            self.endpoint,
        )
        assert by_canonical.errors is None, by_canonical.errors
        sc = by_canonical.data["tenantSkuScorecard"]
        assert sc["totalDemos"] == 2
        assert sc["totalSamples"] == 50
        assert sc["totalUnitsSold"] == 12
        assert sc["items"][0]["topRetailers"][0]["retailerName"] == "HEB"
        assert sc["items"][0]["topRetailers"][0]["demosCount"] == 2

        by_alias = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {
                "tenantId": str(self.tenant.id),
                "startDate": self.start,
                "endDate": self.end,
                "chains": ["H-E-B"],
            },
            self.client_user,
            self.endpoint,
        )
        assert by_alias.errors is None, by_alias.errors
        sc2 = by_alias.data["tenantSkuScorecard"]
        assert sc2["totalDemos"] == 2
        assert sc2["totalSamples"] == 50
        assert sc2["totalUnitsSold"] == 12

    @pytest.mark.asyncio
    async def test_excludes_nonactive_placeholder_skus_and_prevents_over_100pct_conversion(self):
        def _seed():
            wf = self._retailer("Whole Foods")
            nonactive = event_models.Product.objects.create(
                name="Nonactive",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )
            # Recap on Nonactive tombstone SKU -> must be excluded from scorecard.
            _e_dead, r_dead = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=1
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r_dead, product=nonactive, quantity=3, created_by=self.sys
            )
            self._add_cfv(r_dead, self.f_sold_total, "25")

            # Single-SKU recap on Tropical Punch where BA entered 3 shelf cans in
            # ProductSamples, 60 consumers sampled, and 15 units sold -> 15/60 = 25.0%.
            _e_real, r_real = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=2
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r_real, product=self.tropical, quantity=3, created_by=self.sys
            )
            self._add_cfv(r_real, self.f_sampled, "60")
            self._add_cfv(r_real, self.f_sold_total, "15")

            # Single-SKU recap on Classic Lime with 2 shelf cans, 0 consumer base,
            # and 5 units sold -> conversionPct must be None (never >100%).
            _e_over, r_over = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=3
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r_over, product=self.lime, quantity=2, created_by=self.sys
            )
            self._add_cfv(r_over, self.f_sold_total, "5")

        await sync_to_async(_seed)()

        res = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        sc = res.data["tenantSkuScorecard"]
        names = [item["productName"] for item in sc["items"]]
        assert "Nonactive" not in names
        assert set(names) == {"Tropical Punch", "Classic Lime"}

        by_name = {item["productName"]: item for item in sc["items"]}
        assert by_name["Tropical Punch"]["conversionPct"] == 25.0
        assert by_name["Classic Lime"]["conversionPct"] is None

    @pytest.mark.asyncio
    async def test_smart_cases_shouting_skus_and_cleans_generic_or_lowercase_retailers(self):
        def _seed():
            self.tenant.name = "Torch THC"
            self.tenant.save(update_fields=["name"])

            shouting = event_models.Product.objects.create(
                name="TORCH STRAWBERRY LEMONADE 10G",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )
            shouting_pack = event_models.Product.objects.create(
                name="TORCH WATERMELON 10MG 4-PACK",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )

            r_junk = self._retailer("Liquors")
            r_lower = self._retailer("lol liquor")
            r_ofallon = self._retailer("Total Ofallon")

            _e1, rec1 = self._make_event_and_custom_recap(
                retailer=r_junk, state=self.tx_state, day_offset=1
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=rec1, product=shouting, quantity=20, created_by=self.sys
            )
            self._add_cfv(rec1, self.f_sold_total, "4")

            _e2, rec2 = self._make_event_and_custom_recap(
                retailer=r_lower, state=self.tx_state, day_offset=2
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=rec2, product=shouting_pack, quantity=30, created_by=self.sys
            )
            self._add_cfv(rec2, self.f_sold_total, "6")

            _e3, rec3 = self._make_event_and_custom_recap(
                retailer=r_ofallon, state=self.tx_state, day_offset=3
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=rec3, product=self.tropical, quantity=25, created_by=self.sys
            )
            self._add_cfv(rec3, self.f_sold_total, "5")

        await sync_to_async(_seed)()

        res = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        items = {i["productName"]: i for i in res.data["tenantSkuScorecard"]["items"]}
        assert "Strawberry Lemonade 10g" in items
        assert "Watermelon 10mg 4-Pack" in items
        # Generic bare category "Liquors" is excluded from topRetailers
        assert items["Strawberry Lemonade 10g"]["topRetailers"] == []
        # Lowercase "lol liquor" is smart-cased
        assert items["Watermelon 10mg 4-Pack"]["topRetailers"][0]["retailerName"] == "Lol Liquor"
        # "Total Ofallon" canonicalizes to "Total Wine & More"
        assert items["Tropical Punch"]["topRetailers"][0]["retailerName"] == "Total Wine & More"

    @pytest.mark.asyncio
    async def test_persists_ai_themes_in_postgres_across_cold_containers(
        self, settings, monkeypatch
    ):
        def _seed_comments():
            wf = self._retailer("Whole Foods")
            _ev, rec = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=1
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=rec, product=self.tropical, quantity=40, created_by=self.sys
            )
            self._add_cfv(rec, self.f_sold_tropical, "12")
            for quote in (
                "Tropical Punch flavor is crisp and super refreshing!",
                "Loved the Tropical Punch can artwork on shelf.",
                "Great value on Tropical Punch 4-pack, bought two.",
            ):
                self._add_cfv(rec, self.f_feedback, quote)

        await sync_to_async(_seed_comments)()

        settings.OPENAI_API_KEY = "test-key"
        settings.SKU_SCORECARD_PERSIST_AI_THEMES = True
        calls: list[dict] = []

        def fake_post(url, payload, headers, timeout):
            calls.append(payload)
            return _completion(
                {
                    "themes": [
                        {
                            "category": "taste",
                            "label": "Crisp tropical flavor",
                            "sentiment": "positive",
                            "comments": [1, 2],
                            "quote": 1,
                        },
                        {
                            "category": "appeal",
                            "label": "Strong repeat purchase",
                            "sentiment": "positive",
                            "comments": [3],
                            "quote": 3,
                        },
                    ]
                }
            )

        monkeypatch.setattr("utils.ai_text._post_json", fake_post)

        res1 = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res1.errors is None, res1.errors
        assert len(calls) == 1
        assert calls[0]["model"] == "gpt-6-luna"
        assert calls[0]["reasoning_effort"] == "low"
        assert res1.data["tenantSkuScorecard"]["items"][0]["themesSource"] == "ai"

        # Simulate a brand-new Cloud Run container instance with an empty LocMemCache.
        cache.clear()

        res2 = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {"tenantId": str(self.tenant.id), "startDate": self.start, "endDate": self.end},
            self.client_user,
            self.endpoint,
        )
        assert res2.errors is None, res2.errors
        assert len(calls) == 1  # Zero additional OpenAI calls on cold container!
        item2 = res2.data["tenantSkuScorecard"]["items"][0]
        assert item2["themesSource"] == "ai"
        assert item2["feedbackThemes"][0]["label"] == "Crisp tropical flavor"

    @pytest.mark.asyncio
    async def test_multi_shape_and_confirmed_per_sku_sold_matching_and_ambiguity(self):
        """Real template shapes (brand/size-stripped, suffix/dash, confirmed metric_mapping)
        attribute cleanly while ambiguous variants stay in unattributedUnitsSold."""
        from recaps import metric_mapping

        def _seed():
            wf = self._retailer("Whole Foods")
            peach = event_models.Product.objects.create(
                name="Scorecard Beverage Peach 12oz",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )
            cherry_10 = event_models.Product.objects.create(
                name="Scorecard Beverage Black Cherry 10mg 12oz",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )
            cherry_25 = event_models.Product.objects.create(
                name="Scorecard Beverage Black Cherry 25mg 12oz",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )

            f_peach_dash = recap_models.CustomField.objects.create(
                name="Cans sold - Peach",
                custom_recap_template=self.template,
                custom_field_type=self.num_field_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            f_trop_suffix = recap_models.CustomField.objects.create(
                name="Tropical Punch cans sold",
                custom_recap_template=self.template,
                custom_field_type=self.num_field_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            f_cherry_ambig = recap_models.CustomField.objects.create(
                name="Cans sold: Black Cherry",
                custom_recap_template=self.template,
                custom_field_type=self.num_field_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            f_cherry_25 = recap_models.CustomField.objects.create(
                name="Cans sold: Black Cherry 25mg",
                custom_recap_template=self.template,
                custom_field_type=self.num_field_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            f_mango_confirmed = recap_models.CustomField.objects.create(
                name="Mango Chill Retail Movement",
                custom_recap_template=self.template,
                custom_field_type=self.num_field_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            recap_models.RecapFieldMetricMapping.objects.create(
                custom_field=f_mango_confirmed,
                metric=metric_mapping.UNITS_SOLD_SINGLE,
                confirmed_by=self.sys,
                confirmed_at=timezone.now(),
            )

            _ev1, rec1 = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=1
            )
            for prod, qty in (
                (peach, 30),
                (self.tropical, 25),
                (cherry_10, 15),
                (cherry_25, 15),
                (self.mango, 20),
            ):
                recap_models.CustomRecapProductSample.objects.create(
                    custom_recap=rec1, product=prod, quantity=qty, created_by=self.sys
                )
            self._add_cfv(rec1, f_peach_dash, "9")
            self._add_cfv(rec1, f_trop_suffix, "7")
            self._add_cfv(rec1, f_cherry_25, "4")
            self._add_cfv(rec1, f_cherry_ambig, "6")
            self._add_cfv(rec1, f_mango_confirmed, "5")

            # Also verify a multi-SKU demo with ONLY a combined total goes to unattributedUnitsSold.
            _ev2, rec2 = self._make_event_and_custom_recap(
                retailer=wf, state=self.tx_state, day_offset=2
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=rec2, product=peach, quantity=20, created_by=self.sys
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=rec2, product=self.mango, quantity=20, created_by=self.sys
            )
            self._add_cfv(rec2, self.f_sold_total, "11")

            return peach.id, cherry_10.id, cherry_25.id

        peach_id, cherry_10_id, cherry_25_id = await sync_to_async(_seed)()

        res = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {
                "tenantId": str(self.tenant.id),
                "startDate": self.start,
                "endDate": self.end,
                "limit": 200,
            },
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        sc = res.data["tenantSkuScorecard"]
        by_id = {int(i["productId"]): i for i in sc["items"]}

        assert by_id[peach_id]["unitsSold"] == 9
        assert by_id[self.tropical.id]["unitsSold"] == 7
        assert by_id[cherry_25_id]["unitsSold"] == 4
        assert by_id[self.mango.id]["unitsSold"] == 5
        # Ambiguous "Cans sold: Black Cherry" (6) was NOT guessed onto cherry_10.
        assert by_id[cherry_10_id]["unitsSold"] == 0

        # Total attributed = 9 + 7 + 4 + 5 = 25; unattributed = 6 (ambiguous) + 11 (combined recap) = 17.
        assert sc["totalUnitsSold"] == 25
        assert sc["unattributedUnitsSold"] == 17

    @pytest.mark.asyncio
    async def test_choice_sampled_skus_multi_sku_conversion_and_window_retailers(self):
        """Multi-SKU combined-total demos and 'Products Sampled' / 'What flavors were
        available to taste?' fields pull all sampled SKUs into conversionPct while
        keeping unitsSold strict and excluding Out-of-Stock pickers."""

        def _seed():
            kroger = self._retailer("Kroger #44")
            total_wine = self._retailer("Total Wine & More #12")
            sprouts = self._retailer("Sprouts")
            peach = event_models.Product.objects.create(
                name="Peach",
                product_type=self.ptype,
                tenant=self.tenant,
                created_by=self.sys,
            )
            ms_type, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
                name="multiselect", defaults={"created_by": self.sys}
            )
            f_products_sampled = recap_models.CustomField.objects.create(
                name="Products Sampled",
                custom_recap_template=self.template,
                custom_field_type=ms_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            f_flavors_tasted = recap_models.CustomField.objects.create(
                name="What flavors were available to taste?",
                custom_recap_template=self.template,
                custom_field_type=self.text_field_type,
                recap_section=self.section,
                created_by=self.sys,
            )
            f_oos = recap_models.CustomField.objects.create(
                name="Out of stock SKUs",
                custom_recap_template=self.template,
                custom_field_type=ms_type,
                recap_section=self.section,
                options=["12oz Can — Mango Chill"],
                created_by=self.sys,
            )

            # 1) Solo Peach demo at Sprouts: 20 sampled, 5 sold -> 25.0%
            _e1, r1 = self._make_event_and_custom_recap(
                retailer=sprouts, state=self.tx_state, day_offset=1
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r1, product=peach, quantity=20, created_by=self.sys
            )
            self._add_cfv(r1, self.f_sampled, "20")
            self._add_cfv(r1, self.f_sold_total, "5")

            # 2) Multi-SKU combined-total demo at Kroger via CustomRecapProductSample:
            #    Peach=40, Tropical=40, Lime=20 (total 100), 40 total units sold -> 40.0%
            _e2, r2 = self._make_event_and_custom_recap(
                retailer=kroger, state=self.tx_state, day_offset=2
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r2, product=peach, quantity=40, created_by=self.sys
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r2, product=self.tropical, quantity=40, created_by=self.sys
            )
            recap_models.CustomRecapProductSample.objects.create(
                custom_recap=r2, product=self.lime, quantity=20, created_by=self.sys
            )
            self._add_cfv(r2, self.f_sampled, "100")
            self._add_cfv(r2, self.f_sold_total, "40")

            # 3) Multi-SKU combined-total demo at Total Wine via "Products Sampled" JSON
            #    multiselect ONLY (no CustomRecapProductSample rows): 60 sampled, 24 sold (40.0%)
            _e3, r3 = self._make_event_and_custom_recap(
                retailer=total_wine, state=self.fl_state, day_offset=3
            )
            self._add_cfv(
                r3,
                f_products_sampled,
                json.dumps(["12oz Can — Peach", "12oz Can — Mango Chill"]),
            )
            self._add_cfv(r3, self.f_sampled, "60")
            self._add_cfv(r3, self.f_sold_total, "24")

            # 4) Comma-separated "What flavors were available to taste?" demo with OOS picker:
            #    OOS SKU must NOT be added to sampled SKUs when not tasted.
            _e4, r4 = self._make_event_and_custom_recap(
                retailer=total_wine, state=self.fl_state, day_offset=4
            )
            self._add_cfv(r4, f_flavors_tasted, "Tropical Punch, Classic Lime")
            self._add_cfv(r4, f_oos, json.dumps(["12oz Can — Mango Chill"]))
            self._add_cfv(r4, self.f_sampled, "40")
            self._add_cfv(r4, self.f_sold_total, "16")

            return peach.id

        peach_id = await sync_to_async(_seed)()

        res = await self._execute_query_authenticated(
            SKU_SCORECARD_QUERY,
            {
                "tenantId": str(self.tenant.id),
                "startDate": self.start,
                "endDate": self.end,
                "limit": 200,
            },
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        sc = res.data["tenantSkuScorecard"]
        by_id = {int(i["productId"]): i for i in sc["items"]}

        # All 4 SKUs are pulled in with accurate conversion rates (Peach is 36.7%, NOT 5/90 = 5.6%!).
        assert set(by_id.keys()) == {
            peach_id,
            self.tropical.id,
            self.lime.id,
            self.mango.id,
        }
        # Strict direct unitsSold still never splits multi-SKU combined totals:
        assert sc["totalUnitsSold"] == 5
        assert sc["unattributedUnitsSold"] == 80  # 40 + 24 + 16
        assert by_id[peach_id]["unitsSold"] == 5
        assert by_id[self.tropical.id]["unitsSold"] == 0
        assert by_id[self.lime.id]["unitsSold"] == 0
        assert by_id[self.mango.id]["unitsSold"] == 0

        # Mango Chill was only sampled in r3 (NOT counted from OOS picker in r4):
        assert by_id[self.mango.id]["demosCount"] == 1
        assert by_id[self.mango.id]["samplesCount"] == 30
        assert by_id[self.mango.id]["conversionPct"] == 40.0

        # Peach: r1 (5/20) + r2 (16/40) + r3 (12/30) = 33 / 90 = 36.7%
        assert by_id[peach_id]["conversionPct"] == 36.7
        assert by_id[self.tropical.id]["conversionPct"] == 40.0
        assert by_id[self.lime.id]["conversionPct"] == 40.0

        # Window-level retailers include all 3 banners from combined-total recaps:
        ret_by_name = {r["retailerName"]: r for r in sc["retailers"]}
        assert ret_by_name["Kroger"]["unitsSold"] == 40
        assert ret_by_name["Kroger"]["conversionPct"] == 40.0
        assert ret_by_name["Total Wine & More"]["unitsSold"] == 40
        assert ret_by_name["Total Wine & More"]["demosCount"] == 2
        assert ret_by_name["Total Wine & More"]["conversionPct"] == 40.0
        assert ret_by_name["Sprouts Farmers Market"]["unitsSold"] == 5
        assert ret_by_name["Sprouts Farmers Market"]["conversionPct"] == 25.0
