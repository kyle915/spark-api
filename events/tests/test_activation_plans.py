"""Activation Plan GraphQL + attach/filter tests."""

import pytest
from django.utils import timezone

from events import models as em
from events.tests.base import EventsGraphQLTestCase

CREATE_PLAN = """
mutation CreatePlan($input: CreateActivationPlanInput!) {
  createActivationPlan(input: $input) {
    success
    message
    activationPlan {
      id
      uuid
      name
      markets
      pipeline { planned approved staffed executed verified }
    }
  }
}
"""

ATTACH = """
mutation Attach($input: AttachRequestsToPlanInput!) {
  attachRequestsToPlan(input: $input) {
    success
    message
    updatedCount
    activationPlan {
      id
      requestCount
      pipeline { planned approved staffed executed verified }
    }
  }
}
"""

PLANS_Q = """
query Plans($tenantId: ID) {
  activationPlans(tenantId: $tenantId) {
    id
    name
    requestCount
    pipeline { planned approved staffed executed verified }
  }
}
"""

REQUESTS_BY_PLAN = """
query Reqs($filters: RequestFiltersInput) {
  requests(first: 50, filters: $filters) {
    totalCount
    edges { node { uuid name activationPlan { id name } } }
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestActivationPlans(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Plans Tenant")
        self.admin = self.create_user(
            username="plans-admin",
            email="plans-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.sys = self.get_system_user()
        self.rt = em.RequestType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.pending = self.create_request_status(
            name="Pending", tenant=self.tenant, slug="pending"
        )
        self.approved = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved"
        )
        today = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
        self.req_a = em.Request.objects.create(
            name="Plan Req A",
            date=today,
            address="1 Main",
            coordinates=[0.0, 0.0],
            request_type=self.rt,
            status=self.pending,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.req_b = em.Request.objects.create(
            name="Plan Req B",
            date=today,
            address="2 Main",
            coordinates=[0.0, 0.0],
            request_type=self.rt,
            status=self.approved,
            tenant=self.tenant,
            created_by=self.sys,
        )

    @pytest.mark.asyncio
    async def test_create_attach_filter_pipeline(self):
        create = await self._execute_mutation(
            CREATE_PLAN,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "name": "Q4 Pacific",
                    "conceptBrief": "Retail sampling push",
                    "markets": ["CA", "OR"],
                    "startDate": "2026-10-01",
                    "endDate": "2026-12-31",
                }
            },
            user=self.admin,
        )
        assert create.errors is None, create.errors
        payload = create.data["createActivationPlan"]
        assert payload["success"] is True, payload
        plan = payload["activationPlan"]
        assert plan["name"] == "Q4 Pacific"
        assert plan["markets"] == ["CA", "OR"]
        assert plan["pipeline"]["planned"] == 0

        attach = await self._execute_mutation(
            ATTACH,
            {
                "input": {
                    "activationPlanId": plan["id"],
                    "requestIds": [str(self.req_a.id), str(self.req_b.id)],
                }
            },
            user=self.admin,
        )
        assert attach.errors is None, attach.errors
        ap = attach.data["attachRequestsToPlan"]
        assert ap["success"] is True, ap
        assert ap["updatedCount"] == 2
        assert ap["activationPlan"]["pipeline"]["planned"] == 2
        assert ap["activationPlan"]["pipeline"]["approved"] == 1

        listed = await self._execute_mutation(
            PLANS_Q,
            {"tenantId": str(self.tenant.id)},
            user=self.admin,
        )
        assert listed.errors is None, listed.errors
        names = [p["name"] for p in listed.data["activationPlans"]]
        assert "Q4 Pacific" in names

        filtered = await self._execute_mutation(
            REQUESTS_BY_PLAN,
            {
                "filters": {
                    "tenantId": str(self.tenant.id),
                    "activationPlanId": plan["id"],
                }
            },
            user=self.admin,
        )
        assert filtered.errors is None, filtered.errors
        assert filtered.data["requests"]["totalCount"] == 2

    @pytest.mark.asyncio
    async def test_multichannel_plan_add_case_drop_approve_and_results(self):
        create_rich = """
        mutation CreateRichPlan($input: CreateActivationPlanInput!) {
          createActivationPlan(input: $input) {
            success
            message
            activationPlan {
              id
              uuid
              name
              stage
              activationTypes
              targetCount
              targetSamples
              targetUnitsSold
              targetCases
              budgetDollars
              focusRetailers
              focusSkus
              outcomes {
                casesCommitted
                pendingApprovalCount
                channelCounts { channel label count }
              }
            }
          }
        }
        """
        add_stop = """
        mutation AddStop($input: AddPlanActivationInput!) {
          addPlanActivation(input: $input) {
            success
            message
            requestUuid
            activationPlan {
              id
              requestCount
              activationTypes
              outcomes {
                casesCommitted
                pendingApprovalCount
                channelCounts { channel label count }
              }
            }
          }
        }
        """
        approve_all = """
        mutation ApproveAll($input: ApprovePlanPendingRequestsInput!) {
          approvePlanPendingRequests(input: $input) {
            success
            message
            approvedCount
            activationPlan {
              id
              stage
              pipeline { planned approved }
              outcomes { pendingApprovalCount }
            }
          }
        }
        """
        results_q = """
        query PlanResults($uuid: String) {
          activationPlanResults(uuid: $uuid) {
            planUuid
            kpis {
              plannedCount
              approvedCount
              casesCommitted
            }
            byChannel { channel label planned casesCommitted }
            topVenues { venue channel visits casesCommitted }
            byMarket { market planned }
          }
        }
        """

        res = await self._execute_mutation(
            create_rich,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "name": "Q3 Multi-Channel Launch",
                    "conceptBrief": "Retail demos + festival + case drops",
                    "markets": ["CA", "TX"],
                    "activationTypes": [
                        "retail",
                        "event_activation",
                        "field_sampling",
                        "product_seeding",
                    ],
                    "stage": "proposed",
                    "targetCount": 20,
                    "targetSamples": 4000,
                    "targetUnitsSold": 800,
                    "targetCases": 50,
                    "budgetDollars": 15000.0,
                    "focusRetailers": ["Whole Foods", "Erewhon"],
                    "focusSkus": ["Yuzu Citrus", "Ginger Lime"],
                    "startDate": "2026-07-01",
                    "endDate": "2026-09-30",
                }
            },
            user=self.admin,
        )
        assert res.errors is None, res.errors
        plan = res.data["createActivationPlan"]["activationPlan"]
        assert plan["stage"] == "proposed"
        assert plan["activationTypes"] == [
            "retail",
            "event_activation",
            "field_sampling",
            "product_seeding",
        ]
        assert plan["targetCases"] == 50
        assert plan["budgetDollars"] == 15000.0
        assert plan["focusRetailers"] == ["Whole Foods", "Erewhon"]
        assert plan["focusSkus"] == ["Yuzu Citrus", "Ginger Lime"]

        # Add a Product Seeding / Case Drop directly on the plan
        drop_res = await self._execute_mutation(
            add_stop,
            {
                "input": {
                    "activationPlanId": plan["id"],
                    "channel": "product_seeding",
                    "venueName": "Equinox Venice",
                    "address": "1600 Abbot Kinney Blvd",
                    "city": "Venice",
                    "stateCode": "CA",
                    "date": "2026-07-15",
                    "casesToDrop": 12,
                    "baCount": 0,
                    "onsitePoc": "Alex (GM)",
                    "notes": "Leave at front desk",
                }
            },
            user=self.admin,
        )
        assert drop_res.errors is None, drop_res.errors
        dp = drop_res.data["addPlanActivation"]
        assert dp["success"] is True, dp
        assert dp["requestUuid"]
        assert dp["activationPlan"]["requestCount"] == 1
        assert dp["activationPlan"]["outcomes"]["casesCommitted"] == 12
        assert dp["activationPlan"]["outcomes"]["channelCounts"] == [
            {
                "channel": "product_seeding",
                "label": "Product Seeding / Case Drops",
                "count": 1,
            }
        ]

        # Attach a pending request, then 1-click approve all pending on the plan
        await self._execute_mutation(
            ATTACH,
            {
                "input": {
                    "activationPlanId": plan["id"],
                    "requestIds": [str(self.req_a.id)],
                }
            },
            user=self.admin,
        )
        app_res = await self._execute_mutation(
            approve_all,
            {"input": {"activationPlanId": plan["id"]}},
            user=self.admin,
        )
        assert app_res.errors is None, app_res.errors
        ap_payload = app_res.data["approvePlanPendingRequests"]
        assert ap_payload["success"] is True, ap_payload
        assert ap_payload["approvedCount"] == 1
        assert ap_payload["activationPlan"]["stage"] == "active"
        assert ap_payload["activationPlan"]["outcomes"]["pendingApprovalCount"] == 0

        # Query plan-scoped results rollup
        r_res = await self._execute_mutation(
            results_q,
            {"uuid": plan["uuid"]},
            user=self.admin,
        )
        assert r_res.errors is None, r_res.errors
        results = r_res.data["activationPlanResults"]
        assert results["planUuid"] == plan["uuid"]
        assert results["kpis"]["plannedCount"] == 2
        assert results["kpis"]["approvedCount"] == 2
        assert results["kpis"]["casesCommitted"] == 12
        channels = {c["channel"]: c for c in results["byChannel"]}
        assert channels["product_seeding"]["casesCommitted"] == 12
        assert channels["retail"]["planned"] == 1
