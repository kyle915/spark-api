"""What the chat and AI connector tools answer to a brand and to a distributor."""

import hashlib
from dataclasses import replace
from datetime import timedelta

import pytest

from brand_chat import tools as chat
from brand_insights.models import BrandInsight
from events import models as em
from inventory.models import StorageStockItem
from recaps import models as rm
from recaps.sku_scorecard import KIND_SKU_THEMES
from spark_mcp import tools as mcp
from tenants.models import TenantCommentInsight, TenantGoal
from utils.tests.client_access_base import ClientAccessCase


@pytest.mark.django_db(transaction=True)
class TestToolsByLogin(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _plain_cache(self, settings):
        settings.CACHES = {
            "default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}
        }

    def _ctx(self, user, tenant=None, **scope):
        tenant = tenant or self.brand_a
        return mcp.ToolContext(
            tenant_id=tenant.id, tenant_name=tenant.name, user_id=user.pk,
            connection=None, **scope,
        )

    def _refused(self, tool, user, tenant=None):
        with pytest.raises(mcp.ToolInputError, match="full brand workspace members"):
            tool(self._ctx(user, tenant), {})

    def _recap(self, event, *, approved, engagements=0):
        event_type = em.EventType.objects.filter(tenant=event.tenant).first()
        template, _ = rm.CustomRecapTemplate.objects.get_or_create(
            tenant=event.tenant, name="Form",
            defaults={
                "created_by": self.staff,
                "event_type": event_type
                or self.create_event_type("Retail", event.tenant),
            },
        )
        return rm.CustomRecap.objects.create(
            name="Recap", event=event, tenant=event.tenant, approved=approved,
            ambassador=self.ba, custom_recap_template=template,
            total_engagements=engagements,
            created_by=self.staff, updated_by=self.staff,
        )

    def test_pending_approvals(self):
        for event in (self.event_1, self.event_2):
            self._recap(event, approved=False)
        pending = em.RequestStatus.objects.create(
            name="Pending", slug="pending", tenant=self.brand_a, created_by=self.staff
        )
        em.Request.objects.filter(tenant=self.brand_a).update(status=pending)
        requests = {self.client_a: 2, self.distributor_user: 1, self.staff: 2}
        # A login held to Texas that asks about Ohio.
        for args, scope in (({}, {}), ({"state": "OH"}, {"states": ["TX"]})):
            for user, total in requests.items():
                payload, count = mcp.list_pending_approvals(
                    self._ctx(user, **scope), args
                )
                recaps = {k: v for k, v in payload.items() if "recaps" in k}
                total = 0 if scope else total
                assert payload["pending_requests_total"] == total
                assert len(payload["pending_requests"]) == total
                if user is not self.staff:
                    assert not recaps and count == total
                    continue
                assert recaps["recaps_awaiting_approval_total"] == total
                assert len(recaps["recaps_awaiting_approval"]) == total
        tool = chat.CHAT_TOOLS["list_pending_approvals"]
        assert "Ignite staff only" in tool.description

    def test_an_unknown_login_is_not_staff(self):
        ctx = self._ctx(self.staff)
        assert mcp._is_staff_caller(ctx)
        assert not mcp._is_staff_caller(replace(ctx, user_id=0))

    def test_sample_stock(self):
        StorageStockItem.objects.create(tenant=self.brand_a, market="Chicago")
        for user in (self.client_a, self.staff):
            payload, count = mcp.get_sample_stock_runway(self._ctx(user), {})
            assert count == 1 and "Chicago" in str(payload)
        self._refused(mcp.get_sample_stock_runway, self.distributor_user)
        # A distributor of this brand, and a full member of the other one.
        self.create_tenanted_user(self.distributor_user, self.brand_b)
        StorageStockItem.objects.create(tenant=self.brand_b, market="Austin")
        _, count = mcp.get_sample_stock_runway(
            self._ctx(self.distributor_user, self.brand_b), {}
        )
        assert count == 1

    def test_store_recommendations(self):
        today = self.now.date()
        BrandInsight.objects.create(
            tenant=self.brand_a, kind=BrandInsight.KIND_RECOMMENDATION,
            code="top_store", scope_key="store:x", subject="Store Two",
            period_start=today - timedelta(days=7), period_end=today,
            template="Go back", body="Go back to Store Two",
            status=BrandInsight.STATUS_PUBLISHED, generated_at=self.now,
        )
        for user in (self.client_a, self.staff):
            assert chat.get_store_recommendations(self._ctx(user), {})[1] == 1
        self._refused(chat.get_store_recommendations, self.distributor_user)

    def test_plans_and_yearly_targets(self):
        plan = em.ActivationPlan.objects.create(
            tenant=self.brand_a, name="Spring", target_count=900,
            created_by=self.staff,
        )
        em.Request.objects.filter(tenant=self.brand_a).update(activation_plan=plan)
        TenantGoal.objects.create(
            tenant=self.brand_a, year=self.now.year, target_total_engagements=5000
        )
        for event, reached in ((self.event_1, 40), (self.event_2, 60)):
            self._recap(event, approved=True, engagements=reached)

        def _pacing(user):
            payload, _ = mcp.get_activation_plan_pacing(
                self._ctx(user), {"year": self.now.year}
            )
            goals = {g["metric"]: g for g in payload["annual_goals"]["items"]}
            reached = goals["total_engagements"]
            return (
                [p["plan_name"] for p in payload["plans"]],
                payload["annual_goals"]["has_targets"],
                reached["target"], reached["current"],
            )

        for user in (self.client_a, self.staff):
            assert _pacing(user) == (["Spring"], True, 5000, 100)
        assert _pacing(self.distributor_user) == ([], False, 0, 40)

    def test_one_store(self):
        # The other distributor's demo was in the same store.
        place = {"retailer": self.event_1.retailer, "address": self.event_1.address}
        em.Event.objects.filter(pk=self.event_2.pk).update(**place)
        em.Request.objects.filter(pk=self.request_2.pk).update(**place)
        for event, reached in ((self.event_1, 40), (self.event_2, 60)):
            self._recap(event, approved=True, engagements=reached)

        def _store(user):
            payload, _ = mcp.get_store_dossier_and_coverage(
                self._ctx(user), {"store_query": "Store One"}
            )
            dossier = payload["store_dossier"]
            assert (dossier["benchmark"] is None) is (user is self.distributor_user)
            return dossier["totals"]["approved_recaps"], len(dossier["recent_visits"])

        assert _store(self.client_a) == _store(self.staff) == (2, 2)
        assert _store(self.distributor_user) == (1, 1)

    def test_themes_of_a_product(self):
        product_type = em.ProductType.objects.create(
            name="Can", tenant=self.brand_a, created_by=self.staff
        )
        product = em.Product.objects.create(
            name="Peach Tea", tenant=self.brand_a, product_type=product_type,
            created_by=self.staff,
        )
        recap = self._recap(self.event_1, approved=True, engagements=40)
        rm.CustomRecapProductSample.objects.create(
            custom_recap=recap, product=product, quantity=4, created_by=self.staff
        )
        said = "Lovely peach taste"
        rm.CustomFieldValue.objects.create(
            custom_recap=recap, value=said, created_by=self.staff,
            custom_field=rm.CustomField.objects.create(
                name="Consumer comments", created_by=self.staff,
                custom_recap_template=recap.custom_recap_template,
                custom_field_type=rm.CustomRecapFieldType.objects.create(
                    name="Text", created_by=self.staff
                ),
                recap_section=rm.RecapSection.objects.create(
                    name="Feedback", tenant=self.brand_a, created_by=self.staff
                ),
            ),
        )
        # Made from exactly the comments that the scorecard counts.
        digest = hashlib.sha256(said.encode()).hexdigest()[:28]
        TenantCommentInsight.objects.create(
            tenant=self.brand_a, kind=KIND_SKU_THEMES,
            source_hash=f"v2:{product.id}:{digest}",
            payload={
                "source": "ai",
                "themes": [
                    {
                        "category": "taste", "label": "Said at Store Two",
                        "sentiment": "positive", "mention_count": 3, "quote": "Lovely",
                    }
                ],
            },
        )
        for user, shown in ((self.client_a, True), (self.distributor_user, False)):
            payload, count = mcp.get_sku_scorecard(self._ctx(user), {})
            assert count == 1
            assert ("Said at Store Two" in str(payload)) is shown
