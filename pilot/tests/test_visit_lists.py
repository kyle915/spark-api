"""Which visits, decisions and exceptions the website lists for whom.

The stores of ``spark_mcp/tests/test_counted_recaps.py``. The brand's login of
a brand whose recaps Ignite approves reads the visits of the cost page. A
member of a brand that approves its own recaps also keeps the ones that wait
for this, and a partner agency keeps all of its own. Staff read every row.
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from brand_insights.models import BrandInsight
from pilot import actions
from pilot.models import (
    CanonicalVisit,
    FinanceException,
    ProviderAssignment,
    StoreRecommendationAction,
    VisitSubmissionSource,
    WorkspaceMembership,
)
from pilot.permissions import resolve_workspace_access
from pilot.tests.test_milestone1_workspaces_and_isolation import _gql_exec, _make_user
from pilot.workspaces import (
    assign_provider_work,
    create_or_update_provider,
    invite_workspace_member,
    upsert_workspace_membership,
)
from spark_mcp.tests.test_counted_recaps import (
    CLIENT_SPEND,
    COUNTED,
    SPEND,
    STAFF_SPEND,
    Shops,
    _money,
)
from spark_mcp.tests.test_mcp import _mcp_settings, world  # noqa: F401
from tenants.models import User

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

VISITS = """query { canonicalVisits {
  uuid storeLabel samplesDistributed consumersSampled repObservedUnits totalCost
  submissions { samplesDistributed notes } costLines { amount }
} }"""
RECENT = """query { onboardingState {
  stepFirstVisitCompleted firstVisitUuid firstVisitStoreLabel firstVisitStatus
  recentVisits { storeLabel samplesDistributed submissionCount }
} }"""
TOTAL = """query M($start: String, $end: String) {
  brandCostDashboard(groupBy: "store", periodStart: $start, periodEnd: $end) {
    rollups { label knownTotalCost }
  }
}"""
QUEUE = """query { financeExceptionQueue {
  exceptions { storeLabel affectedAmount disputePack { facts } }
} }"""
ACTIONS = """query { storeRecommendationActions {
  storeLabel decisionSnapshotJson outcomeSummaryJson historyLogJson
} }"""

NUMBERS = {"samples_distributed": 60, "consumers_sampled": 50, "rep_observed_units": 12}


@pytest.fixture
def shops(world):  # noqa: F811
    return Shops(world)


@pytest.fixture
def staff(shops):
    return resolve_workspace_access(
        User.objects.get(email="ops@staff.test"), tenant=shops.tenant
    )


@pytest.fixture
def reviewer(shops, staff):
    """A member of a brand that approves its own recaps."""
    user = _make_user("lee@alphabrew.test")
    upsert_workspace_membership(
        staff, target_user=user, workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN
    )
    return user


def _ask(shops, user, query, **variables):
    if isinstance(user, str):
        user = User.objects.get(email=user)
    result = _gql_exec(
        query, user=user, tenant=shops.tenant, variables=variables,
        membership=WorkspaceMembership.objects.filter(user=user).first(),
    )
    assert result.errors is None and result.data is not None, result.errors
    return result.data


def _brand(shops, query, **variables):
    return _ask(shops, "maya@alphabrew.test", query, **variables)


def _staff(shops, query, **variables):
    return _ask(shops, "ops@staff.test", query, **variables)


def _labels(rows) -> set[str]:
    return {row["storeLabel"].removeprefix("Shop ") for row in rows}


def _everything(shops):
    return {state: shops.visit(state, dollars) for state, dollars in SPEND.items()}


# ─── Visits ────────────────────────────────────────────────────────


def test_the_visit_list_adds_up_to_the_cost_page(shops):
    _everything(shops)
    window = {"start": shops.window["start_date"], "end": shops.window["end_date"]}
    for ask, states, spend in (
        (_brand, COUNTED, CLIENT_SPEND), (_staff, SPEND, STAFF_SPEND),
    ):
        visits = ask(shops, VISITS)["canonicalVisits"]
        assert _labels(visits) == set(states)
        assert sum(_money(v["totalCost"]) for v in visits) == spend
        rollups = ask(shops, TOTAL, **window)["brandCostDashboard"]["rollups"]
        assert sum(_money(r["knownTotalCost"]) for r in rollups) == spend
        recent = ask(shops, RECENT)["onboardingState"]["recentVisits"]
        assert _labels(recent) == set(states)


def test_a_brand_that_approves_its_visits_keeps_the_waiting_ones(shops, reviewer):
    _everything(shops)
    states = {*COUNTED, "sent_back"}
    visits = _ask(shops, reviewer, VISITS)["canonicalVisits"]
    assert _labels(visits) == states
    assert sum(_money(v["totalCost"]) for v in visits) == sum(SPEND[s] for s in states)
    waiting = next(v for v in visits if v["storeLabel"] == "Shop sent_back")
    assert waiting["samplesDistributed"] == SPEND["sent_back"]
    assert len(waiting["submissions"]) == 1
    recent = _ask(shops, reviewer, RECENT)["onboardingState"]["recentVisits"]
    assert _labels(recent) == states


def _two_people(shops):
    """One visit, two recaps: the second was sent back."""
    visit = shops.visit("open", 10)
    visit.submissions.update(**NUMBERS)
    VisitSubmissionSource.objects.create(
        tenant=shops.tenant, canonical_visit=visit, notes="Second person",
        custom_recap=shops.recap(visit.event, "sent_back"),
        source_kind=VisitSubmissionSource.KIND_PORTAL_RECAP,
        samples_distributed=1000, consumers_sampled=1000, rep_observed_units=1000,
    )
    CanonicalVisit.objects.filter(pk=visit.pk).update(
        **{field: value + 1000 for field, value in NUMBERS.items()}
    )
    return visit


def test_a_visit_counts_the_recaps_its_reader_may_open(shops, reviewer):
    _two_people(shops)
    for user, extra in (
        ("maya@alphabrew.test", 0), (reviewer, 1000), ("ops@staff.test", 1000),
    ):
        (visit,) = _ask(shops, user, VISITS)["canonicalVisits"]
        assert visit["samplesDistributed"] == 60 + extra
        assert visit["consumersSampled"] == 50 + extra
        assert visit["repObservedUnits"] == 12 + extra
        assert len(visit["submissions"]) == (2 if extra else 1)
        assert ("Second person" in str(visit)) is bool(extra)
        (recent,) = _ask(shops, user, RECENT)["onboardingState"]["recentVisits"]
        assert recent["samplesDistributed"] == 60 + extra
        assert recent["submissionCount"] == (2 if extra else 1)


def test_the_first_visit_is_named_when_it_is_on_the_list(shops, reviewer):
    visit = shops.visit("sent_back", 40)
    for user, named in (
        ("maya@alphabrew.test", False), (reviewer, True), ("ops@staff.test", True),
    ):
        state = _ask(shops, user, RECENT)["onboardingState"]
        assert state["stepFirstVisitCompleted"] is True
        assert state["firstVisitUuid"] == (str(visit.uuid) if named else None)
        assert state["firstVisitStoreLabel"] == ("Shop sent_back" if named else None)
        assert bool(state["firstVisitStatus"]) is named


def test_a_partner_agency_keeps_its_own_visits(shops, staff):
    """Approved or not, and never the visits of somebody else."""
    provider = create_or_update_provider(
        staff, name="FieldPulse", contact_email="ops@fieldpulse.test"
    )
    manager = _make_user("sam@fieldpulse.test")
    invite_workspace_member(
        staff, email=manager.email, provider=provider,
        workspace_role=WorkspaceMembership.ROLE_PROVIDER_MANAGER,
    )
    visits = _everything(shops)
    own = set(SPEND) - {"no_recap"}
    for state in own:
        visits[state].submissions.update(provider=provider, samples_distributed=5)
        assign_provider_work(
            staff, provider=provider, canonical_visit=visits[state],
            scope_type=ProviderAssignment.SCOPE_VISIT,
        )
    listed = _ask(shops, manager, VISITS)["canonicalVisits"]
    assert _labels(listed) == own
    for visit in listed:
        assert visit["samplesDistributed"] == SPEND[visit["storeLabel"][5:]]
        assert [s["samplesDistributed"] for s in visit["submissions"]] == [5]
        assert visit["totalCost"] is None and visit["costLines"] == []
    recent = _ask(shops, manager, RECENT)["onboardingState"]["recentVisits"]
    assert _labels(recent) == own


def test_the_lists_do_not_query_per_visit(shops):
    def queries(query):
        _brand(shops, query)
        with CaptureQueriesContext(connection) as seen:
            _brand(shops, query)
        assert len(seen)
        return len(seen)

    for state in COUNTED:
        shops.visit(state, 10)
    _two_people(shops)
    before = [queries(q) for q in (VISITS, RECENT, QUEUE)]
    for _ in range(3):
        _two_people(shops)
    assert [queries(q) for q in (VISITS, RECENT, QUEUE)] == before


# ─── The finance queue ─────────────────────────────────────────────


def test_the_queue_is_about_visits_on_the_list(shops, reviewer):
    for state, visit in _everything(shops).items():
        FinanceException.objects.create(
            tenant=shops.tenant, canonical_visit=visit,
            exception_type="missing_rate", dedupe_key=f"visit:{state}",
            explanation="No rate.", affected_amount=Decimal(SPEND[state]),
        )
    # A receipt of a second recap at a visit that is on the list.
    second = _two_people(shops)
    line = second.cost_lines.get()
    waiting = second.event.custom_recap.get(approved=False)
    line.source_reference = line.source_reference.rsplit(":", 1)[0] + f":{waiting.pk}"
    line.save()
    FinanceException.objects.create(
        tenant=shops.tenant, canonical_visit=second, cost_line=line,
        exception_type="missing_proof", dedupe_key="line", explanation="No proof.",
        affected_amount=Decimal("7000"),
    )
    for user, states, extra in (
        ("maya@alphabrew.test", COUNTED, False),
        (reviewer, {*COUNTED, "sent_back"}, True),
        ("ops@staff.test", SPEND, True),
    ):
        rows = _ask(shops, user, QUEUE)["financeExceptionQueue"]["exceptions"]
        assert _labels(rows) == set(states)
        amounts = {_money(r["affectedAmount"]) for r in rows}
        assert amounts == {_money(SPEND[s]) for s in states} | (
            {Decimal("7000.00")} if extra else set()
        )


# ─── Saved store decisions ─────────────────────────────────────────


@pytest.fixture
def finding(shops):
    return BrandInsight.objects.create(
        tenant=shops.tenant, kind="store", code="best_store",
        scope_key="store:shop-open", subject="Shop open", body="Shop open sells.",
        template="Shop open sells.", generated_at=shops.when,
        period_start=shops.today - timedelta(days=30), period_end=shops.today,
        status=BrandInsight.STATUS_PUBLISHED,
    )


def _saved(shops, user):
    (row,) = _ask(shops, user, ACTIONS)["storeRecommendationActions"]
    return (
        json.loads(row["decisionSnapshotJson"]),
        json.loads(row["outcomeSummaryJson"]),
        json.loads(row["historyLogJson"]),
    )


def _unsigned(history):
    """The entries without who made them: a brand reads staff by short name."""
    return [{k: v for k, v in entry.items() if k != "actor"} for entry in history]


def test_the_evidence_of_a_decision_is_for_staff(shops, staff, finding, reviewer):
    _two_people(shops)
    actions.create_store_recommendation_action(
        staff, finding_id=str(finding.id), action_type="hold",
        hold_reason="Wait for stock", next_review_date=shops.today,
    )
    stored = StoreRecommendationAction.objects.get()
    assert stored.decision_snapshot["evidence_at_decision"]["rep_observed_units"] == 1012
    assert _saved(shops, "ops@staff.test") == (
        stored.decision_snapshot, stored.outcome_summary, stored.history_log
    )
    for user in ("maya@alphabrew.test", reviewer):
        decision, outcome, history = _saved(shops, user)
        assert "evidence_at_decision" not in decision
        assert "1012" not in json.dumps([decision, outcome, history])
        assert decision["store_label"] == "Shop open"
        assert _unsigned(history) == _unsigned(stored.history_log)


@pytest.mark.parametrize(
    ("first", "last", "shown"), [("Olive", "Operator", "Olive O."), ("", "", "Ignite team")]
)
def test_a_saved_record_names_staff_as_the_owner_is_named(
    shops, staff, finding, reviewer, first, last, shown
):
    User.objects.filter(pk=staff.user.pk).update(first_name=first, last_name=last)
    actions.create_store_recommendation_action(
        staff, finding_id=str(finding.id), action_type="hold",
        hold_reason="Wait for stock", next_review_date=shops.today,
        owner_user_id=staff.user.pk,
    )
    action = StoreRecommendationAction.objects.get()
    left = {**action.history_log[0], "actor": "gone@igniteproductions.co"}
    theirs = {**action.history_log[0], "actor": reviewer.email}
    action.history_log = [*action.history_log, left, theirs]
    action.save()

    def names(user):
        (row,) = _ask(
            shops, user, "query { storeRecommendationActions { ownerEmail historyLogJson } }"
        )["storeRecommendationActions"]
        return row["ownerEmail"], [e["actor"] for e in json.loads(row["historyLogJson"])]

    email = staff.user.email
    assert names(email) == (email, [email, left["actor"], reviewer.email])
    for user in ("maya@alphabrew.test", reviewer):
        assert names(user) == (shown, [shown, "Ignite team", reviewer.email])


def _returned(shops, staff, finding, state):
    """A return visit that staff completed, and the recap it was linked to."""
    actions.create_store_recommendation_action(
        staff, finding_id=str(finding.id), action_type="rebook",
        target_date=shops.day,
    )
    action = StoreRecommendationAction.objects.get()
    recap = shops.recap(action.outcome_visit.event, state)
    if state == "off_dashboard":
        recap.event.exclude_from_dashboard = True
        recap.event.save()
    actions.complete_rebook_return_visit(
        staff, action_uuid=str(action.uuid), custom_recap_id=recap.pk,
        notes="Sold well", **NUMBERS,
    )
    action.refresh_from_db()
    if state == "removed":
        recap.delete()
    return action


@pytest.mark.parametrize(
    "state", ["open", "sent_back", "archived", "off_dashboard", "removed"]
)
def test_the_result_of_a_return_visit(shops, staff, finding, reviewer, state):
    stored = _returned(shops, staff, finding, state)
    assert stored.outcome_summary["samples_distributed"] == 60
    assert stored.history_log[-1]["rep_observed_units"] == 12
    for user, opens in (
        ("ops@staff.test", True),
        ("maya@alphabrew.test", state == "open"),
        (reviewer, state in ("open", "sent_back")),
    ):
        _decision, outcome, history = _saved(shops, user)
        assert [entry["event"] for entry in history] == [
            entry["event"] for entry in stored.history_log
        ]
        assert outcome["completed_at"] == stored.outcome_summary["completed_at"]
        if opens:
            assert outcome == stored.outcome_summary
            assert _unsigned(history) == _unsigned(stored.history_log)
        else:
            assert not {*NUMBERS, "notes"} & {*outcome, *history[-1]}


def test_the_result_of_a_visit_with_two_recaps(shops, staff, finding):
    """The numbers are the visit's own, as its reader counts them."""
    action = _returned(shops, staff, finding, "open")
    visit = action.outcome_visit
    for state, numbers in (("open", 20), ("sent_back", 40)):
        VisitSubmissionSource.objects.create(
            tenant=shops.tenant, canonical_visit=visit,
            custom_recap=shops.recap(visit.event, state),
            source_kind=VisitSubmissionSource.KIND_PORTAL_RECAP,
            samples_distributed=numbers,
        )
    _decision, outcome, history = _saved(shops, "maya@alphabrew.test")
    assert outcome["samples_distributed"] == 20
    assert "notes" not in outcome
    assert _saved(shops, "ops@staff.test")[1] == action.outcome_summary
    assert _unsigned(history)[0] == _unsigned(action.history_log)[0]


def test_saved_decisions_are_read_together(shops, staff, finding):
    def queries():
        with CaptureQueriesContext(connection) as seen:
            _brand(shops, ACTIONS)
        assert len(seen)
        return len(seen)

    first = _returned(shops, staff, finding, "sent_back")
    _brand(shops, ACTIONS)
    before = queries()
    for i in range(3):
        event = shops.event(f"more {i}")
        visit = CanonicalVisit.objects.create(
            tenant=shops.tenant, event=event, store_key=f"more-{i}",
            store_label=f"More {i}", visit_date=shops.day,
        )
        first.pk, first.uuid = None, uuid4()
        first.outcome_visit, first.outcome_recap = visit, shops.recap(event, "open")
        first.idempotency_key = f"more-{i}"
        first.save()
    assert queries() == before
