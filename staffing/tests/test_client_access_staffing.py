"""The backup shortlist and no-show alerts belong to Ignite staff."""

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent
from staffing.models import IgniteStaffingRequest, NoShowCascadeAlert
from utils.tests.client_access_base import ClientAccessCase

MATCHES = """query M($eventId: ID, $storeKey: String, $tenantId: ID, $limit: Int) {
  smartBaMatches(
    eventId: $eventId, storeKey: $storeKey, tenantId: $tenantId, limit: $limit
  ) {
    baId baUuid name score unitsPerHour reliabilityRate brandCertified brandGigs
    distanceMiles isAvailable isFavorited holdsBrandKit heldKitLabel email phone
    hasTimeConflict hasTravelWarning travelBufferMinutes conflictSummary
    isComplianceReady readinessMissing reasons summaryReason
  }
}"""

ALERTS = """query A($status: String, $tenantId: ID, $first: Int) {
  noShowCascadeAlerts(status: $status, tenantId: $tenantId, first: $first) {
    id uuid tenantId tenantName eventId eventUuid eventName triggerReason status
    minutesPastStart notifiedBackupBas deliveryAudit notes dispatchedAt createdAt
  }
}"""

REQUESTS = """query R($status: String, $tenantId: ID, $first: Int) {
  igniteStaffingRequests(status: $status, tenantId: $tenantId, first: $first) {
    id uuid tenantId tenantName status source title activationType
    requestedShiftCount requestedBaCount requestedDates requestedStores eventIds
    notes opsNotes requestedByName assignedOpsOwnerName acceptedAt assignedAt
    completedAt createdAt updatedAt
  }
}"""

REQUEST_STAFFING = """mutation R($input: RequestIgniteStaffingInput!) {
  requestIgniteStaffing(input: $input) { success request { eventIds } }
}"""


@pytest.mark.django_db(transaction=True)
class TestStaffingAccess(ClientAccessCase):
    @pytest.mark.asyncio
    async def test_shortlist_is_staff_only(self):
        for scope in (
            {"eventId": str(self.event_2.uuid)},
            {"tenantId": to_base64("TenantType", self.brand_a.id)},
        ):
            staff = await self.assert_private(
                MATCHES, "smartBaMatches", [], users=self.clients(), **scope
            )
            assert "Quinn Zimmerman" in {row["name"] for row in staff}

    @pytest.mark.asyncio
    async def test_no_show_alerts_are_staff_only(self):
        await sync_to_async(NoShowCascadeAlert.objects.create)(
            tenant=self.brand_a, event=self.event_1,
            ambassador_event=await AmbassadorEvent.objects.aget(pk=self.booking.pk),
            notes="Quinn Zimmerman did not show",
        )
        await self.assert_private(
            ALERTS, "noShowCascadeAlerts", [], users=self.clients(),
            tenantId=to_base64("TenantType", self.brand_a.id),
        )

    @pytest.mark.asyncio
    async def test_staffing_requests_are_for_the_whole_brand(self):
        await sync_to_async(IgniteStaffingRequest.objects.create)(
            tenant=self.brand_a, requested_stores=["Store One", "Store Two"],
            ops_notes="We have both covered",
        )
        tenant_id = to_base64("TenantType", self.brand_a.id)
        await self.assert_private(
            REQUESTS, "igniteStaffingRequests", [],
            users=[self.distributor_user, self.client_b], tenantId=tenant_id,
        )
        # Ignite's note is its answer to the brand: it is emailed to them too.
        data = await self.ask(self.client_a, REQUESTS, tenantId=tenant_id)
        (row,) = data["igniteStaffingRequests"]
        assert row["opsNotes"] == "We have both covered"

    @pytest.mark.asyncio
    async def test_a_staffing_request_holds_events_of_its_own_brand(self):
        own = [
            str(self.event_1.id),
            str(self.event_2.uuid),
            to_base64("Event", self.event_1.id),
        ]
        others = [
            str(self.event_b.id), str(self.event_b.uuid),
            to_base64("Event", self.event_b.id), "987654321", "not-an-event",
        ]
        for user in (self.client_a, self.staff):
            data = await self.ask(
                user, REQUEST_STAFFING,
                input={
                    "tenantId": to_base64("TenantType", self.brand_a.id),
                    "eventIds": [*others[:3], *own, *others[3:]],
                },
            )
            assert data["requestIgniteStaffing"]["request"]["eventIds"] == own
            row = await IgniteStaffingRequest.objects.alatest("id")
            assert row.event_ids == own
