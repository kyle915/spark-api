"""Pure unit & Strawberry schema parity tests for the Multi-Channel Plans Campaign Hub."""

from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from graphql import GraphQLError

from events.activation_plans import (
    PLAN_CHANNELS,
    PLAN_CHANNEL_ORDER,
    PLAN_CHANNEL_REQUEST_TYPE_NAMES,
    _clean_channels,
    _clean_stage,
    _clean_tags,
    _is_drop_only_stop,
    _local_to_utc,
    _merge_tracking_note,
    _parse_budget,
    _parse_hhmm,
    _parse_int_cases,
    _parse_money_float,
    _utc_to_local,
    _valid_lat_lng,
    _week_monday_iso,
    classify_request_channel,
)


def test_channel_constants_cover_all_four_activation_channels():
    assert PLAN_CHANNEL_ORDER == (
        "retail",
        "event_activation",
        "field_sampling",
        "product_seeding",
    )
    for ch in PLAN_CHANNEL_ORDER:
        assert ch in PLAN_CHANNELS
        assert ch in PLAN_CHANNEL_REQUEST_TYPE_NAMES


def test_clean_channels_normalizes_aliases_and_preserves_canonical_order():
    assert _clean_channels(
        ["case_drops", "field", "events", "retail_sampling", "seeding", "unknown"]
    ) == ["retail", "event_activation", "field_sampling", "product_seeding"]
    assert _clean_channels(["product-seeding", "Event Activations"]) == [
        "event_activation",
        "product_seeding",
    ]
    assert _clean_channels(None) == []
    assert _clean_channels([]) == []


def test_clean_stage_validates_lifecycle_values():
    assert _clean_stage(None) == "active"
    assert _clean_stage("", default="proposed") == "proposed"
    assert _clean_stage("DRAFT") == "draft"
    assert _clean_stage("proposed") == "proposed"
    assert _clean_stage("completed") == "completed"
    with pytest.raises(GraphQLError):
        _clean_stage("archived")


def test_clean_tags_dedupes_case_insensitively():
    assert _clean_tags(["Whole Foods", "whole foods", "  HEB  ", ""]) == [
        "Whole Foods",
        "HEB",
    ]


def test_parse_budget_and_money_and_cases():
    assert _parse_budget(None) is None
    assert _parse_budget(12500.5) == Decimal("12500.50")
    assert _parse_budget(0) == Decimal("0.00")
    with pytest.raises(GraphQLError):
        _parse_budget(-10)

    assert _parse_int_cases("5 cases") == 5
    assert _parse_int_cases("12") == 12
    assert _parse_int_cases(3) == 3
    assert _parse_int_cases(None) == 0
    assert _parse_int_cases("none") == 0

    assert _parse_money_float("$1,250.75") == 1250.75
    assert _parse_money_float(Decimal("42.50")) == 42.5
    assert _parse_money_float("-15") == 0.0
    assert _parse_money_float(None) == 0.0


def test_classify_request_channel_all_four_channels():
    assert classify_request_channel("Retail Sampling") == "retail"
    assert classify_request_channel("In-Store Demo") == "retail"
    assert classify_request_channel("Event Activation") == "event_activation"
    assert classify_request_channel("Festival Sponsorship") == "event_activation"
    assert classify_request_channel("On-Premise Night") == "event_activation"
    assert classify_request_channel("Field Sampling") == "field_sampling"
    assert classify_request_channel("Guerilla Street Team") == "field_sampling"
    assert classify_request_channel("Product Seeding / Case Drop") == "product_seeding"
    assert classify_request_channel("Office Case Drop") == "product_seeding"
    assert classify_request_channel("Influencer Seeding") == "product_seeding"
    # Fallback to product_seeding when cases_to_be_shipped is set on an unclassified type
    assert classify_request_channel("Custom Drop", cases_to_be_shipped="4") == "product_seeding"
    assert classify_request_channel(None, cases_to_be_shipped="6 cases") == "product_seeding"
    assert classify_request_channel(None, cases_to_be_shipped=None) == "retail"


def test_time_and_week_helpers():
    assert _parse_hhmm("09:30", datetime.time(12, 0)) == datetime.time(9, 30)
    assert _parse_hhmm(None, datetime.time(12, 0)) == datetime.time(12, 0)
    with pytest.raises(GraphQLError):
        _parse_hhmm("25:00", datetime.time(12, 0))

    utc_dt = _local_to_utc(
        datetime.date(2026, 7, 15),
        datetime.time(12, 0),
        None,
        state_code="CA",
    )
    assert utc_dt.tzinfo == datetime.timezone.utc
    assert utc_dt.hour == 20  # UTC-8 -> 12:00 local is 20:00 UTC

    local_back = _utc_to_local(utc_dt, None, state_code="CA")
    assert local_back is not None
    assert local_back.date() == datetime.date(2026, 7, 15)
    assert local_back.time() == datetime.time(12, 0)
    assert _utc_to_local(None, None, state_code="CA") is None

    # Wednesday 2026-07-15 -> Monday 2026-07-13
    assert _week_monday_iso(datetime.date(2026, 7, 15)) == "2026-07-13"


def test_strawberry_schema_exposes_campaign_hub_fields_and_matches_sdl_file():
    from config.schema_client import schema_clients

    live_sdl = schema_clients.as_str()
    for needle in (
        "type ActivationPlanOutcomeSummary",
        "type ActivationPlanChannelCount",
        "type ActivationPlanResultsType",
        "type ActivationPlanResultsKpis",
        "type ActivationPlanChannelBreakdown",
        "input AddPlanActivationInput",
        "type AddPlanActivationResponse",
        "input PlanStopDraftInput",
        "input BulkAddPlanActivationsInput",
        "type BulkAddPlanActivationsResponse",
        "input UpdatePlanStopInput",
        "type UpdatePlanStopResponse",
        "input ApprovePlanPendingRequestsInput",
        "type ApprovePlanPendingRequestsResponse",
        "activationPlanResults(id: ID = null, uuid: String = null): ActivationPlanResultsType",
        "addPlanActivation(input: AddPlanActivationInput!): AddPlanActivationResponse!",
        "bulkAddPlanActivations(input: BulkAddPlanActivationsInput!): BulkAddPlanActivationsResponse!",
        "updatePlanStop(input: UpdatePlanStopInput!): UpdatePlanStopResponse!",
        "approvePlanPendingRequests(input: ApprovePlanPendingRequestsInput!): ApprovePlanPendingRequestsResponse!",
        "lat: Float = null",
        "lng: Float = null",
        "loadInTime: String = null",
        "eventAssetsNeeded: String = null",
        "additionalTeamDetails: String = null",
        "activationTypes: [String!]!",
        "targetCases: Int",
        "budgetDollars: Float",
        "focusRetailers: [String!]!",
        "focusSkus: [String!]!",
        "activationPlanId: ID = null",
    ):
        assert needle in live_sdl, f"Missing from live Strawberry schema: {needle}"

    schema_file = Path(__file__).resolve().parents[2] / "schema_clients.graphql"
    committed_sdl = schema_file.read_text(encoding="utf-8")
    for needle in (
        "type ActivationPlanOutcomeSummary",
        "type ActivationPlanResultsType",
        "input AddPlanActivationInput",
        "input BulkAddPlanActivationsInput",
        "input UpdatePlanStopInput",
        "input ApprovePlanPendingRequestsInput",
        "activationPlanResults(id: ID = null, uuid: String = null): ActivationPlanResultsType",
        "addPlanActivation(input: AddPlanActivationInput!): AddPlanActivationResponse!",
        "bulkAddPlanActivations(input: BulkAddPlanActivationsInput!): BulkAddPlanActivationsResponse!",
        "updatePlanStop(input: UpdatePlanStopInput!): UpdatePlanStopResponse!",
        "approvePlanPendingRequests(input: ApprovePlanPendingRequestsInput!): ApprovePlanPendingRequestsResponse!",
        "activationTypes: [String!]!",
        "targetCases: Int",
        "budgetDollars: Float",
        "loadInTime: String = null",
        "eventAssetsNeeded: String = null",
        "additionalTeamDetails: String = null",
    ):
        assert needle in committed_sdl, f"Missing from schema_clients.graphql: {needle}"


def test_activation_plan_type_legacy_init_and_non_null_sdl():
    import strawberry
    from config.schema_client import schema_clients
    from events.activation_plans import ActivationPlanType

    minimal = ActivationPlanType(
        id=strawberry.ID("1"),
        uuid="u-1",
        name="Minimal Plan",
        concept_brief="",
        start_date=None,
        end_date=None,
        markets=[],
    )
    assert minimal.activation_types == []
    assert minimal.stage == "active"
    assert minimal.request_count == 0
    assert minimal.pipeline.planned == 0
    assert minimal.outcomes.consumers_sampled == 0

    live_sdl = schema_clients.as_str()
    for line in (
        "activationTypes: [String!]!",
        "stage: String!",
        "requestCount: Int!",
        "pipeline: ActivationPlanPipeline!",
        "outcomes: ActivationPlanOutcomeSummary!",
    ):
        assert line in live_sdl, f"Expected non-null field in live SDL: {line}"


def test_plan_results_reverse_relation_accessors_match_django_models():
    from events import models as em
    from recaps import models as rm

    checks = [
        (em.Request, {"event_set", "request_product"}),
        (em.Event, {"recaps", "custom_recap"}),
        (rm.Recap, {"recap_files", "product_samples"}),
        (rm.CustomRecap, {"custom_recap_files", "custom_recap_product_sample"}),
    ]
    for model_cls, expected in checks:
        accessors = {
            f.get_accessor_name()
            for f in model_cls._meta.get_fields()
            if hasattr(f, "get_accessor_name")
        }
        missing = expected - accessors
        assert not missing, f"{model_cls.__name__} missing reverse relations: {missing}"


def test_drop_only_detection_tracking_notes_and_lat_lng_validation():
    assert _is_drop_only_stop("product_seeding", None) is True
    assert _is_drop_only_stop("product_seeding", 0) is True
    assert _is_drop_only_stop("product_seeding", 1) is False
    assert _is_drop_only_stop("retail", None) is False
    assert _is_drop_only_stop("retail", 0) is False
    assert _is_drop_only_stop("event_activation", None) is False

    assert _merge_tracking_note(None, "1Z999AA1") == "[Tracking: 1Z999AA1]"
    assert (
        _merge_tracking_note("Leave at receiving dock", "UPS 1Z999")
        == "Leave at receiving dock\n[Tracking: UPS 1Z999]"
    )
    assert (
        _merge_tracking_note(
            "Leave at receiving dock\n[Tracking: OLD-1]", "NEW-2"
        )
        == "Leave at receiving dock\n[Tracking: NEW-2]"
    )
    assert (
        _merge_tracking_note("Leave at receiving dock\n[Tracking: NEW-2]", "")
        == "Leave at receiving dock"
    )
    assert _merge_tracking_note("[Tracking: ONLY]", "") is None

    assert _valid_lat_lng(30.2672, -97.7431) == [30.2672, -97.7431]
    assert _valid_lat_lng(0.0, 0.0) == []
    assert _valid_lat_lng(95.0, -97.0) == []
    assert _valid_lat_lng(30.0, None) == []


def test_event_update_query_for_plan_stop_compiles_without_deleted_at():
    """Guard against referencing nonexistent Event.deleted_at during stop updates."""
    from events import models as em

    qs = em.Event.objects.filter(request_id=1)
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "request_id" in sql
    assert "deleted_at" not in sql
