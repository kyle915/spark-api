"""GraphQL tests for R11 Client Brand Kit & Field Talking Points Hub."""

from __future__ import annotations

from decimal import Decimal
import uuid

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from ambassadors import product_qa
from ambassadors.checkin_web import build_public_context, build_tenant_context
from ambassadors.models import PushNotification
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from pilot.models import ExecutiveSnapshotConfig
from product_knowledge.models import KnowledgeSource
from recaps.store_prep_kit import build_store_prep_kit
from tenants.models import BrandKitProposal, TenantedUser, normalize_checkin_resources


BRAND_KIT_QUERY = """
query BrandKit($tenantId: ID!) {
  brandKit(tenantId: $tenantId) {
    tenantId
    tenantName
    targetMsrp
    talkingPoints
    trainingUrl
    canReview
    activeSkus {
      id
      uuid
      name
      description
      category
      imageUrl
    }
    shopperFaqs {
      question
      answer
    }
    prepLinks {
      label
      kind
      url
      note
    }
    pendingProposals {
      id
      uuid
      status
      proposedTalkingPoints
      proposedTargetMsrp
      clearTargetMsrp
      summaryNote
      createdByName
      createdByEmail
      proposedShopperFaqs { question answer }
      proposedPrepLinks { label kind url note }
    }
    recentProposals {
      id
      status
      reviewNote
      reviewedByName
      reviewedAt
    }
  }
}
"""

PROPOSE_MUTATION = """
mutation ProposeBrandKitUpdate($input: ProposeBrandKitUpdateInput!) {
  proposeBrandKitUpdate(input: $input) {
    success
    message
    clientMutationId
    proposal {
      id
      uuid
      status
      proposedTalkingPoints
      proposedTargetMsrp
      clearTargetMsrp
      summaryNote
      proposedShopperFaqs { question answer }
      proposedPrepLinks { label kind url note }
    }
    brandKit {
      talkingPoints
      targetMsrp
      pendingProposals { id status }
    }
  }
}
"""

REVIEW_MUTATION = """
mutation ReviewBrandKitProposal($input: ReviewBrandKitProposalInput!) {
  reviewBrandKitProposal(input: $input) {
    success
    message
    clientMutationId
    proposal {
      id
      status
      reviewNote
      reviewedByName
      reviewedAt
    }
    brandKit {
      talkingPoints
      targetMsrp
      trainingUrl
      shopperFaqs { question answer }
      prepLinks { label kind url note }
      pendingProposals { id }
      recentProposals { id status reviewNote }
    }
  }
}
"""

STORE_PREP_KIT_QUERY = """
query StorePrepKit($eventId: ID!) {
  storePrepKit(eventId: $eventId) {
    allowed
    kit {
      talkingPoints
      targetMsrp
      shopperFaqs { question answer }
      resources { label kind url note }
    }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestBrandKitGraphQL(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        self.schema = schema_clients
        self.endpoint = "/api/v615204/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()

        uid = str(uuid.uuid4())[:8]
        self.tenant = self.create_tenant(
            name="Brand Kit Seltzer",
            slug=f"brand-kit-{uid}",
            ba_product_notes="Initial talking points: 0g sugar, crisp lime.",
            checkin_resources=[
                {
                    "label": "Initial Sell Sheet",
                    "kind": "pdf",
                    "url": "https://cdn.example.com/initial.pdf",
                    "note": "Live v1",
                }
            ],
            checkin_training_url="https://cdn.example.com/initial.pdf",
        )
        self.other_tenant = self.create_tenant(
            name="Other Brand Co",
            slug=f"other-brand-{uid}",
            ba_product_notes="Secret other brand notes",
        )
        ExecutiveSnapshotConfig.objects.create(
            tenant=self.tenant,
            target_msrp=Decimal("3.49"),
        )

        self.ptype = event_models.ProductType.objects.create(
            name="Sparkling Water", tenant=self.tenant, created_by=self.sys
        )
        self.sku = event_models.Product.objects.create(
            name="Classic Lime 12oz",
            description="Zesty sparkling lime.",
            image="products/classic-lime.png",
            product_type=self.ptype,
            tenant=self.tenant,
            created_by=self.sys,
        )

        self.client_user = self.create_user(
            username=f"client-{uid}@brand.com",
            email=f"client-{uid}@brand.com",
            first_name="Maya",
            last_name="Brand",
            role=self.roles["client"],
            password="password123",
        )
        self.create_tenanted_user(self.client_user, self.tenant)

        self.other_client = self.create_user(
            username=f"other-client-{uid}@other.com",
            email=f"other-client-{uid}@other.com",
            role=self.roles["client"],
            password="password123",
        )
        self.create_tenanted_user(self.other_client, self.other_tenant)

        self.inactive_client = self.create_user(
            username=f"inactive-{uid}@brand.com",
            email=f"inactive-{uid}@brand.com",
            role=self.roles["client"],
            password="password123",
        )
        TenantedUser.objects.create(
            user=self.inactive_client,
            tenant=self.tenant,
            is_active=False,
        )

        self.admin_user = self.create_user(
            username=f"admin-{uid}@igniteproductions.co",
            email=f"admin-{uid}@igniteproductions.co",
            first_name="Alex",
            last_name="Ignite",
            role=self.roles["spark_admin"],
            password="password123",
        )

        self.ba_user = self.create_user(
            username=f"ba-{uid}@example.com",
            email=f"ba-{uid}@example.com",
            role=self.roles["ambassador"],
            password="password123",
        )
        self.create_ambassador(self.ba_user)

    @pytest.mark.asyncio
    async def test_read_brand_kit_returns_live_skus_msrp_notes_and_links(self):
        res = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        kit = res.data["brandKit"]
        assert kit["tenantName"] == "Brand Kit Seltzer"
        assert kit["targetMsrp"] == "3.49"  # fallback from ExecutiveSnapshotConfig
        assert kit["talkingPoints"] == "Initial talking points: 0g sugar, crisp lime."
        assert kit["canReview"] is False
        assert len(kit["activeSkus"]) == 1
        assert kit["activeSkus"][0]["name"] == "Classic Lime 12oz"
        assert kit["activeSkus"][0]["category"] == "Sparkling Water"
        assert "classic-lime.png" in kit["activeSkus"][0]["imageUrl"]
        assert kit["prepLinks"][0]["label"] == "Initial Sell Sheet"
        assert kit["trainingUrl"] == "https://cdn.example.com/initial.pdf"

    @pytest.mark.asyncio
    async def test_authorization_isolates_cross_tenant_inactive_and_ambassador(self):
        # Unauthenticated denied
        unauth = await self._execute_mutation(
            BRAND_KIT_QUERY, {"tenantId": str(self.tenant.id)}, self.endpoint
        )
        assert unauth.errors

        # Ambassador denied
        amb_res = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.ba_user,
            self.endpoint,
        )
        assert amb_res.errors

        # Cross-tenant client read denied
        idor_read = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.other_client,
            self.endpoint,
        )
        assert idor_read.errors

        # Inactive TenantedUser denied
        inactive_read = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.inactive_client,
            self.endpoint,
        )
        assert inactive_read.errors

        # Cross-tenant client propose denied
        idor_propose = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTalkingPoints": "Hijacked!",
                }
            },
            self.other_client,
            self.endpoint,
        )
        assert idor_propose.errors is None
        assert idor_propose.data["proposeBrandKitUpdate"]["success"] is False

    @pytest.mark.asyncio
    async def test_propose_does_not_overwrite_live_data_and_validates_inputs(self):
        # Reject empty proposal
        empty_res = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {"input": {"tenantId": str(self.tenant.id), "summaryNote": "empty"}},
            self.client_user,
            self.endpoint,
        )
        assert empty_res.data["proposeBrandKitUpdate"]["success"] is False

        # Reject javascript: URL
        bad_url = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedPrepLinks": [
                        {"label": "Bad", "kind": "link", "url": "javascript:alert(1)"}
                    ],
                }
            },
            self.client_user,
            self.endpoint,
        )
        assert bad_url.data["proposeBrandKitUpdate"]["success"] is False

        # Reject negative MSRP
        bad_msrp = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTargetMsrp": "-1.00",
                }
            },
            self.client_user,
            self.endpoint,
        )
        assert bad_msrp.data["proposeBrandKitUpdate"]["success"] is False

        # Valid client proposal
        res = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTalkingPoints": "Updated: 2-for-$7 Q4 promo.",
                    "proposedTargetMsrp": "$3.99",
                    "proposedShopperFaqs": [
                        {"question": "Is it gluten free?", "answer": "Yes, certified GF."}
                    ],
                    "proposedPrepLinks": [
                        {
                            "label": "Q4 Promo Sheet",
                            "kind": "pdf",
                            "url": "https://cdn.example.com/q4-promo.pdf",
                            "note": "Holiday pricing",
                        }
                    ],
                    "summaryNote": "Holiday promo update",
                    "clientMutationId": "mut-1",
                }
            },
            self.client_user,
            self.endpoint,
        )
        assert res.errors is None, res.errors
        payload = res.data["proposeBrandKitUpdate"]
        assert payload["success"] is True
        assert payload["clientMutationId"] == "mut-1"
        assert payload["proposal"]["status"] == "pending"
        assert payload["proposal"]["proposedTargetMsrp"] == "3.99"
        # Live Brand Kit returned inside payload still has OLD live data
        assert payload["brandKit"]["talkingPoints"] == "Initial talking points: 0g sugar, crisp lime."
        assert payload["brandKit"]["targetMsrp"] == "3.49"
        assert len(payload["brandKit"]["pendingProposals"]) == 1

        # Verify DB live fields + BA StorePrepKit + product_qa are untouched
        def _verify_untouched():
            self.tenant.refresh_from_db()
            assert self.tenant.ba_product_notes == "Initial talking points: 0g sugar, crisp lime."
            assert self.tenant.target_msrp is None
            assert self.tenant.shopper_faqs == []
            assert not KnowledgeSource.objects.filter(
                tenant_id=self.tenant.id, ref="brand_kit:live"
            ).exists()
            ev = self.create_event(
                name="HEB Demo",
                tenant=self.tenant,
                address="100 Congress Ave",
                date=timezone.now(),
            )
            kit = build_store_prep_kit(ev)
            assert kit["talkingPoints"] == "Initial talking points: 0g sugar, crisp lime."
            assert kit["targetMsrp"] == "3.49"
            assert kit["shopperFaqs"] == []

        await sync_to_async(_verify_untouched)()

    @pytest.mark.asyncio
    async def test_review_denies_same_tenant_client_and_approves_atomically_to_bas(self):
        proposal = await sync_to_async(BrandKitProposal.objects.create)(
            tenant=self.tenant,
            status=BrandKitProposal.STATUS_PENDING,
            proposed_talking_points="Holiday launch: Tropical Punch 12oz, zero sugar.",
            proposed_shopper_faqs=[
                {"question": "Any artificial sweeteners?", "answer": "None, sweetened with agave."}
            ],
            proposed_target_msrp=Decimal("4.49"),
            proposed_prep_links=[
                {
                    "label": "Holiday Deck",
                    "kind": "pdf",
                    "url": "https://cdn.example.com/holiday-deck.pdf",
                    "note": "Read before shift",
                }
            ],
            summary_note="Launch update",
            created_by=self.client_user,
        )

        # Same-tenant client MUST be denied by IsSparkAdminAccess
        client_review = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(proposal.id),
                    "decision": "APPROVE",
                }
            },
            self.client_user,
            self.endpoint,
        )
        assert client_review.errors
        assert client_review.data is None

        # Ambassador denied
        ba_review = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(proposal.id),
                    "decision": "APPROVE",
                }
            },
            self.ba_user,
            self.endpoint,
        )
        assert ba_review.errors

        # Ignite admin approves & publishes atomically
        admin_review = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(proposal.id),
                    "decision": "APPROVE",
                    "reviewNote": "Looks great, live to BAs.",
                    "clientMutationId": "rev-1",
                }
            },
            self.admin_user,
            self.endpoint,
        )
        assert admin_review.errors is None, admin_review.errors
        rev = admin_review.data["reviewBrandKitProposal"]
        assert rev["success"] is True
        assert rev["proposal"]["status"] == "approved"
        assert rev["proposal"]["reviewNote"] == "Looks great, live to BAs."
        assert rev["brandKit"]["talkingPoints"] == "Holiday launch: Tropical Punch 12oz, zero sugar."
        assert rev["brandKit"]["targetMsrp"] == "4.49"
        assert rev["brandKit"]["trainingUrl"] == "https://cdn.example.com/holiday-deck.pdf"
        assert rev["brandKit"]["shopperFaqs"] == [
            {
                "question": "Any artificial sweeteners?",
                "answer": "None, sweetened with agave.",
            }
        ]
        assert rev["brandKit"]["pendingProposals"] == []
        assert len(rev["brandKit"]["recentProposals"]) == 1

        # Double-review must fail cleanly
        double_review = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(proposal.id),
                    "decision": "DECLINE",
                }
            },
            self.admin_user,
            self.endpoint,
        )
        assert double_review.errors is None
        assert double_review.data["reviewBrandKitProposal"]["success"] is False

        # Verify Tenant, ExecutiveSnapshotConfig, KnowledgeSource, check-in, and product_qa updated
        def _verify_ba_propagation():
            self.tenant.refresh_from_db()
            assert self.tenant.ba_product_notes == "Holiday launch: Tropical Punch 12oz, zero sugar."
            assert self.tenant.target_msrp == Decimal("4.49")
            assert self.tenant.checkin_training_url == "https://cdn.example.com/holiday-deck.pdf"
            cfg = ExecutiveSnapshotConfig.objects.get(tenant=self.tenant)
            assert cfg.target_msrp == Decimal("4.49")

            ks = KnowledgeSource.objects.get(tenant=self.tenant, ref="brand_kit:live")
            assert "Tropical Punch" in ks.text
            assert "$4.49" in ks.text
            assert "sweetened with agave" in ks.text

            ev = self.create_event(
                name="Whole Foods Demo",
                tenant=self.tenant,
                address="525 N Lamar Blvd",
                date=timezone.now(),
            )
            kit = build_store_prep_kit(ev)
            assert kit["talkingPoints"] == "Holiday launch: Tropical Punch 12oz, zero sugar."
            assert kit["targetMsrp"] == "4.49"
            assert kit["shopperFaqs"][0]["question"] == "Any artificial sweeteners?"

            pub_ctx = build_public_context(ev)
            assert pub_ctx["storePrepKit"]["targetMsrp"] == "4.49"
            assert pub_ctx["resources"][0]["label"] == "Holiday Deck"

            tenant_ctx = build_tenant_context(self.tenant)
            assert tenant_ctx["resources"][0]["label"] == "Holiday Deck"

            mat = product_qa.build_material(self.tenant, "Any artificial sweeteners?")
            rendered = product_qa.render_material(self.tenant, mat)
            assert "Target MSRP: $4.49" in rendered
            assert "sweetened with agave" in rendered
            return ev.id

        event_id = await sync_to_async(_verify_ba_propagation)()

        # Also verify storePrepKit GraphQL query exposes new fields
        gql_kit = await self._execute_query_authenticated(
            STORE_PREP_KIT_QUERY,
            {"eventId": str(event_id)},
            self.client_user,
            self.endpoint,
        )
        assert gql_kit.errors is None, gql_kit.errors
        assert gql_kit.data["storePrepKit"]["allowed"] is True
        assert gql_kit.data["storePrepKit"]["kit"]["targetMsrp"] == "4.49"
        assert (
            gql_kit.data["storePrepKit"]["kit"]["talkingPoints"]
            == "Holiday launch: Tropical Punch 12oz, zero sugar."
        )
        assert gql_kit.data["storePrepKit"]["kit"]["shopperFaqs"][0]["answer"] == "None, sweetened with agave."

    @pytest.mark.asyncio
    async def test_decline_preserves_live_data_and_approve_clear_msrp(self):
        p_decline = await sync_to_async(BrandKitProposal.objects.create)(
            tenant=self.tenant,
            status=BrandKitProposal.STATUS_PENDING,
            proposed_talking_points="Should never go live",
            proposed_target_msrp=Decimal("9.99"),
            created_by=self.client_user,
        )
        dec_res = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(p_decline.id),
                    "decision": "DECLINE",
                    "reviewNote": "Price typo",
                }
            },
            self.admin_user,
            self.endpoint,
        )
        assert dec_res.errors is None, dec_res.errors
        assert dec_res.data["reviewBrandKitProposal"]["success"] is True
        assert dec_res.data["reviewBrandKitProposal"]["proposal"]["status"] == "declined"
        assert dec_res.data["reviewBrandKitProposal"]["brandKit"]["talkingPoints"] == (
            "Initial talking points: 0g sugar, crisp lime."
        )

        # Now approve a proposal clearing target MSRP and prep links
        p_clear = await sync_to_async(BrandKitProposal.objects.create)(
            tenant=self.tenant,
            status=BrandKitProposal.STATUS_PENDING,
            clear_target_msrp=True,
            proposed_prep_links=[],
            created_by=self.client_user,
        )
        clr_res = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(p_clear.id),
                    "decision": "APPROVE",
                }
            },
            self.admin_user,
            self.endpoint,
        )
        assert clr_res.errors is None, clr_res.errors
        assert clr_res.data["reviewBrandKitProposal"]["success"] is True
        assert clr_res.data["reviewBrandKitProposal"]["brandKit"]["targetMsrp"] is None
        assert clr_res.data["reviewBrandKitProposal"]["brandKit"]["prepLinks"] == []
        cfg = await sync_to_async(ExecutiveSnapshotConfig.objects.get)(tenant=self.tenant)
        assert cfg.target_msrp is None

    @pytest.mark.asyncio
    async def test_prep_link_url_rejects_overlong_empty_host_and_control_chars(self):
        overlong_url = "https://storage.googleapis.com/bucket/" + ("a" * 500)
        bad_urls = [
            overlong_url,
            "http://",
            "https://",
            "https:///path",
            "https://[invalid/a",
            "https://[::1",
            "https://[::1]:bad/a",
            "http://[::1]:99999/a",
            "https://evil.com:bad/a",
            "https://evil.com:0/a",
            "/\\evil.com",
            "https://evil.com\njavascript:alert(1)",
            "https://evil.com\r\nX-Inject: 1",
            "https://evil.com\tfoo",
            "https://evil.com/foo bar",
        ]
        for bad_url in bad_urls:
            res = await self._execute_mutation_authenticated(
                PROPOSE_MUTATION,
                {
                    "input": {
                        "tenantId": str(self.tenant.id),
                        "proposedPrepLinks": [
                            {"label": "Bad Link", "kind": "pdf", "url": bad_url}
                        ],
                    }
                },
                self.client_user,
                self.endpoint,
            )
            assert res.errors is None, (bad_url, res.errors)
            assert res.data["proposeBrandKitUpdate"]["success"] is False, bad_url

        count = await sync_to_async(
            BrandKitProposal.objects.filter(tenant=self.tenant).count
        )()
        assert count == 0

        # Boundary: exact 500-char URL succeeds and approves cleanly without DB truncation.
        prefix = "https://cdn.example.com/"
        exact_500 = prefix + ("x" * (500 - len(prefix)))
        assert len(exact_500) == 500
        ok_res = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedPrepLinks": [
                        {"label": "Max Link", "kind": "pdf", "url": exact_500}
                    ],
                }
            },
            self.client_user,
            self.endpoint,
        )
        assert ok_res.errors is None, ok_res.errors
        assert ok_res.data["proposeBrandKitUpdate"]["success"] is True
        pid = ok_res.data["proposeBrandKitUpdate"]["proposal"]["id"]

        approve_res = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {"input": {"proposalId": pid, "decision": "APPROVE"}},
            self.admin_user,
            self.endpoint,
        )
        assert approve_res.errors is None, approve_res.errors
        assert approve_res.data["reviewBrandKitProposal"]["success"] is True
        assert approve_res.data["reviewBrandKitProposal"]["brandKit"]["trainingUrl"] == exact_500

    @pytest.mark.asyncio
    async def test_staff_proposer_email_hidden_from_client_viewers(self):
        # Staff user proposes an update on behalf of the tenant; client also proposes one.
        staff_propose = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTalkingPoints": "Staff drafted talking points",
                }
            },
            self.admin_user,
            self.endpoint,
        )
        assert staff_propose.errors is None, staff_propose.errors
        assert staff_propose.data["proposeBrandKitUpdate"]["success"] is True

        client_propose = await self._execute_mutation_authenticated(
            PROPOSE_MUTATION,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "proposedTalkingPoints": "Client drafted talking points",
                }
            },
            self.client_user,
            self.endpoint,
        )
        assert client_propose.errors is None, client_propose.errors
        assert client_propose.data["proposeBrandKitUpdate"]["success"] is True

        # The notice about it goes to staff and to the brand's own members.
        notices = [
            n async for n in PushNotification.objects.filter(kind="brand_kit_proposal")
            .values_list("body", flat=True)
        ]
        assert any(n.startswith("Alex I. proposed") for n in notices), notices
        assert "Alex Ignite" not in str(notices)

        # Non-admin client viewer must NOT see @igniteproductions.co staff email.
        client_view = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.client_user,
            self.endpoint,
        )
        assert client_view.errors is None, client_view.errors
        pending = client_view.data["brandKit"]["pendingProposals"]
        assert len(pending) == 2
        by_notes = {p["proposedTalkingPoints"]: p for p in pending}
        staff_row = by_notes["Staff drafted talking points"]
        assert staff_row["createdByName"] == "Alex I."
        assert staff_row["createdByEmail"] == ""
        client_row = by_notes["Client drafted talking points"]
        assert client_row["createdByName"] == "Maya Brand"
        assert client_row["createdByEmail"] == self.client_user.email

        # Admin viewer continues to see full email.
        admin_view = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.admin_user,
            self.endpoint,
        )
        assert admin_view.errors is None, admin_view.errors
        admin_pending = {
            p["proposedTalkingPoints"]: p
            for p in admin_view.data["brandKit"]["pendingProposals"]
        }
        assert (
            admin_pending["Staff drafted talking points"]["createdByEmail"]
            == self.admin_user.email
        )

    def test_normalize_checkin_resources_skips_malformed_ipv6_and_backslash_urls(self):
        assert (
            normalize_checkin_resources(
                [{"label": "Bad", "kind": "pdf", "url": "https://[invalid/a"}]
            )
            == []
        )
        assert (
            normalize_checkin_resources(
                [{"label": "Bad2", "kind": "pdf", "url": "https://[::1"}]
            )
            == []
        )
        assert (
            normalize_checkin_resources(
                [{"label": "Bad3", "kind": "pdf", "url": "/\\evil.com"}]
            )
            == []
        )
        for bad_port_url in (
            "https://[::1]:bad/a",
            "http://[::1]:99999/a",
            "https://evil.com:bad/a",
            "https://evil.com:0/a",
        ):
            assert (
                normalize_checkin_resources(
                    [{"label": "BadPort", "kind": "pdf", "url": bad_port_url}]
                )
                == []
            )
        for valid_port_url in (
            "https://cdn.example.com:443/a",
            "https://[::1]:8443/a",
            "https://cdn.example.com:65535/a",
        ):
            assert normalize_checkin_resources(
                [{"label": "ValidPort", "kind": "pdf", "url": valid_port_url}]
            ) == [{"label": "ValidPort", "kind": "pdf", "url": valid_port_url}]
        over_501 = "https://cdn.example.com/" + ("a" * (501 - len("https://cdn.example.com/")))
        assert len(over_501) == 501
        assert (
            normalize_checkin_resources(
                [{"label": "Overlong", "kind": "pdf", "url": over_501}]
            )
            == []
        )
        exact_500 = "https://cdn.example.com/" + ("a" * (500 - len("https://cdn.example.com/")))
        assert len(exact_500) == 500
        assert normalize_checkin_resources(
            [{"label": "Exact500", "kind": "pdf", "url": exact_500}]
        ) == [{"label": "Exact500", "kind": "pdf", "url": exact_500}]
        mixed = normalize_checkin_resources(
            [
                {"label": "Bad", "kind": "pdf", "url": "https://[invalid/a"},
                {"label": "BadPort", "kind": "pdf", "url": "https://[::1]:bad/a"},
                {"label": "BadPortZero", "kind": "pdf", "url": "https://evil.com:0/a"},
                {"label": "Overlong", "kind": "pdf", "url": over_501},
                {"label": "BadSlash", "kind": "pdf", "url": "/\\evil.com"},
                {"label": "Good", "kind": "pdf", "url": "/training/guide.pdf"},
            ]
        )
        assert mixed == [
            {"label": "Good", "kind": "pdf", "url": "/training/guide.pdf"}
        ]

    @pytest.mark.asyncio
    async def test_staff_reviewer_email_hidden_from_client_viewers_when_name_blank(self):
        uid = str(uuid.uuid4())[:8]
        nameless_admin = await sync_to_async(self.create_user)(
            username=f"nameless-{uid}@igniteproductions.co",
            email=f"nameless-{uid}@igniteproductions.co",
            first_name="",
            last_name="",
            role=self.roles["spark_admin"],
            password="password123",
        )
        proposal = await sync_to_async(BrandKitProposal.objects.create)(
            tenant=self.tenant,
            status=BrandKitProposal.STATUS_PENDING,
            proposed_talking_points="Reviewed by blank-named staff admin",
            created_by=self.client_user,
        )
        rev_res = await self._execute_mutation_authenticated(
            REVIEW_MUTATION,
            {
                "input": {
                    "proposalId": str(proposal.id),
                    "decision": "APPROVE",
                }
            },
            nameless_admin,
            self.endpoint,
        )
        assert rev_res.errors is None, rev_res.errors
        assert rev_res.data["reviewBrandKitProposal"]["success"] is True

        # Non-admin client viewer must see "Ignite team", never staff email.
        client_view = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.client_user,
            self.endpoint,
        )
        assert client_view.errors is None, client_view.errors
        client_recent = client_view.data["brandKit"]["recentProposals"]
        assert len(client_recent) == 1
        assert client_recent[0]["reviewedByName"] == "Ignite team"

        # Admin viewer continues to see the reviewer's email fallback.
        admin_view = await self._execute_query_authenticated(
            BRAND_KIT_QUERY,
            {"tenantId": str(self.tenant.id)},
            self.admin_user,
            self.endpoint,
        )
        assert admin_view.errors is None, admin_view.errors
        admin_recent = admin_view.data["brandKit"]["recentProposals"]
        assert len(admin_recent) == 1
        assert admin_recent[0]["reviewedByName"] == nameless_admin.email
