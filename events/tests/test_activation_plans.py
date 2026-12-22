"""Activation Plan GraphQL + attach/filter tests."""

from datetime import timedelta

import pytest
from django.utils import timezone

from events import models as em
from events.activation_plans import _pipeline_for_plan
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
    pipeline { planned approved staffed executed verified recapsDue }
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
        self.scheduled = self.create_request_status(
            name="Scheduled", tenant=self.tenant, slug="scheduled"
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

    def test_recaps_due_counts_only_stops_that_wrapped_without_one(self):
        """A plan that is staffed but has not run yet owes no recaps."""
        now = timezone.now()
        plan = em.ActivationPlan.objects.create(
            name="Due", tenant=self.tenant, created_by=self.sys
        )

        def stop(name, end, request_type=self.rt, **extra):
            request = em.Request.objects.create(
                name=name,
                date=end,
                address="1 Main",
                coordinates=[0.0, 0.0],
                request_type=request_type,
                status=self.scheduled,
                tenant=self.tenant,
                activation_plan=plan,
                created_by=self.sys,
                **extra,
            )
            return em.Event.objects.create(
                name=name,
                request=request,
                tenant=self.tenant,
                date=end,
                start_time=end - timedelta(hours=4),
                end_time=end,
                address="1 Main",
                coordinates=[0.0, 0.0],
                created_by=self.sys,
            )

        drop_type = em.RequestType.objects.create(
            name="Case Drop", tenant=self.tenant, created_by=self.sys
        )
        stop("next week", now + timedelta(days=7))
        stop("case drop", now - timedelta(days=2), request_type=drop_type)
        assert _pipeline_for_plan(plan.pk).recaps_due == 0

        stop("ran, no recap", now - timedelta(days=2))
        deleted = stop("deleted", now - timedelta(days=2))
        em.Request.objects.filter(pk=deleted.request_id).update(deleted_at=now)
        assert _pipeline_for_plan(plan.pk).recaps_due == 1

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

    @pytest.mark.asyncio
    async def test_field_marketing_ba_staffing_fields_create_and_update(self):
        from events import models as ev_models

        await ev_models.EventStatus.objects.acreate(
            name="Approved",
            slug="approved",
            tenant=self.tenant,
            created_by=self.sys,
        )
        await ev_models.EventType.objects.acreate(
            name="Field Sampling",
            tenant=self.tenant,
            created_by=self.sys,
        )

        create_plan = """
        mutation CreatePlan($input: CreateActivationPlanInput!) {
          createActivationPlan(input: $input) {
            success
            activationPlan { id uuid }
          }
        }
        """
        add_stop = """
        mutation AddStop($input: AddPlanActivationInput!) {
          addPlanActivation(input: $input) {
            success
            message
            requestUuid
          }
        }
        """
        update_stop = """
        mutation UpdateStop($input: UpdatePlanStopInput!) {
          updatePlanStop(input: $input) {
            success
            message
            requestUuid
          }
        }
        """

        plan_res = await self._execute_mutation(
            create_plan,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "name": "Summer Field Marketing Push",
                    "activationTypes": ["field_sampling", "event_activation"],
                    "stage": "active",
                }
            },
            user=self.admin,
        )
        assert plan_res.errors is None, plan_res.errors
        plan_id = plan_res.data["createActivationPlan"]["activationPlan"]["id"]

        # 1. Field marketing stop requiring 2 Ignite BAs + load-in, assets, team details
        staffed_res = await self._execute_mutation(
            add_stop,
            {
                "input": {
                    "activationPlanId": plan_id,
                    "channel": "field_sampling",
                    "venueName": "Venice Beach Boardwalk",
                    "address": "1800 Ocean Front Walk",
                    "city": "Venice",
                    "stateCode": "CA",
                    "date": "2026-08-08",
                    "startTime": "11:00",
                    "endTime": "15:00",
                    "baCount": 2,
                    "loadInTime": "10:30 AM",
                    "eventAssetsNeeded": "10x10 tent, 6ft table, cooler + ice",
                    "additionalTeamDetails": "Brand tee + black jeans; pour 4oz chilled samples",
                    "onsitePoc": "Sam (Field Lead)",
                }
            },
            user=self.admin,
        )
        assert staffed_res.errors is None, staffed_res.errors
        assert staffed_res.data["addPlanActivation"]["success"] is True
        staffed_uuid = staffed_res.data["addPlanActivation"]["requestUuid"]

        req = await ev_models.Request.objects.aget(uuid=staffed_uuid)
        assert req.ba_count == 2
        assert req.load_in_time == "10:30 AM"
        assert req.event_assets_needed == "10x10 tent, 6ft table, cooler + ice"
        assert (
            req.additional_team_details
            == "Brand tee + black jeans; pour 4oz chilled samples"
        )
        assert req.scheduling_status == ev_models.SchedulingStatus.NEEDS_SCHEDULING

        # 2. Field marketing stop with 0 BAs (client / RMM-run)
        client_run_res = await self._execute_mutation(
            add_stop,
            {
                "input": {
                    "activationPlanId": plan_id,
                    "channel": "field_sampling",
                    "venueName": "Run Club Pop-Up",
                    "address": "500 Main St",
                    "city": "Austin",
                    "stateCode": "TX",
                    "date": "2026-08-10",
                    "baCount": 0,
                }
            },
            user=self.admin,
        )
        assert client_run_res.errors is None, client_run_res.errors
        assert client_run_res.data["addPlanActivation"]["success"] is True
        client_req = await ev_models.Request.objects.aget(
            uuid=client_run_res.data["addPlanActivation"]["requestUuid"]
        )
        assert client_req.ba_count == 0
        assert (
            client_req.scheduling_status
            == ev_models.SchedulingStatus.ALREADY_SCHEDULED
        )

        # 3. Update BA staffing details, date & shift window inline via updatePlanStop
        upd_res = await self._execute_mutation(
            update_stop,
            {
                "input": {
                    "requestId": str(req.id),
                    "date": "2026-08-09",
                    "startTime": "13:00",
                    "endTime": "17:00",
                    "baCount": 3,
                    "loadInTime": "12:15 PM",
                    "eventAssetsNeeded": "10x10 tent, 2 coolers, branded tablecloth",
                    "additionalTeamDetails": "Add 1 lead BA for crowd check-in",
                    "onsitePoc": "Taylor (Event Dir)",
                }
            },
            user=self.admin,
        )
        assert upd_res.errors is None, upd_res.errors
        assert upd_res.data["updatePlanStop"]["success"] is True, upd_res.data

        await req.arefresh_from_db()
        assert req.ba_count == 3
        assert req.load_in_time == "12:15 PM"
        assert req.event_assets_needed == "10x10 tent, 2 coolers, branded tablecloth"
        assert req.additional_team_details == "Add 1 lead BA for crowd check-in"
        assert req.onsite_poc == "Taylor (Event Dir)"
        ev = await ev_models.Event.objects.filter(request_id=req.id).afirst()
        assert ev is not None
        assert ev.start_time == req.start_time
        assert ev.end_time == req.end_time
