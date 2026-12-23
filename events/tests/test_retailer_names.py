"""Staff count a retailer under another one, or give it another name.

"Total Vine" (76 sampled) is a shop of its own in the reports until a person
says it is "Total Wine & More". Covers: the numbers through the dashboard's own
query, for staff and for the brand's own login; undo; who is refused; store
numbers; the guards of a save; that the chain filter returns what each row
counts, in SQL and in Python; and what code that writes or matches stored names
does with such a pair.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db import connection, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as em
from events import retailer_aliases as ra
from events import retailer_names as rn
from events.models import RetailerAlias
from events.tests.test_retailer_aliases import FE_BREAKDOWN_QUERY, FE_UNDO_MUTATION
from pilot.models import WorkspaceAuditLog, WorkspaceMembership
from recaps import models as rm
from recaps import report_cache
from recaps.chain_names import in_chains, known_chain
from recaps.consumer_breakdown import tenant_consumer_breakdown
from utils.graphql.territory import event_chains_q

# src/api/queries/RetailerNamesQuery.ts
FE_NAMES_QUERY = """
query RetailerNamesQuery($tenantId: ID!, $retailer: String) {
  retailerNames(tenantId: $tenantId, retailer: $retailer) {
    retailer
    events
    recaps
    nationalChain
    movesAsOne
    maxNames
    typedNames { name spellings events recaps movesWith }
    combined { uuid name canonicalName events recaps }
    retailers { name events recaps }
  }
}
"""

# src/api/mutations/CombineRetailerNamesMutation.ts
FE_COMBINE_MUTATION = """
mutation CombineRetailerNamesMutation(
  $tenantId: ID!
  $retailer: String!
  $canonicalName: String!
  $names: [String!]
  $confirm: Boolean! = false
) {
  combineRetailerNames(
    tenantId: $tenantId
    retailer: $retailer
    canonicalName: $canonicalName
    names: $names
    confirm: $confirm
  ) {
    ok
    message
    needsConfirm
    retailer
    undoId
    changed
    events
    targetEvents
  }
}
"""

# src/api/mutations/UndoRetailerNamesMutation.ts
FE_UNDO_SAVE_MUTATION = """
mutation UndoRetailerNamesMutation($tenantId: ID!, $undoId: ID!) {
  undoRetailerNames(tenantId: $tenantId, undoId: $undoId) {
    ok
    message
    changed
  }
}
"""

# src/api/queries/RetailerRenamesQuery.ts
FE_RENAMES_QUERY = """
query RetailerRenamesQuery($tenantId: ID!) {
  retailerRenames(tenantId: $tenantId) {
    name
    retailer
    wholeChain
  }
}
"""

AUSTIN = "1 Main St, Austin, TX 78701"
TAMPA = "2 Bay St, Tampa, FL 33601"
YORK = "5 Mill Rd, York, PA 17401"
TOTAL_WINE = "Total Wine & More"


@pytest.mark.django_db(transaction=True)
class TestRetailerNames(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Names Brand")
        self.other = self.create_tenant(name="Names Other Brand")
        self.admin = self.create_user(
            username="names-admin",
            email="names-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.brand_user = self._login("client", self.roles["client"])
        self.create_tenanted_user(self.brand_user, self.tenant)
        self.et = em.EventType.objects.create(
            name="Retail Sampling", slug="names-retail", tenant=self.tenant, created_by=self.sys
        )
        self.request_type = em.RequestType.objects.create(
            name="Retail", tenant=self.tenant, created_by=self.sys
        )
        self._day = 0

    # ── made-up records ───────────────────────────────────────────────

    def _login(self, name, role):
        return self.create_user(username=f"names-{name}", email=f"names-{name}@test.com", role=role)

    def _visit(
        self, name, consumers=10, *, times=1, typed=False, address=AUSTIN, tenant=None,
        number="", title="", approved=True, event_type=None,
    ):
        """``times`` recaps at a store named by a Retailer row, or typed on the
        request; ``number`` is the recap's own store number."""
        tenant = tenant or self.tenant
        event = None
        for _ in range(times):
            self._day += 1
            when = timezone.make_aware(datetime(2026, 10, 1 + (self._day % 27), 18))
            row = request = None
            if name and typed:
                request = em.Request.objects.create(
                    name="Gig", address=address, request_type=self.request_type, tenant=tenant,
                    created_by=self.sys, date=when, retailer_name=name,
                )
            elif name:
                row, _ = em.Retailer.objects.get_or_create(
                    name=name, tenant=tenant, defaults={"created_by": self.sys}
                )
            event = em.Event.objects.create(
                name=title or f"Event {self._day}", tenant=tenant, address=address, date=when,
                event_type=event_type or self.et, created_by=self.sys, updated_by=self.sys,
                retailer=row, request=request,
            )
            if number:
                self._numbered_recap(event, number, consumers, when)
                continue
            recap = rm.Recap.objects.create(
                name="r", event=event, approved=approved, created_by=self.sys, updated_by=self.sys
            )
            rm.ConsumerEngagements.objects.create(
                recap=recap, total_consumer=consumers, created_by=self.sys, updated_by=self.sys
            )
        return event

    def _numbered_recap(self, event, number, consumers, when):
        template, made = rm.CustomRecapTemplate.objects.get_or_create(
            name="Names Retail", tenant=self.tenant,
            defaults={"event_type": self.et, "created_by": self.sys},
        )
        if made:
            kind = rm.CustomRecapFieldType.objects.create(name="Number", created_by=self.sys)
            section = rm.RecapSection.objects.create(
                name="Sampling", tenant=self.tenant, created_by=self.sys
            )
            rm.CustomField.objects.create(
                name="Total number of consumers sampled", custom_recap_template=template,
                custom_field_type=kind, recap_section=section, created_by=self.sys,
            )
        recap = rm.CustomRecap.objects.create(
            name="r", approved=True, submitted_at=when, event=event, tenant=self.tenant,
            custom_recap_template=template, created_by=self.sys, store_number=number,
        )
        rm.CustomFieldValue.objects.create(
            custom_recap=recap, custom_field=rm.CustomField.objects.get(custom_recap_template=template),
            value=str(consumers), created_by=self.sys,
        )

    def _seed(self):
        """Total Wine 1,350 over 9 events, Total Vine 76 over 2."""
        self._visit("Total Wine & More", 200, times=5)
        self._visit("Total Wine", 100, times=2, typed=True)
        self._visit("Total Wine #903", 75, times=2, typed=True)
        self._visit("Total Vine", 38, times=2)
        self._visit("Spec's", 60)
        self._visit("Total Vine", 11, tenant=self.other)

    def _alias(self, name, canonical, status="accepted", source="rule", tenant=None, **extra):
        return RetailerAlias.objects.create(
            tenant=tenant or self.tenant, alias_name=name, alias_key=ra.alias_key(name),
            canonical_name=canonical, kind="chain", status=status, source=source,
            group_key=name, **extra,
        )

    # ── what a person sees ────────────────────────────────────────────

    def _ask(self, document, user=None, **variables):
        return async_to_sync(self._execute_mutation)(
            document,
            {"tenantId": str(self.tenant.id), **variables},
            self.endpoint_path,
            user=user or self.admin,
        )

    def _names(self, retailer=None, user=None):
        res = self._ask(FE_NAMES_QUERY, user, retailer=retailer)
        assert res.errors is None, res.errors
        return res.data["retailerNames"]

    def _combine(self, retailer, canonical, names=None, confirm=False, user=None):
        res = self._ask(
            FE_COMBINE_MUTATION, user,
            retailer=retailer, canonicalName=canonical, names=names, confirm=confirm,
        )
        assert res.errors is None, res.errors
        return res.data["combineRetailerNames"]

    def _saved(self, *args, **kwargs):
        saved = self._combine(*args, **kwargs)
        assert saved["ok"], saved["message"]
        self._agree()
        return saved

    def _undo(self, undo_id):
        res = self._ask(FE_UNDO_SAVE_MUTATION, undoId=undo_id)
        assert res.errors is None, res.errors
        return res.data["undoRetailerNames"]

    def _separate(self, alias_uuid):
        res = self._ask(FE_UNDO_MUTATION, aliasUuid=alias_uuid)
        assert res.errors is None, res.errors
        return res.data["undoStoreNameAlias"]

    def _shown(self, user=None):
        """The dashboard's "Top retailers", with its own query and saved answers."""
        res = self._ask(
            FE_BREAKDOWN_QUERY, user, startDate="2026-10-01", endDate="2026-10-31"
        )
        assert res.errors is None, res.errors
        return {
            r["label"]: r["consumers"]
            for r in res.data["tenantConsumerBreakdown"]["byRetailer"]
            if r["kind"] != "missing"
        }

    def _stores(self):
        """The store names a report prints, below the retailer rows."""
        from recaps.consumer_breakdown import consumer_rows

        return sorted(
            {r["store"] for r in consumer_rows(self.tenant.id, None, None)}, key=str.casefold
        )

    def _partner(self):
        """A partner agency signs in with a brand login tied to its distributor."""
        partner = self._login("partner", self.roles["client"])
        self.create_tenanted_user(partner, self.tenant)
        em.UserDistributor.objects.create(
            name="Rep", user=partner, created_by=self.sys,
            distributor=em.Distributor.objects.create(
                name="Names Partner", tenant=self.tenant, created_by=self.sys
            ),
        )
        return partner

    def _renames(self, user=None):
        res = self._ask(FE_RENAMES_QUERY, user)
        assert res.errors is None, res.errors
        return {
            (r["name"], r["wholeChain"]): r["retailer"] for r in res.data["retailerRenames"]
        }

    def _agree(self):
        """Choosing a row in the chain filter returns what the row counts: in
        the report, in SQL on the events, in Python, and in the panel."""
        month = date(2026, 10, 1), date(2026, 10, 31)
        cache.clear()
        aliases = ra.accepted_alias_map(self.tenant.id)
        report = tenant_consumer_breakdown(self.tenant.id, *month)
        for row in report["by_retailer"]:
            if row["kind"] == "missing":
                continue
            label = row["label"]
            cache.clear()
            only = tenant_consumer_breakdown(self.tenant.id, *month, chains=[label])
            assert (only["total"], only["recaps"]) == (row["consumers"], row["recaps"]), row
            events = em.Event.objects.filter(tenant=self.tenant)
            in_sql = set(events.filter(event_chains_q([label], prefix="")).values_list("pk", flat=True))
            in_python = {
                e.pk
                for e in events.select_related("retailer", "request")
                if in_chains(
                    e.retailer.name if e.retailer else e.request.retailer_name if e.request else "",
                    [label], aliases, e.address,
                )
            }
            assert in_sql == in_python, label
            assert rn.retailer_names(self.tenant.id, label).events == len(in_sql), label

    def _rows(self):
        """Every alias row as it stands, but for when it was last touched."""
        return sorted(
            RetailerAlias.objects.values_list(
                "tenant_id", "alias_key", "alias_name", "canonical_name", "kind", "store_number",
                "group_key", "source", "reason", "status", "decided_by", "decided_at", "uuid",
            )
        )

    def _accepted(self):
        return dict(
            RetailerAlias.objects.filter(tenant=self.tenant, status="accepted").values_list(
                "alias_name", "canonical_name"
            )
        )

    def _stored(self):
        return (
            sorted(em.Retailer.objects.values_list("id", "name", "tenant_id")),
            sorted(em.Request.objects.values_list("id", "retailer_id", "retailer_name")),
            sorted(em.Event.objects.values_list("id", "retailer_id", "request_id", "name")),
            sorted(rm.CustomRecap.objects.values_list("id", "retailer_id", "store_number")),
        )

    # ── what was asked for ────────────────────────────────────────────

    def test_total_vine_counts_under_total_wine_for_everyone_and_back(self):
        self._seed()
        stored = self._stored()
        # Spark never joins these two on its own: a person decides.
        assert known_chain("Total Vine") is None
        with mock.patch("events.retailer_aliases.ai_groups", return_value=[]):
            assert ra.propose_for_tenant(self.tenant.id, use_ai=False).groups == 0
        before = {TOTAL_WINE: 1350, "Total Vine": 76, "Spec's": 60}
        rows = self._rows()
        # Both asked first, so each has a saved answer to go stale.
        assert self._shown() == before
        assert self._shown(self.brand_user) == before

        panel = self._names("Total Vine")
        assert (panel["retailer"], panel["events"], panel["recaps"]) == ("Total Vine", 2, 2)
        assert panel["retailers"][0] == {"name": TOTAL_WINE, "events": 9, "recaps": 9}

        saved = self._combine("Total Vine", TOTAL_WINE)
        assert saved == {
            "ok": True,
            "message": "Total Vine now counts under Total Wine & More.",
            "needsConfirm": False,
            "retailer": TOTAL_WINE,
            "undoId": saved["undoId"],
            "changed": 1,
            "events": 2,
            "targetEvents": 9,
        }
        after = {TOTAL_WINE: 1426, "Spec's": 60}
        assert self._shown() == after
        assert self._shown(self.brand_user) == after
        self._agree()
        row = RetailerAlias.objects.get(tenant=self.tenant, status="accepted")
        assert (row.alias_name, row.canonical_name, row.kind, row.source) == (
            "Total Vine", TOTAL_WINE, "chain", "staff",
        )
        assert (row.reason, row.decided_by) == (rn.REASON, self.admin)
        assert row.decided_at is not None

        undone = self._undo(saved["undoId"])
        assert undone == {
            "ok": True,
            "message": "Undone. Reports show the names as they were before.",
            "changed": 1,
        }
        assert self._shown() == before
        assert self._shown(self.brand_user) == before
        self._agree()
        assert self._rows() == rows
        # What was typed, and the other brand with a "Total Vine", never changed.
        assert self._stored() == stored
        assert ra.accepted_alias_map(self.other.id, spellings=False) == {}

    def test_another_brand_is_never_touched(self):
        self._seed()
        theirs = self._alias("TV", "Total Vine", tenant=self.other)
        saved = self._combine("Total Vine", TOTAL_WINE)
        assert saved["ok"]
        theirs.refresh_from_db()
        assert theirs.canonical_name == "Total Vine"
        report = tenant_consumer_breakdown(self.other.id, date(2026, 10, 1), date(2026, 10, 31))
        assert [r["label"] for r in report["by_retailer"]] == ["Total Vine"]
        # An undo id works for its own brand only.
        with pytest.raises(ra.AliasError, match="nothing to undo"):
            rn.undo_names(self.other.id, saved["undoId"], actor=self.admin)
        assert self._shown()[TOTAL_WINE] == 1426

    def test_only_ignite_staff_can_see_or_change_names(self):
        self._seed()
        saved = self._combine("Total Vine", TOTAL_WINE)
        rows = self._rows()
        partner = self._partner()
        viewer = self._login("viewer", self.roles["client"])
        self.create_tenanted_user(viewer, self.tenant)
        WorkspaceMembership.objects.create(
            tenant=self.tenant, user=viewer, workspace_role=WorkspaceMembership.ROLE_VIEWER
        )
        ambassador = self._login("ambassador", self.roles["ambassador"])
        for user in (self.brand_user, partner, viewer, ambassador):
            for document, variables in (
                (FE_NAMES_QUERY, {"retailer": "Spec's"}),
                (FE_COMBINE_MUTATION, {"retailer": "Spec's", "canonicalName": "Specs"}),
                (FE_UNDO_SAVE_MUTATION, {"undoId": saved["undoId"]}),
            ):
                res = self._ask(document, user, **variables)
                assert res.errors and res.data is None, (user.username, variables)
        for user in (self.brand_user, partner, viewer):
            assert self._ask(FE_NAMES_QUERY, user).errors[0].message == "Staff only."
        assert self._rows() == rows

    # ── the panel ─────────────────────────────────────────────────────

    def test_the_panel_lists_names_as_typed_and_the_closest_retailer_first(self):
        self._seed()
        self._visit("total vine", 5, typed=True)
        self._visit("Total Vine #12", 5, typed=True)
        self._visit("Total Vine", 5, number="14")
        self._visit("Total Vine", 5, approved=False)
        self._visit("Vineyard Total", 5)
        self._visit("H-E-B", 5, times=20)
        # Dates a page does not show count too.
        em.Event.objects.filter(retailer__name="Total Vine").update(
            date=timezone.now() - timedelta(days=900)
        )
        panel = self._names("total vine")
        assert (panel["retailer"], panel["events"], panel["recaps"]) == ("Total Vine", 6, 5)
        assert panel["typedNames"] == [
            {"name": "Total Vine", "spellings": ["Total Vine", "total vine"], "events": 5,
             "recaps": 3, "movesWith": ""},
            {"name": "Total Vine #12", "spellings": ["Total Vine #12"], "events": 1,
             "recaps": 1, "movesWith": "Total Vine"},
            {"name": "Total Vine #14", "spellings": ["Total Vine #14"], "events": 1,
             "recaps": 1, "movesWith": "Total Vine"},
        ]
        assert panel["combined"] == []
        assert (panel["nationalChain"], panel["movesAsOne"], panel["maxNames"]) == (False, False, 7)
        # All of them, the closest spelling first.
        names = [r["name"] for r in panel["retailers"]]
        assert names[0] == TOTAL_WINE
        assert sorted(names) == ["H-E-B", "Spec's", TOTAL_WINE, "Vineyard Total"]

        wine = self._names(TOTAL_WINE)
        assert (wine["nationalChain"], wine["movesAsOne"]) == (True, True)
        assert wine["retailers"][0]["name"] == "Total Vine"

    def test_a_request_with_no_event_yet_counts_once(self):
        self._visit("Spec's", 5, typed=True)
        for deleted in (None, timezone.now()):
            em.Request.objects.create(
                name="Later", address=AUSTIN, request_type=self.request_type, tenant=self.tenant,
                created_by=self.sys, retailer_name="Spec's", deleted_at=deleted,
            )
        panel = self._names("Spec's")
        assert (panel["events"], panel["recaps"]) == (2, 1)

    def test_combine_names_opens_with_nothing_chosen(self):
        self._seed()
        panel = self._names()
        assert (panel["retailer"], panel["typedNames"], panel["combined"]) == ("", [], [])
        assert [r["name"] for r in panel["retailers"]] == [TOTAL_WINE, "Total Vine", "Spec's"]
        # A row that was combined meanwhile has nothing to edit.
        assert self._names("No Such Shop")["retailer"] == ""

    def test_venues_and_blank_names_are_no_retailer(self):
        event_type = em.EventType.objects.create(
            name="Event Activation", slug="names-event", tenant=self.tenant, created_by=self.sys
        )
        self._visit("Spec's", 5)
        self._visit("", 5)
        self._visit("Unknown", 5, typed=True)
        self._visit(
            "", 5, title="10/8/2026 - Riverside Fairgrounds · Event Activation",
            event_type=event_type,
        )
        assert [r["name"] for r in self._names()["retailers"]] == ["Spec's"]
        assert self._names("Riverside Fairgrounds")["retailer"] == ""

    def test_the_panel_asks_the_database_the_same_however_many_names(self):
        self._seed()
        cache.clear()
        with CaptureQueriesContext(connection) as few:
            rn.retailer_names(self.tenant.id, "Total Vine")
        for i in range(12):
            self._visit(f"Shop {chr(65 + i)}", 5)
        cache.clear()
        with CaptureQueriesContext(connection) as many:
            rn.retailer_names(self.tenant.id, "Total Vine")
        assert len(many) == len(few)

    # ── numbered stores ───────────────────────────────────────────────

    def test_a_numbered_store_keeps_its_number(self):
        self._seed()
        self._visit("Total Vine #12", 4, typed=True)
        self._visit("Total Vine", 3, number="14")
        self._visit("Total Vine 1045", 2, typed=True)
        self._visit("Total Vine (Tampa)", 1, address=TAMPA)
        saved = self._saved("Total Vine", TOTAL_WINE)
        assert self._shown() == {TOTAL_WINE: 1436, "Spec's": 60}
        assert self._accepted() == {
            "Total Vine": TOTAL_WINE,
            "Total Vine #12": f"{TOTAL_WINE} #12",
            "Total Vine #14": f"{TOTAL_WINE} #14",
            "Total Vine 1045": f"{TOTAL_WINE} #1045",
            "Total Vine (Tampa)": f"{TOTAL_WINE} (Tampa)",
        }
        # Each is still its own store.
        assert self._stores() == [
            "Spec's", TOTAL_WINE, f"{TOTAL_WINE} #1045", f"{TOTAL_WINE} #12",
            f"{TOTAL_WINE} #14", f"{TOTAL_WINE} #903", f"{TOTAL_WINE} (Tampa)",
        ]
        numbered = RetailerAlias.objects.get(alias_name="Total Vine #12")
        assert (numbered.kind, numbered.store_number) == ("store", "12")
        # A number nobody has typed yet lands in the same row.
        self._visit("Total Vine #77", 7, typed=True)
        assert self._shown()[TOTAL_WINE] == 1443
        self._agree()

        # The panel shows one name to separate, its stores included.
        (vine,) = self._names(TOTAL_WINE)["combined"]
        assert (vine["name"], vine["events"], vine["recaps"]) == ("Total Vine", 6, 6)
        assert self._separate(vine["uuid"]) == {"ok": True, "message": "", "changed": 5}
        assert self._shown() == {TOTAL_WINE: 1350, "Total Vine": 93, "Spec's": 60}
        self._agree()
        # Undo of the save is refused now, rather than undoing half of it.
        assert "changed again" in self._undo(saved["undoId"])["message"]

    def test_one_numbered_store_can_move_alone(self):
        self._visit("Total Vine", 10, times=2)
        self._visit("Total Vine #12", 5, typed=True)
        self._visit("Joe's Market", 20, times=3)
        self._saved("Total Vine", "Joe's Market", ["Total Vine #12"])
        assert self._accepted() == {"Total Vine #12": "Joe's Market #12"}
        assert self._shown() == {"Joe's Market": 65, "Total Vine": 20}

    def test_two_store_numbers_are_never_one_store(self):
        self._visit("Joe's Market #4", 10, typed=True)
        self._visit("Joe's Market #9", 10, typed=True)
        self._visit("Total Vine", 5, typed=True)
        for retailer, canonical in (
            ("Joe's Market", "Joe's Market #4"),
            ("Joe's Market", "Total Vine #4"),
            ("Total Vine", "Joe's Market #4"),
        ):
            saved = self._combine(retailer, canonical)
            assert not saved["ok"], canonical
            assert saved["message"] == (
                f"{canonical} is one store. Enter the retailer without a store number, "
                "and every store keeps its own."
            )
        assert not RetailerAlias.objects.exists()
        # The same number is the same store.
        self._saved("Joe's Market", "Total Vine #4", ["Joe's Market #4"])
        assert self._accepted() == {"Joe's Market #4": "Total Vine #4"}

    def test_a_store_named_with_its_own_town_goes_along(self):
        self._visit("Total Vine", 10, times=2)
        self._visit("Total Vine Tampa", 5, address=TAMPA)
        self._visit("Total Wine", 20, times=4)
        assert self._shown() == {TOTAL_WINE: 80, "Total Vine": 25}
        self._saved("Total Vine", TOTAL_WINE)
        assert self._shown() == {TOTAL_WINE: 105}
        assert self._accepted()["Total Vine Tampa"] == f"{TOTAL_WINE} Tampa"

    # ── a new name, and only some of the names ────────────────────────

    def test_a_new_name_for_a_retailer(self):
        self._visit("BEVMAX", 10, times=2)
        self._visit("Bevmax #3", 5, typed=True)
        self._visit("Spec's", 5)
        saved = self._saved("BEVMAX", "Beverage Maximum")
        assert saved["message"] == "BEVMAX now shows as Beverage Maximum."
        assert (saved["needsConfirm"], saved["targetEvents"]) == (False, 0)
        assert self._shown() == {"Beverage Maximum": 25, "Spec's": 5}
        assert self._undo(saved["undoId"])["ok"]
        # Only the capitals.
        saved = self._saved("BEVMAX", "BevMax")
        assert self._shown() == {"BevMax": 25, "Spec's": 5}
        assert self._names("BevMax")["combined"] == []
        assert self._undo(saved["undoId"])["ok"]
        assert self._shown() == {"BEVMAX": 25, "Spec's": 5}
        assert not RetailerAlias.objects.exists()

    def test_only_the_chosen_spellings_move(self):
        self._visit("Joe's Market", 20, times=3)
        self._visit("Total Vine", 10, times=2)
        self._visit("Total Vino", 5)
        self._visit("Totl Vine", 1, typed=True)
        self._saved("Total Vino", "Total Vine")
        self._saved("Totl Vine", "Total Vine")
        self._visit("Total-Vine", 3, typed=True)
        panel = self._names("Total Vine")
        assert [n["name"] for n in panel["typedNames"]] == ["Total Vine"]
        assert panel["typedNames"][0]["spellings"] == ["Total Vine", "Total-Vine"]
        assert [c["name"] for c in panel["combined"]] == ["Total Vino", "Totl Vine"]
        # One of the combined names has to be separated first.
        saved = self._combine("Total Vine", "Joe's Market", ["Total Vino"])
        assert saved["message"] == "“Total Vino” is already combined here. Separate it first."

    def test_part_of_a_known_chain_can_be_taken_out(self):
        self._visit("HEB", 10, times=3)
        self._visit("Heb 725", 10, typed=True)
        self._visit("H.E.B. Plus", 4, typed=True)
        self._visit("Joe's Market", 20, times=9)
        row = next(iter(self._shown()))
        names = {n["name"] for n in self._names("H-E-B")["typedNames"]}
        assert "H.E.B. Plus" in names, (row, names)
        first = self._combine("H-E-B", "Joe's Market", ["H.E.B. Plus"])
        assert first["needsConfirm"] and not first["ok"]
        saved = self._saved("H-E-B", "Joe's Market", ["H.E.B. Plus"], confirm=True)
        assert saved["message"] == "What you chose from H-E-B now counts under Joe's Market."
        assert self._shown() == {"Joe's Market": 184, "H-E-B": 40}

    def test_one_spelling_of_total_wine_cannot_move_alone(self):
        self._seed()
        rows = self._rows()
        saved = self._combine(TOTAL_WINE, "Wine Depot", ["Total Wine"], confirm=True)
        assert not saved["ok"]
        assert saved["message"].endswith(
            "would change too: Spark counts every way of writing Total Wine & More as one "
            "name. Choose all of its names."
        )
        assert self._rows() == rows
        # All of them together can, and separate together.
        self._saved(TOTAL_WINE, "Wine Depot", confirm=True)
        assert self._shown() == {"Wine Depot": 1350, "Total Vine": 76, "Spec's": 60}
        assert "Wine Depot #903" in self._stores()
        (wine,) = self._names("Wine Depot")["combined"]
        assert wine["events"] == 9
        assert self._separate(wine["uuid"])["ok"]
        assert self._shown() == {TOTAL_WINE: 1350, "Total Vine": 76, "Spec's": 60}
        self._agree()

    # ── guards ────────────────────────────────────────────────────────

    def test_junk_and_blank_names_are_refused(self):
        self._seed()
        rows = self._rows()
        said = {
            junk: f"“{junk}” is not a store name. Enter the retailer's name."
            for junk in ("?", "12345", "unknown", "Liquor Store")
        }
        said |= dict.fromkeys(("", "   "), "Enter the name to use.")
        said["x" * 81] = "That name is too long. Use at most 80 characters."
        for junk, message in said.items():
            saved = self._combine("Total Vine", junk)
            assert (saved["ok"], saved["message"]) == (False, message), junk
        same = self._combine("Total Vine", " Total  Vine ")
        assert same["message"] == "That retailer is already called Total Vine."
        none = self._combine("Total Vine", TOTAL_WINE, [])
        assert none["message"] == "Choose at least one name."
        strange = self._combine("Total Vine", TOTAL_WINE, ["Spec's"])
        assert strange["message"] == "“Spec's” is not one of the names typed for Total Vine."
        assert self._rows() == rows

    def test_at_most_eight_names_in_one_save(self):
        self._visit("Joe's Market", 5, times=30)
        for i in range(7):
            self._visit(f"Shop {chr(65 + i)}", 1)
            self._saved(f"Shop {chr(65 + i)}", "Total Vine Shop")
        panel = self._names("Total Vine Shop")
        assert len(panel["combined"]) == 7
        # Names combined before come along; they were each checked then.
        self._saved("Total Vine Shop", "Joe's Market")
        assert self._shown() == {"Joe's Market": 157}
        assert set(self._accepted().values()) == {"Joe's Market"}

    def test_more_names_than_one_save_allows(self):
        self._visit("Joe's Market", 5, times=30)
        # Eight ways to write one known chain, and the name they would go to.
        ways = [
            "Walmart", "Wal-Mart", "Walmart Supercenter", "Wal-Mart Supercenter",
            "WalmartSupercenter", "Wal-Mart Super Center", "Walmart Neighborhood Market",
            "Wal-Mart Neighborhood Market",
        ]
        for way in ways:
            self._visit(way, 1, typed=True)
            self._visit(f"{way} #44", 1, typed=True)
        assert self._shown() == {"Joe's Market": 150, "Walmart": 16}
        saved = self._combine("Walmart", "Joe's Market", confirm=True)
        assert (saved["ok"], saved["needsConfirm"], saved["message"]) == (
            False,
            False,
            "That is 9 names in one group. Combine at most 8 at a time so each one can be "
            "checked.",
        )
        assert not RetailerAlias.objects.exists()
        self._saved("Walmart", "Joe's Market", ways[:7], confirm=True)
        assert self._shown() == {"Joe's Market": 164, "Walmart": 2}

    def test_a_bigger_retailer_or_a_national_chain_is_asked_about_once_more(self):
        self._visit("Total Vine", 10, times=3)
        self._visit("Spec's", 10)
        self._visit("Kroger", 10)
        asked = self._combine("Total Vine", "Spec's")
        assert asked == {
            "ok": False,
            "needsConfirm": True,
            "message": (
                "Total Vine covers 3 events and Spec's covers 1 event. "
                "Count Total Vine under Spec's anyway?"
            ),
            "retailer": "Total Vine",
            "undoId": "",
            "changed": 0,
            "events": 3,
            "targetEvents": 1,
        }
        chain = self._combine("Kroger", "Total Vine")
        assert chain["needsConfirm"] and chain["message"] == (
            "Kroger is a well-known chain. It covers 1 event and Total Vine covers "
            "3 events. Count Kroger under Total Vine anyway?"
        )
        renamed = self._combine("Kroger", "Crown Foods")
        assert renamed["needsConfirm"] and renamed["message"] == (
            "Kroger is a well-known chain. It covers 1 event and Crown Foods is a new "
            "name with 0 events. Show Kroger as Crown Foods anyway?"
        )
        assert not RetailerAlias.objects.exists()
        assert not WorkspaceAuditLog.objects.filter(category="store_names").exists()
        part = self._combine("Kroger", "Total Vine", ["Kroger"])
        assert part["message"].endswith("Count Kroger under Total Vine anyway?")
        self._saved("Kroger", "Total Vine", confirm=True)
        # The chain is in it now, though it goes by another name.
        assert self._combine("Total Vine", "Spec's")["message"] == (
            "Total Vine includes Kroger, a well-known chain. Total Vine covers 4 events "
            "and Spec's covers 1 event. Count Total Vine under Spec's anyway?"
        )
        self._saved("Total Vine", "Spec's", confirm=True)
        assert self._shown() == {"Spec's": 50}

    def test_no_loops_and_no_chains_of_renames(self):
        self._visit("Total Vine", 1)
        self._visit("Totl Vine", 2, times=2)
        self._visit("Spec's", 4, times=6)
        self._saved("Total Vine", "Totl Vine")
        # The other way round: the one that was combined is no row of its own.
        back = self._combine("Totl Vine", "Total Vine")
        assert back["ok"]
        assert self._accepted() == {"Totl Vine": "Total Vine"}
        assert self._shown() == {"Total Vine": 5, "Spec's": 24}
        self._agree()
        # A name under the one that moves is renamed to the last name directly.
        self._saved("Total Vine", "Spec's")
        assert self._accepted() == {"Totl Vine": "Spec's", "Total Vine": "Spec's"}
        assert self._shown() == {"Spec's": 29}
        # A new name that is already another retailer's.
        self._visit("Joe's Market", 1)
        clash = self._combine("Joe's Market", "totl vine")
        assert clash["message"] == (
            "“totl vine” is already shown as “Spec's”. Use that name, or undo that one first."
        )
        again = self._combine("Total Vine", "Joe's Market")
        assert again["message"] == (
            "Total Vine is not a retailer of its own any more. Open this again to see "
            "the latest names."
        )

    def test_a_group_accepted_later_takes_along_what_staff_combined(self):
        self._visit("Joes Mkt", 1)
        self._visit("Joe's Market", 2, times=2)
        self._visit("Joe's Market & Deli", 4, times=4)
        self._saved("Joes Mkt", "Joe's Market")
        self._alias("Joe's Market", "Joe's Market & Deli", status="proposed")
        ra.decide_group(self.tenant.id, "Joe's Market", "accept", actor=self.admin)
        assert self._accepted() == dict.fromkeys(["Joes Mkt", "Joe's Market"], "Joe's Market & Deli")
        assert self._shown() == {"Joe's Market & Deli": 21}
        self._agree()

    def test_a_name_spark_counts_as_another_chain_is_not_a_new_name(self):
        self._visit("Total Vine", 5)
        self._visit("Kroger", 5, times=2)
        # Typed another way, it is that chain's row.
        saved = self._saved("Total Vine", "kroger")
        assert saved["message"] == "Total Vine now counts under Kroger."
        assert self._shown() == {"Kroger": 15}

    def test_a_save_that_would_move_another_retailer_is_refused(self):
        self._visit("Vino Place", 5)
        self._visit("Total Vine - Tampa", 5, address=TAMPA)
        self._visit("Corner Shop", 5, times=3)
        self._saved("Vino Place", "Total Vine")
        rows, shown = self._rows(), self._shown()
        assert shown == {"Corner Shop": 15, "Total Vine": 5, "Total Vine - Tampa": 5}
        # Nobody typed "Total Vine" itself. Once it is a name of its own, the
        # other row would read as its Tampa store and go along unasked.
        saved = self._combine("Total Vine", "Corner Shop")
        assert (saved["ok"], saved["message"]) == (
            False,
            "“Total Vine - Tampa” counts as another retailer today and would move too. "
            "Combine that one first, then this one.",
        )
        assert (self._rows(), self._shown()) == (rows, shown)
        self._saved("Total Vine - Tampa", "Corner Shop")
        self._saved("Total Vine", "Corner Shop")
        assert self._shown() == {"Corner Shop": 25}

    # ── a third retailer never moves along ────────────────────────────

    def test_a_row_moves_without_its_own_name_when_that_counts_elsewhere(self):
        self._visit("Total Wine & More", 10)
        self._visit("Spec's", 20)
        self._visit("Total Vine", 30, times=5)
        self._saved(TOTAL_WINE, "Spec's", confirm=True)
        # Typed later with a number, so it is a row of its own again.
        self._visit("Total Wine #903", 5, typed=True)
        assert self._shown() == {"Total Vine": 150, "Spec's": 30, TOTAL_WINE: 5}
        self._saved(TOTAL_WINE, "Total Vine", confirm=True)
        assert self._shown() == {"Total Vine": 155, "Spec's": 30}
        assert self._accepted() == {
            "Total Wine & More": "Spec's", "Total Wine #903": "Total Vine #903",
        }

    def test_a_name_of_two_retailers_does_not_move_with_one_of_them(self):
        """ "Giant York" is a Giant in York and a shop of its own elsewhere."""
        self._visit("Giant York", 5, typed=True, address=YORK)
        self._visit("Giant York", 7, typed=True)
        self._visit("Giant", 10, address=YORK)
        self._visit("Spec's", 60, times=9)
        before = self._shown()
        assert before == {"Spec's": 540, "Giant": 15, "Giant York": 7}
        refused = self._combine("Giant", "Spec's", confirm=True)
        assert (refused["ok"], refused["message"]) == (
            False,
            "“Giant York” counts under Giant at some stores and under Giant York at "
            "others, so Spark cannot move only part of it. Leave that name out and "
            "move the others.",
        )
        refused = self._combine("Giant York", "Spec's", confirm=True)
        assert refused["message"] == (
            "“Giant York” counts under Giant York at some stores and under Giant at "
            "others, so Spark cannot move only part of it."
        )
        assert (self._rows(), self._shown()) == ([], before)
        self._saved("Giant", "Spec's", ["Giant"], confirm=True)
        assert self._shown() == {"Spec's": 550, "Giant York": 7, "Giant": 5}

    def test_two_ways_to_write_one_store_stay_together(self):
        self._visit("LOL Liquors (Foster)", 3, typed=True)
        self._visit("Spec's", 20, times=3)
        self._visit("Total Vine", 30, times=3)
        self._saved("LOL Liquors", "Spec's")
        self._visit("LOL Liquors - Foster", 5, typed=True)
        assert self._shown() == {"Total Vine": 90, "Spec's": 68}
        self._saved("Spec's", "Total Vine", ["LOL Liquors - Foster"], confirm=True)
        assert self._shown() == {"Total Vine": 98, "Spec's": 60}

    # ── the filter counts what the row counts ─────────────────────────

    def test_one_total_wine_store_moved_alone_does_not_bring_the_others(self):
        self._seed()
        self._visit("Market Nine", 9, times=4)
        self._saved(TOTAL_WINE, "Market Nine", ["Total Wine #903"], confirm=True)
        assert self._shown() == {
            TOTAL_WINE: 1200, "Market Nine": 186, "Total Vine": 76, "Spec's": 60,
        }
        # The rest under another name: each filter keeps its own stores.
        self._saved(TOTAL_WINE, "Total Vine", confirm=True)
        assert self._shown() == {"Total Vine": 1276, "Market Nine": 186, "Spec's": 60}

    def test_a_new_name_in_capitals_or_with_an_accent(self):
        self._visit("Joe's Market #4", 3, typed=True)
        self._visit("Joe's Market (Tampa)", 5, typed=True, address=TAMPA)
        self._visit("LOLA Bodega", 7)
        self._saved("Joe's Market", "LOL")
        assert self._shown() == {"LOL": 8, "LOLA Bodega": 7}
        assert self._stores() == ["LOL #4", "LOL (Tampa)", "LOLA Bodega"]
        self._saved("LOL", "Café")
        assert self._shown() == {"Café": 8, "LOLA Bodega": 7}

    # ── lists the website filters itself, and names saved earlier ─────

    def test_the_brand_learns_which_row_a_name_counts_under(self):
        self._seed()
        assert self._renames() == self._renames(self.brand_user) == {}
        saved = self._saved("Total Vine", TOTAL_WINE)
        assert self._renames() == self._renames(self.brand_user) == {
            ("total vine", False): TOTAL_WINE,
        }
        # A new name for the one chain staff rename as a whole.
        renamed = self._saved(TOTAL_WINE, "Wine Barn", confirm=True)
        assert self._renames(self.brand_user) == {
            (TOTAL_WINE, True): "Wine Barn",
            ("total vine", False): "Wine Barn",
            ("total wine", False): "Wine Barn",
            ("total wine & more", False): "Wine Barn",
            ("total wine #903", False): "Wine Barn",
        }
        for undo in (renamed, saved):
            assert self._undo(undo["undoId"])["ok"]
        assert self._renames(self.brand_user) == {}

    def test_who_learns_it(self):
        self._seed()
        self._saved("Total Vine", TOTAL_WINE)
        self._visit("Corner Shop", 5, typed=True)
        self._saved("Corner Shop", "Spec's")
        # A partner agency does not learn what only another agency typed.
        assert self._renames(self._partner()) == {("total vine", False): TOTAL_WINE}
        stranger = self._login("stranger", self.roles["client"])
        self.create_tenanted_user(stranger, self.other)
        assert self._renames(stranger) == {}
        res = self._ask(FE_RENAMES_QUERY, self._login("ba", self.roles["ambassador"]))
        assert res.errors and res.data is None

    def test_a_retailer_kept_apart_is_not_joined_by_its_twin(self):
        self._visit("Bev Max", 5)
        self._visit("BEV-MAX", 7)
        self._visit("Spec's", 60, times=5)
        self._visit("Corner Cellars", 2)
        self._alias("BEV-MAX", "Bev Max", status="dismissed")
        rows = self._rows()
        said = self._combine("Corner Cellars", "BEV-MAX")
        assert said["message"] == (
            "“BEV-MAX” is kept apart from “Bev Max”, so no other name can count under it. "
            "Choose “Bev Max” instead."
        )
        assert self._rows() == rows
        assert self._combine("Corner Cellars", "Bev Max")["ok"]
        assert self._shown() == {"Spec's": 300, "Bev Max": 7, "BEV-MAX": 7}
        self._saved("Bev Max", "Spec's")
        assert self._shown() == {"Spec's": 307, "BEV-MAX": 7}
        assert self._renames() == {
            ("bev max", False): "Spec's",
            ("corner cellars", False): "Spec's",
            ("bev-max", False): "BEV-MAX",
        }

    def test_a_saved_feed_address_and_a_question_use_the_old_name(self):
        """They mean the retailer the old name counts under now, as its row does."""
        from recaps.data_portability import mint_bi_feed_token
        from spark_mcp.tools import ToolContext, get_store_performance

        self._seed()
        token = mint_bi_feed_token(self.tenant.id)

        def feed(chain):
            res = Client().get(
                "/api/exports/v1/recaps.csv", {"token": token, "chains": chain}
            )
            assert res.status_code == 200, res.content
            return res.content.decode().strip().splitlines()

        def asked(chain, chosen=None):
            context = ToolContext(
                tenant_id=self.tenant.id, tenant_name="Names Brand", user_id=self.admin.id,
                connection=None, chains=chosen,
            )
            dates = {"start_date": "2026-10-01", "end_date": "2026-10-31"}
            return get_store_performance(context, {**dates, "chain": chain})[0]["stores"]

        assert len(feed("Total Vine")) == 1 + 2
        saved = self._saved("Total Vine", TOTAL_WINE)
        assert sorted(feed("Total Vine")) == sorted(feed(TOTAL_WINE))
        assert len(feed("total vine,Total Wine")) == 1 + 11
        assert asked("Total Vine") == asked(TOTAL_WINE)
        assert {r["chain"] for r in asked("Total Vine")} == {TOTAL_WINE}
        # The same with the page's own filter, saved before the names were combined.
        assert asked(None, ["Total Vine"]) == asked(TOTAL_WINE)
        assert asked("Total Wine", ["Total Vine"]) == asked(TOTAL_WINE)
        assert asked("Spec's", ["Total Vine"]) == []
        self._undo(saved["undoId"])
        cache.clear()
        assert len(feed("Total Vine")) == 1 + 2
        names = ra.accepted_alias_map(self.tenant.id)
        assert rn.current_retailers(["heb", "Target"], names) == ["heb", "Target"]

    # ── undo ──────────────────────────────────────────────────────────

    def test_undo_restores_rows_that_were_waiting_dismissed_or_accepted(self):
        self._seed()
        decided = timezone.now() - timedelta(days=30)
        self._visit("TV Shop", 1)
        self._visit("Total Vine #12", 1, typed=True)
        self._visit("Total Vine #14", 1, typed=True)
        self._alias("Total Vine", "Totally Vine", "proposed", "ai", reason="A typo.")
        self._alias("TV Shop", "Total Vine", "accepted", "rule", decided_by=self.brand_user,
                    decided_at=decided, reason="Checked.")
        self._alias("Total Vine #12", "Vine Place #12", "dismissed", "rule", decided_at=decided)
        self._alias("Total Vine #14", "", "none", "ai")
        rows, shown = self._rows(), self._shown()
        saved = self._saved("Total Vine", TOTAL_WINE)
        assert saved["changed"] == 4
        assert self._shown() == {TOTAL_WINE: 1429, "Spec's": 60}
        assert set(self._accepted().values()) == {
            TOTAL_WINE, f"{TOTAL_WINE} #12", f"{TOTAL_WINE} #14",
        }
        assert self._undo(saved["undoId"])["ok"]
        assert self._rows() == rows
        assert self._shown() == shown
        self._agree()
        assert self._undo(saved["undoId"])["message"] == "That was already undone."
        assert self._undo("not-an-id")["message"] == "There is nothing to undo."

    def test_undo_out_of_order_is_refused(self):
        self._visit("Total Vine", 1)
        self._visit("Corner Shop", 1, times=2)
        self._visit("Joe's Market", 1, times=5)
        first = self._saved("Total Vine", "Corner Shop")
        second = self._saved("Corner Shop", "Joe's Market")
        refused = self._undo(first["undoId"])
        assert (refused["ok"], refused["message"]) == (
            False,
            "These names were changed again after that. Undo the later change first, or "
            "separate the names one by one.",
        )
        assert self._undo(second["undoId"])["ok"]
        assert self._undo(first["undoId"])["ok"]
        assert self._shown() == {"Joe's Market": 5, "Corner Shop": 2, "Total Vine": 1}
        assert not RetailerAlias.objects.exists()

    def test_a_name_spelled_like_an_existing_row_goes_under_it(self):
        self._visit("BEVMAX", 10, times=3)
        self._visit("Total Vine", 5)
        # "Bev Max" is that row to the chain filter, so it is not a new one.
        saved = self._saved("Total Vine", "Bev Max")
        assert (saved["message"], saved["targetEvents"]) == (
            "Total Vine now counts under BEVMAX.", 3,
        )
        assert self._shown() == {"BEVMAX": 35}

    def test_a_location_never_spells_another_retailer(self):
        self._visit("Total Vine", 10, times=2)
        self._visit("Total Vine Tampa", 5, address=TAMPA)
        self._visit("Corner Shop", 20, times=4)
        self._visit("Corner Shop (Tampa)", 1, address=AUSTIN)
        self._visit("Corner Shop Tampa Annex", 1)
        shown = self._shown()
        self._saved("Total Vine", "Corner Shop")
        after = self._shown()
        assert "Total Vine" not in after
        assert sum(after.values()) == sum(shown.values())
        assert after["Corner Shop"] == shown["Corner Shop"] + 25

    def test_separating_another_way_to_write_a_name_leaves_no_second_store(self):
        self._visit("BEVMAX", 10, times=2)
        self._saved("BEVMAX", "BevMax")
        (row,) = RetailerAlias.objects.filter(tenant=self.tenant)
        assert self._separate(str(row.uuid))["ok"]
        row.refresh_from_db()
        assert (row.status, row.canonical_name) == ("none", "")
        assert self._shown() == {"BEVMAX": 20}
        self._agree()

    def test_two_shops_staff_keep_apart_stay_apart_once_separated(self):
        self._visit("Joe's Market", 10, times=3)
        self._visit("Joes Market", 4)
        self._alias("Joes Market", "Joe's Market", "dismissed")
        ra.clear_store_names(self.tenant.id)
        apart = {"Joe's Market": 30, "Joes Market": 4}
        assert self._shown() == apart
        saved = self._saved("Joes Market", "Joe's Market")
        assert self._shown() == {"Joe's Market": 34}
        (row,) = self._names("Joe's Market")["combined"]
        assert self._separate(row["uuid"])["ok"]
        assert self._shown() == apart
        assert "changed again" in self._undo(saved["undoId"])["message"]

    def test_a_name_spark_proposed_still_separates_alone(self):
        self._visit("Spec's", 10, times=3)
        self._visit("Specks", 2)
        self._visit("Specks #4", 3, typed=True)
        self._alias("Specks", "Spec's")
        self._alias("Specks #4", "Spec's #4")
        cache.clear()
        assert self._shown() == {"Spec's": 35}
        names = self._names("Spec's")["combined"]
        assert [n["name"] for n in names] == ["Specks", "Specks #4"]
        uuid = next(n["uuid"] for n in names if n["name"] == "Specks")
        assert self._separate(uuid)["changed"] == 1
        assert self._shown() == {"Spec's": 33, "Specks": 2}

    # ── two people at once ────────────────────────────────────────────

    def test_two_people_saving_at_once(self):
        self._visit("Total Vine", 1)
        self._visit("Spec's", 1, times=4)
        self._visit("Joe's Market", 1, times=5)
        start = threading.Barrier(2)
        answers: dict[str, object] = {}

        def save(target):
            try:
                start.wait(timeout=20)
                answers[target] = rn.combine_names(
                    self.tenant.id, "Total Vine", target, actor=self.admin
                ).message
            except ra.AliasError as exc:
                answers[target] = exc
            finally:
                connections.close_all()

        people = [threading.Thread(target=save, args=(t,)) for t in ("Spec's", "Joe's Market")]
        for person in people:
            person.start()
        for person in people:
            person.join(timeout=60)
        refused = [a for a in answers.values() if isinstance(a, ra.AliasError)]
        assert len(answers) == 2 and len(refused) == 1, answers
        assert "not a retailer of its own any more" in str(refused[0])
        (won,) = [t for t, a in answers.items() if not isinstance(a, ra.AliasError)]
        assert self._accepted() == {"Total Vine": won}
        self._agree()

    # ── saved answers ─────────────────────────────────────────────────

    def test_an_emailed_report_view_follows_the_retailer_it_was_saved_for(self):
        from pilot.models import SavedReportView
        from pilot.saved_views import send_saved_report_view_digest

        self._seed()

        def emailed(chain):
            """The retailers the scheduled email asks the report for."""
            view = SavedReportView(
                tenant=self.tenant, name="Wine", surface=SavedReportView.SURFACE_SHELF_VOICE,
                filters={"range": "90d", "chains": chain, "retailerFilter": "Spec's"},
                export_format=SavedReportView.FORMAT_CSV, recipient_emails="ops@brand.example",
            )
            with mock.patch(
                "recaps.shelf_voice_hub.build_shelf_voice_hub", return_value={}
            ) as hub:
                assert send_saved_report_view_digest(view, dry_run=True)["recipients"]
            return hub.call_args.kwargs["chains"]

        assert emailed("Total Vine") == ["Total Vine", "Spec's"]
        saved = self._combine("Total Vine", TOTAL_WINE)
        assert emailed("Total Vine") == [TOTAL_WINE, "Spec's"]
        assert emailed("total vine, Total Wine & More") == [TOTAL_WINE, "Spec's"]
        self._undo(saved["undoId"])
        assert emailed("Total Vine") == ["Total Vine", "Spec's"]

    def test_a_shared_recap_and_a_repeated_question_do_not_keep_the_old_name(self):
        from brand_chat.service import _repeat_cache_watermark
        from recaps.share_views import _recap_pdf_cache_key

        self._seed()
        recap = rm.Recap.objects.filter(event__retailer__name="Total Vine", event__tenant=self.tenant)[0]

        def keys():
            return (
                _recap_pdf_cache_key("legacy", recap.id, recap),
                _repeat_cache_watermark(self.tenant.id),
            )

        first = keys()
        assert keys() == first
        saved = self._combine("Total Vine", TOTAL_WINE)
        after = keys()
        assert after[0] != first[0] and after[1] != first[1]
        assert _repeat_cache_watermark(self.other.id) == _repeat_cache_watermark(self.other.id)
        self._undo(saved["undoId"])
        assert keys()[0] != after[0] and keys()[1] != after[1]
        # A page kept from before it had a brand still has a key.
        assert _recap_pdf_cache_key("legacy", 1, SimpleNamespace(uuid="u"))

    def test_another_server_copy_sees_the_new_name_without_being_told(self):
        """Another process keeps its own saved answers and is never told: the
        accepted names are part of what it checks."""
        self._seed()
        assert self._shown()["Total Vine"] == 76
        with (
            mock.patch.object(rn, "clear_store_names") as told,
            mock.patch.object(report_cache, "_REPORT_RELEVANT_MODELS", frozenset()),
        ):
            saved = self._combine("Total Vine", TOTAL_WINE)
            assert told.called
            assert self._shown() == {TOTAL_WINE: 1426, "Spec's": 60}
            self._undo(saved["undoId"])
            assert self._shown() == {TOTAL_WINE: 1350, "Total Vine": 76, "Spec's": 60}
        # For how long it trusts its last look, in seconds.
        assert report_cache.REPORT_STAMP_TTL_SECONDS <= 5

    # ── code that writes or matches stored names ──────────────────────

    def test_a_check_in_goes_to_the_retailer_staff_chose(self):
        from ambassadors.checkin_web import resolve_walkin_location

        self._seed()
        rows = dict(em.Retailer.objects.filter(tenant=self.tenant).values_list("name", "id"))

        def stored_on(typed):
            found = resolve_walkin_location(
                self.tenant, store_name=typed, address="9 Oak Ave, Austin, TX 78701"
            )
            return found["retailer_name"], found["retailer_id"]

        vine, wine = ("Total Vine", rows["Total Vine"]), (TOTAL_WINE, rows[TOTAL_WINE])
        assert [stored_on(t) for t in ("Total Vine", "total vine #12")] == [vine, vine]
        saved = self._combine("Total Vine", TOTAL_WINE)
        assert [stored_on(t) for t in ("Total Vine", "total vine #12")] == [wine, wine]
        self._undo(saved["undoId"])
        assert [stored_on(t) for t in ("Total Vine", "total vine #12")] == [vine, vine]
        # A row for that very store is still the one it is filed under.
        twelve = em.Retailer.objects.create(
            name="Total Vine #12", tenant=self.tenant, created_by=self.sys
        )
        saved = self._combine("Total Vine", TOTAL_WINE)
        assert stored_on("Total Vine #12") == ("Total Vine #12", twelve.id)
        # A new name has no row of its own: the store keeps the one it had.
        self._undo(saved["undoId"])
        twelve.delete()
        assert self._combine("Total Vine", "Wine Barn")["ok"]
        assert [stored_on(t) for t in ("Total Vine", "total vine #12")] == [vine, vine]

    def test_a_receipt_from_the_chosen_retailer_is_no_longer_questioned(self):
        from ambassadors.checkin_receipt_ocr import check_store_mismatch

        self._seed()
        shift = em.Event.objects.filter(tenant=self.tenant, retailer__name="Total Vine")[0]

        def questioned(merchant):
            return bool(check_store_mismatch({"merchant": merchant}, event=shift))

        assert questioned("Total Wine & More") and questioned("Target")
        saved = self._combine("Total Vine", TOTAL_WINE)
        assert not questioned("Total Wine & More") and questioned("Target")
        self._undo(saved["undoId"])
        assert questioned("Total Wine & More")

    def test_request_intake_a_sales_file_and_an_import_use_the_chosen_retailer(self):
        from brand_insights.facts import SavedKeys
        from events.request_intake import match_store
        from pilot.imports import resolve_canonical_store
        from pilot.pos import _resolve_pos_store

        self._seed()
        held = list(em.Retailer.objects.filter(tenant=self.tenant).values_list("name", flat=True))

        def read(typed):
            aliases = ra.accepted_alias_map(self.tenant.id, spellings=False)
            sales = _resolve_pos_store(
                tenant=self.tenant, retailer_banner=typed, raw_store_id="", raw_store_name=typed,
                aliases=aliases, address="1 Main St", city="Austin", state_code="TX",
            )
            visit, *_ = resolve_canonical_store(
                tenant=self.tenant, retailer_name=typed, store_number="", external_store_id="",
                aliases=aliases, address="1 Main St", city="Austin", state_code="TX",
            )
            assert visit is not None
            return match_store(typed, held, aliases), sales[0], visit["store_key"]

        before = read("Total Vine")
        assert before == (("Total Vine", ""), "totalvine@1 Main St", "totalvine@1 Main St")
        saved = self._combine("Total Vine", TOTAL_WINE)
        assert read("Total Vine") == (
            (TOTAL_WINE, ""), "totalwineandmore@1 Main St", "totalwineandmore@1 Main St",
        )
        # A numbered store keeps its number; sales keyed before still meet its visits.
        assert read("Total Vine #12")[0] == (TOTAL_WINE, "12")
        keys = SavedKeys(ra.accepted_alias_map(self.tenant.id, spellings=False))
        assert [keys.store(k) for k in ("totalvine@1 Main St", "totalvine#12")] == [
            "totalwineandmore@1 Main St", "totalwineandmore#12",
        ]
        self._undo(saved["undoId"])
        assert read("Total Vine") == before

    # ── the change log ────────────────────────────────────────────────

    def test_the_change_is_logged_for_staff_and_not_for_the_brand(self):
        self._seed()
        saved = self._combine("Total Vine", TOTAL_WINE)
        self._undo(saved["undoId"])
        logs = WorkspaceAuditLog.objects.filter(tenant=self.tenant, category="store_names")
        assert list(logs.order_by("created_at").values_list("action", "summary", "actor")) == [
            ("combine_names", "Total Vine now counts under Total Wine & More.", self.admin.id),
            ("undo_combine_names", "Undone: Total Vine now counts under Total Wine & More.",
             self.admin.id),
        ]

    def test_the_brand_does_not_see_that_log(self):
        document = """
            query Overview($tenantId: ID!) {
              workspaceOverview(tenantId: $tenantId) { auditLogs { category summary } }
            }
        """
        self._seed()
        self._combine("Total Vine", TOTAL_WINE)
        seen = {}
        for user in (self.admin, self.brand_user):
            res = self._ask(document, user)
            assert res.errors is None, res.errors
            logs = res.data["workspaceOverview"]["auditLogs"]
            seen[user.pk] = [log["summary"] for log in logs if log["category"] == "store_names"]
        assert seen == {
            self.admin.pk: ["Total Vine now counts under Total Wine & More."],
            self.brand_user.pk: [],
        }
