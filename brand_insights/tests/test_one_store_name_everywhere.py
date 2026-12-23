"""Every list prints a store and a chain by the same name, and a chain chosen
under the name it had before staff renamed it still finds its stores."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from ambassadors.models import FileType
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from digest.services import build_pending_approvals, build_unfiled_recaps
from events import models as em
from events.retailer_aliases import accepted_alias_map, alias_key
from photo_library.vision_insights import build_vision_telemetry
from pilot.models import CanonicalVisit, RetailerSalesImport, RetailerSalesRow
from pilot.tests.test_milestone1_workspaces_and_isolation import _gql_exec
from recaps import models as rm
from recaps.cohort_analytics import build_cohort_matrix, build_repeat_visit_curve
from recaps.data_portability import build_client_dataset_table
from recaps.photo_gallery import tenant_photo_gallery
from recaps.program_share import program_photos
from recaps.report_service import _event_row
from recaps.store_signals import (
    compute_client_signal_counts,
    list_account_map_store_signals,
)

START, END = date(2026, 11, 1), date(2026, 11, 30)
WINDOW: dict[str, Any] = {"start": START, "end": END}
OLD, NEW = "Joes Market", "Joe's Market"


class _Base(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        settings.GS_BUCKET_NAME = "test-bucket"
        self.roles = self.setup_default_roles()
        self.staff = self.create_user(
            username="everywhere-staff",
            email="everywhere-staff@test.com",
            role=self.roles["spark_admin"],
        )
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Everywhere Brand")
        state = em.State.objects.create(name="Texas", code="TX", created_by=self.sys)
        self.city = em.Location.objects.create(
            name="AUSTIN", state=state, created_by=self.sys
        )
        self.state = state
        self.retail = em.EventType.objects.create(
            name="Retail Sampling",
            slug="everywhere-retail",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = rm.CustomRecapTemplate.objects.create(
            name="Retail recap",
            event_type=self.retail,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.sampled = rm.CustomField.objects.create(
            name="Total number of consumers sampled",
            custom_recap_template=self.template,
            custom_field_type=rm.CustomRecapFieldType.objects.create(
                name="Number", created_by=self.sys
            ),
            recap_section=rm.RecapSection.objects.create(
                name="Results", tenant=self.tenant, created_by=self.sys
            ),
            created_by=self.sys,
        )
        self.shelf = rm.FileRecapCategory.objects.create(
            name="Table Set Up", tenant=self.tenant, created_by=self.sys
        )
        self.image = FileType.objects.create(name="Image", created_by=self.sys)
        em.RetailerAlias.objects.create(
            tenant=self.tenant,
            alias_name=OLD,
            alias_key=alias_key(OLD),
            canonical_name=NEW,
            kind="chain",
            status="accepted",
            source="rule",
            group_key="joes",
        )
        cache.clear()

    def _event(self, store, day=4, **over):
        when = timezone.make_aware(datetime.combine(date(2026, 11, day), time(15)))
        retailer = em.Retailer.objects.create(
            name=store, tenant=self.tenant, location=self.city, created_by=self.sys
        )
        values: dict[str, Any] = {
            "name": f"{store} demo",
            "address": f"{sum(map(ord, store))} Main St, Austin, TX 78701",
            "date": when,
            "event_type": self.retail,
            "location": self.city,
            "state": self.state,
            "retailer": retailer,
            **over,
        }
        return em.Event.objects.create(
            tenant=self.tenant, created_by=self.sys, updated_by=self.sys, **values
        )

    def _recap(self, store, day=4, **over):
        event = self._event(store, day)
        recap = rm.CustomRecap.objects.create(
            name=f"recap {store}",
            approved=True,
            submitted_at=event.date,
            event=event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.sys,
            **over,
        )
        rm.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=self.sampled,
            value="10",
            created_by=self.sys,
        )
        rm.CustomRecapFile.objects.create(
            name=f"{store}.jpg",
            url=f"recap_files/{alias_key(store).replace(' ', '-').replace('#', '')}.jpg",
            custom_recap=recap,
            file_type=self.image,
            file_recap_category=self.shelf,
            created_by=self.sys,
        )
        return recap


@pytest.mark.django_db
class TestAChainChosenUnderItsOldName(_Base):
    def _seed(self):
        for store in (
            "Joes Market #4",
            "Joe's Market #5",
            "Joes Market Deli",
            "Target #7",
        ):
            self._recap(store)
        CanonicalVisit.objects.create(
            tenant=self.tenant,
            visit_date=date(2026, 11, 4),
            store_key="joesmarket#4",
            store_label="Joes Market #4",
            chain_key="joesmarket",
            chain_label="Joes Market",
            state_code="TX",
            status=CanonicalVisit.STATUS_COMPLETED,
            cached_supported_cost=Decimal("80.00"),
            cached_total_cost=Decimal("80.00"),
            cached_cost_incomplete=False,
        )

    def test_cohorts(self):
        self._seed()
        for chosen in (OLD, NEW, "JOES MARKET"):
            matrix = build_cohort_matrix(
                self.tenant.id, START, END, group_by="retailer", chains=[chosen]
            )
            assert [
                (r["label"], r["visits"], r["demo_spend"]) for r in matrix["rows"]
            ] == [(NEW, 2, 80.0)], chosen
            curve = build_repeat_visit_curve(
                self.tenant.id, START, END, chains=[chosen]
            )
            assert curve["total_visits"] == 2, chosen

    def test_photo_insights(self):
        self._seed()
        for recap_file in rm.CustomRecapFile.objects.all():
            self._tag(recap_file)
        whole = build_vision_telemetry(self.tenant.id, START, END)
        for chosen in (OLD, NEW):
            some = build_vision_telemetry(self.tenant.id, START, END, chains=[chosen])
            assert (whole["tagged_photo_count"], some["tagged_photo_count"]) == (
                4,
                2,
            ), chosen

    def _tag(self, recap_file):
        from photo_library.models import RecapPhotoTag

        RecapPhotoTag.objects.create(
            tenant=self.tenant,
            custom_recap_file=recap_file,
            status=RecapPhotoTag.STATUS_TAGGED,
            setting="Endcap",
        )

    def test_exports(self):
        self._seed()
        imp = RetailerSalesImport.objects.create(
            tenant=self.tenant,
            retailer_banner="",
            owner=self.staff,
            period_start=START,
            period_end=END,
            filename="pos.csv",
            file_sha256="d" * 64,
            total_rows=2,
            matched_rows=2,
        )
        for n, banner in enumerate((OLD, "Joes Market Deli")):
            RetailerSalesRow.objects.create(
                sales_import=imp,
                tenant=self.tenant,
                row_number=n,
                raw_retailer=banner,
                raw_store_name=f"{banner} #{n}",
                store_key=f"{alias_key(banner)}#{n}",
                week_start=date(2026, 11, 2),
                week_end=date(2026, 11, 8),
                register_units=5,
                match_status=RetailerSalesRow.MATCH_MATCHED,
            )
        for chosen in (OLD, NEW):
            for dataset, found in (("recaps", 2), ("stores", 2), ("pos", 1)):
                _headers, rows = build_client_dataset_table(
                    self.tenant, dataset, chains=[chosen], **WINDOW
                )
                assert len(rows) == found, (chosen, dataset, rows)

    def test_field_signals(self):
        signal = {
            "has_signal": True,
            "stockout_risk": {"flagged": True, "detail": "Down to 3 cans"},
        }
        notes = rm.CustomField.objects.create(
            name="Notes",
            custom_recap_template=self.template,
            custom_field_type=self.sampled.custom_field_type,
            recap_section=self.sampled.recap_section,
            created_by=self.sys,
        )
        for store in ("JOES MARKET #4", "Joes Market Deli", "Walmart Austin"):
            recap = self._recap(store, store_signals=signal)
            # A brand reads a saved signal while the answers still say it.
            rm.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=notes,
                value="Down to 3 cans",
                created_by=self.sys,
            )
        rows = list_account_map_store_signals(self.tenant.id, include_unapproved=False)
        assert {(r["store_name"], r["chain"], r["city"]) for r in rows} == {
            ("Joes Market #4", NEW, "Austin"),
            ("Joes Market Deli", "Joes Market Deli", "Austin"),
            ("Walmart Austin", "Walmart", "Austin"),
        }
        for chosen, found in ((OLD, 1), (NEW, 1), ("Walmart", 1), ("Market", 0)):
            counts = compute_client_signal_counts(self.tenant.id, chains=[chosen])
            assert counts["leads_count"] == found, chosen


@pytest.mark.django_db
class TestListsPrintOneName(_Base):
    def test_photos(self):
        self._recap("JOES MARKET #4")
        gallery = tenant_photo_gallery(self.tenant.id, **WINDOW)
        assert [p["store"] for p in gallery["photos"]] == ["Joes Market #4"]
        shared = program_photos(self.tenant.id)
        assert [(p["storeName"], p["caption"]) for p in shared] == [
            ("Joes Market #4", "Joes Market #4 · Austin, TX · Table Set Up")
        ]

    def test_staff_digest(self):
        ago = timezone.now() - timedelta(days=2)
        event = self._event("JOES MARKET #4", start_time=ago, end_time=ago)
        request = em.Request.objects.create(
            name="Typed name",
            address="1 Main St",
            tenant=self.tenant,
            retailer=event.retailer,
            created_by=self.sys,
            status=self.create_request_status(
                name="Pending", tenant=self.tenant, slug="pending"
            ),
            request_type=self.create_request_type(name="Retail", tenant=self.tenant),
        )
        em.Request.objects.filter(pk=request.pk).update(created_at=ago)
        pending = build_pending_approvals(self.tenant).rows
        assert [(r["label"], r["market"]) for r in pending] == [
            ("Joes Market #4", "Austin, TX")
        ]
        unfiled = build_unfiled_recaps(self.tenant).rows
        assert [(r["venue"], r["market"]) for r in unfiled] == [
            ("Joes Market #4", "Austin, TX")
        ]

    def test_campaign_report_city(self):
        event: Any = SimpleNamespace(id=1, location=SimpleNamespace(name="AUSTIN"))
        row = _event_row(event, 1)
        assert (row.city, row.location_name) == ("Austin", "Austin")


@pytest.mark.django_db(transaction=True)
class TestRecapFields(_Base):
    QUERY = """query ($t: ID!) { customRecaps(first: 20, filters: {tenantId: $t}) { edges { node {
      eventRetailer eventVenue eventCity
    } } } }"""

    def _names(self):
        result = _gql_exec(
            self.QUERY,
            user=self.staff,
            tenant=self.tenant,
            variables={"t": str(self.tenant.id)},
        )
        assert result.errors is None, result.errors
        assert result.data is not None
        return [e["node"] for e in result.data["customRecaps"]["edges"]]

    def test_a_recap_names_its_store_as_reports_do(self):
        self._recap("JOES MARKET #4")
        one = {
            "eventRetailer": "Joes Market #4",
            "eventVenue": "Joes Market #4",
            "eventCity": "Austin",
        }
        assert self._names() == [one]
        for day in range(5, 11):
            self._recap("JOES MARKET #4", day)
        accepted_alias_map(self.tenant.id)
        reads = []

        def counted(tenant_id):
            reads.append(tenant_id)
            return accepted_alias_map(tenant_id)

        with patch("recaps.types.accepted_alias_map", counted):
            assert self._names() == [one] * 7
        # Seven recaps, one look at the brand's names.
        assert reads == [self.tenant.id]
