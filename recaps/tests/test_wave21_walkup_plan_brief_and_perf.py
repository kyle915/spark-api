"""Wave 21 backend tests: walk-up wrong-store hijack fixes, activation plan AI brief, and ASGI/cache speed sweep."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import inspect
import json
from datetime import date, datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import RequestFactory

from events import activation_plans, checkin_views, jump_search, live_board, plan_results, pnl
from events import queries as event_queries
from events import staffing_board
from billing import queries as billing_queries
from billing import schema as billing_schema
from inventory import schema as inventory_schema
from inventory import service as inventory_service
from jobboard.checkin import booked_event_for, public_gig
from jobboard.gigs import Gig
from pilot import schema as pilot_schema
from receipts import queries as receipts_queries
from recaps import ai_report_briefs, field_sampling_report, queries as recap_queries, report_cache, report_types
from recaps import tenant_overview
from utils.ai_text import AiUnavailable


def _make_booking(event):
    return SimpleNamespace(event=event)


def _make_event(
    *,
    event_id: int,
    name: str,
    address: str,
    on_date: date,
    lat: float | None = None,
    lng: float | None = None,
):
    dt = datetime(on_date.year, on_date.month, on_date.day, 17, 0, tzinfo=dt_timezone.utc)
    location = (
        SimpleNamespace(latitude=lat, longitude=lng)
        if lat is not None and lng is not None
        else None
    )
    return SimpleNamespace(
        id=event_id,
        pk=event_id,
        name=name,
        address=address,
        start_time=dt,
        end_time=datetime(on_date.year, on_date.month, on_date.day, 21, 0, tzinfo=dt_timezone.utc),
        date=dt,
        request_id=None,
        request=None,
        event_type_id=10,
        event_type=SimpleNamespace(id=10, name="Retail Sampling"),
        timezone=None,
        state=SimpleNamespace(code="AZ"),
        location=location,
        coordinates=None,
    )


def test_booked_event_for_does_not_hijack_different_store_address_or_gps():
    on_day = date(2026, 12, 10)
    phoenix_ev = _make_event(
        event_id=101,
        name="Circle K Phoenix",
        address="15201 N 40th St, Phoenix, AZ 85032",
        on_date=on_day,
        lat=33.6122,
        lng=-111.9955,
    )
    chandler_gps = (33.3528, -111.8765)

    qs = MagicMock()
    qs.select_related.return_value.order_by.return_value = [_make_booking(phoenix_ev)]

    with patch("jobboard.checkin.JobBoardBooking.objects.filter", return_value=qs):
        # Blank address and no GPS still resumes single booking
        resumed = booked_event_for(
            ambassador=SimpleNamespace(id=1),
            tenant=SimpleNamespace(id=7),
            on_date=on_day,
            address="",
        )
        assert resumed is phoenix_ev

        # Explicit different store address must NOT hijack onto Phoenix booking
        hijacked = booked_event_for(
            ambassador=SimpleNamespace(id=1),
            tenant=SimpleNamespace(id=7),
            on_date=on_day,
            address="3033 N Dobson Rd, Chandler, AZ 85224",
            gps_coords=chandler_gps,
        )
        assert hijacked is None

        # Blank address with GPS 19 miles away must NOT hijack onto Phoenix booking
        far_blank = booked_event_for(
            ambassador=SimpleNamespace(id=1),
            tenant=SimpleNamespace(id=7),
            on_date=on_day,
            address="",
            gps_coords=chandler_gps,
        )
        assert far_blank is None

        # Matching address or nearby GPS returns Phoenix booking
        matched_addr = booked_event_for(
            ambassador=SimpleNamespace(id=1),
            tenant=SimpleNamespace(id=7),
            on_date=on_day,
            address="15201 N 40th St, Phoenix, AZ",
        )
        assert matched_addr is phoenix_ev

        matched_gps = booked_event_for(
            ambassador=SimpleNamespace(id=1),
            tenant=SimpleNamespace(id=7),
            on_date=on_day,
            address="",
            gps_coords=(33.6125, -111.9952),
        )
        assert matched_gps is phoenix_ev


def test_public_gig_never_exposes_address_and_rounds_optional_coords():
    on_day = date(2026, 12, 10)
    ev_with_coords = _make_event(
        event_id=201,
        name="Circle K Chandler",
        address="3033 N Dobson Rd, Chandler, AZ 85224",
        on_date=on_day,
        lat=33.353149,
        lng=-111.876281,
    )
    plan = SimpleNamespace(
        name="Circle K Chandler",
        address="3033 N Dobson Rd, Chandler, AZ 85224",
        market="Phoenix, AZ",
        activity="retail_sampling",
        start_time=ev_with_coords.start_time,
        end_time=ev_with_coords.end_time,
        timezone=None,
        state=SimpleNamespace(code="AZ"),
    )
    gig_coords = Gig(event=ev_with_coords, plan=plan, override=None, booked=0)
    payload = public_gig(gig_coords)
    assert "address" not in payload
    assert "3033 N Dobson" not in json.dumps(payload)
    assert payload["lat"] == 33.353
    assert payload["lng"] == -111.876

    ev_no_coords = _make_event(
        event_id=202,
        name="Total Wine Scottsdale",
        address="16255 N Scottsdale Rd, Scottsdale, AZ 85254",
        on_date=on_day,
    )
    gig_no_coords = Gig(event=ev_no_coords, plan=plan, override=None, booked=0)
    payload_no_coords = public_gig(gig_no_coords)
    assert "address" not in payload_no_coords
    assert "lat" not in payload_no_coords
    assert "lng" not in payload_no_coords


def test_public_checkin_identify_force_new_store_and_gps_conflict_bypass_open_shift():
    rf = RequestFactory()
    tenant = SimpleNamespace(id=9, name="American Ice")
    amb = SimpleNamespace(id=42, user=SimpleNamespace(id=420))
    phoenix_ev = _make_event(
        event_id=501,
        name="Circle K Phoenix",
        address="15201 N 40th St, Phoenix, AZ 85032",
        on_date=date(2026, 12, 10),
        lat=33.6122,
        lng=-111.9955,
    )
    chandler_ev = _make_event(
        event_id=502,
        name="Circle K Chandler",
        address="3033 N Dobson Rd, Chandler, AZ 85224",
        on_date=date(2026, 12, 10),
        lat=33.3531,
        lng=-111.8762,
    )

    def _run_identify(body: dict, *, open_hit=(amb, phoenix_ev)):
        req = rf.post(
            "/api/public/checkin/AI-CODE/identify",
            data=json.dumps(body),
            content_type="application/json",
        )
        with ExitStack() as stack:
            stack.enter_context(patch.object(checkin_views, "_over_limit", return_value=False))
            stack.enter_context(patch.object(checkin_views.checkin_web, "resolve_checkin_target", return_value=("tenant", tenant)))
            stack.enter_context(patch.object(checkin_views.checkin_web, "is_recap_only_code", return_value=False))
            stack.enter_context(patch.object(checkin_views.checkin_web, "is_third_party_code", return_value=False))
            stack.enter_context(patch.object(checkin_views.checkin_web, "is_us_phone", return_value=True))
            stack.enter_context(patch.object(checkin_views.checkin_web, "open_shift_for_phone", return_value=open_hit))
            stack.enter_context(patch.object(checkin_views.checkin_web, "same_name_other_phone_hint", return_value=None))
            stack.enter_context(patch.object(checkin_views.checkin_web, "get_or_create_checkin_ambassador", return_value=(amb, False)))
            stack.enter_context(patch.object(checkin_views, "booked_event_for", return_value=None))
            stack.enter_context(patch.object(checkin_views, "_plan_gig_event", return_value=(None, None)))
            stack.enter_context(patch.object(checkin_views.checkin_web, "resolve_checkin_event_type", return_value=None))
            stack.enter_context(patch.object(checkin_views.checkin_web, "selectable_event_types", return_value=[]))
            stack.enter_context(patch.object(checkin_views.checkin_web, "tenant_location_mode", return_value="address"))
            stack.enter_context(patch.object(checkin_views.checkin_web, "is_product_seeding_event_type", return_value=False))
            stack.enter_context(patch.object(checkin_views.checkin_web, "existing_shift_event_for", return_value=None))
            stack.enter_context(patch.object(checkin_views.checkin_web, "store_name_required", return_value=False))
            mock_create = stack.enter_context(patch.object(checkin_views.checkin_web, "find_or_create_walkin_event", return_value=(chandler_ev, True)))
            stack.enter_context(patch.object(checkin_views.checkin_web, "ensure_walkup_booking", return_value=(SimpleNamespace(uuid="ae-1"), True)))
            stack.enter_context(patch.object(checkin_views, "make_checkin_session_token", return_value="tok-1"))
            stack.enter_context(patch.object(checkin_views.checkin_web, "build_public_context", side_effect=lambda ev, a: {"eventId": ev.id}))
            stack.enter_context(patch.object(checkin_views.checkin_web, "unfiled_shifts_for", return_value=[]))
            stack.enter_context(patch.object(checkin_views, "_stamp_recap_only"))
            resp = asyncio.run(checkin_views.public_checkin_identify(req, "AI-CODE"))
            return resp.status_code, json.loads(resp.content), mock_create.called

    # 1. forceNewStore=True bypasses Phoenix open shift and creates/joins Chandler
    status, data, created = _run_identify(
        {
            "firstName": "Jamie",
            "lastName": "Ray",
            "phone": "4805551234",
            "eventDate": "2026-12-10",
            "address": "3033 N Dobson Rd, Chandler, AZ 85224",
            "forceNewStore": True,
        }
    )
    assert status == 200
    assert data["eventId"] == 502
    assert created is True

    # 2. Conflicting address + GPS >0.75 mi away bypasses Phoenix open shift
    status, data, created = _run_identify(
        {
            "firstName": "Jamie",
            "lastName": "Ray",
            "phone": "4805551234",
            "eventDate": "2026-12-10",
            "address": "3033 N Dobson Rd, Chandler, AZ 85224",
            "latitude": 33.3528,
            "longitude": -111.8765,
        }
    )
    assert status == 200
    assert data["eventId"] == 502
    assert created is True

    # 3. Same-store re-identify (or resumeOnly) still resumes Phoenix open shift
    status, data, created = _run_identify(
        {
            "firstName": "Jamie",
            "lastName": "Ray",
            "phone": "4805551234",
            "eventDate": "2026-12-10",
            "address": "15201 N 40th St, Phoenix, AZ 85032",
        }
    )
    assert status == 200
    assert data["eventId"] == 501
    assert created is False


def test_activation_plan_brief_grounding_caching_and_fallback():
    summary_payload = {
        "pacing": {"planned": 18, "approved": 15, "verified": 12},
        "kpis": {
            "consumers_sampled": 1440,
            "units_sold": 432,
            "conversion_pct": 30.0,
        },
        "top_markets": [{"market": "Phoenix, AZ", "planned": 10, "verified": 8, "samples": 900, "units_sold": 290}],
        "top_venues": [{"venue": "Circle K Chandler", "city": "Chandler", "state": "AZ", "visits": 4, "consumers_sampled": 457, "units_sold": 160, "conversion_pct": 35.0}],
        "top_skus": [{"name": "Arctic Berry", "samples": 800, "visits": 8}],
    }
    report_cache.bump_tenant_report_cache(77)

    with patch.object(
        ai_report_briefs,
        "generate_json",
        return_value={
            "headline": "Southwest Push hits 30.0% conversion across 12 verified stops",
            "summary": "1,440 shoppers sampled and 432 units sold with 18 of 24 stops planned.",
            "bullets": [
                "Phoenix, AZ leads with 290 units sold across 8 verified stops.",
                "Schedule 6 additional stops to reach the 24-event target.",
            ],
        },
    ) as mock_gen:
        first = ai_report_briefs.generate_activation_plan_brief(
            tenant_id=77,
            plan_id=314,
            plan_title="Q4 Southwest Retail Push",
            status="ACTIVE",
            target_events=24,
            summary_payload=summary_payload,
        )
        second = ai_report_briefs.generate_activation_plan_brief(
            tenant_id=77,
            plan_id=314,
            plan_title="Q4 Southwest Retail Push",
            status="ACTIVE",
            target_events=24,
            summary_payload=summary_payload,
        )
        assert first["ok"] is True
        assert first["headline"] == second["headline"]
        assert mock_gen.call_count == 1  # Second call served from cached_tenant_report

    # After cache bump + AI outage, deterministic fallback stays grounded
    report_cache.bump_tenant_report_cache(77)
    with patch.object(ai_report_briefs, "generate_json", side_effect=AiUnavailable("no key")):
        fallback = ai_report_briefs.generate_activation_plan_brief(
            tenant_id=77,
            plan_id=314,
            plan_title="Q4 Southwest Retail Push",
            status="ACTIVE",
            target_events=24,
            summary_payload=summary_payload,
        )
        assert fallback["ok"] is True
        assert fallback["headline"]
        assert fallback["summary"]


def test_inventory_cache_invalidation_and_offthread_resolvers():
    for model_name in ("StorageStockItem", "InventoryMovement", "AmbassadorSampleKit"):
        assert model_name in report_cache._REPORT_RELEVANT_MODELS

    movement_via_stock = SimpleNamespace(
        stock_item=SimpleNamespace(tenant_id=88),
        kit=None,
    )
    assert report_cache._resolve_instance_tenant_id(object, movement_via_stock) == 88

    movement_via_kit = SimpleNamespace(
        stock_item=None,
        kit=SimpleNamespace(tenant_id=91),
    )
    assert report_cache._resolve_instance_tenant_id(object, movement_via_kit) == 91

    # Verify heavy read/AI resolvers use run_offthread instead of thread-sensitive sync_to_async
    assert "run_offthread" in inspect.getsource(report_types.FieldSamplingReportMutations.generate_field_sampling_callout_summary)
    assert "run_offthread" in inspect.getsource(activation_plans.ActivationPlanQueries.activation_plan_ai_brief)
    assert "run_offthread" in inspect.getsource(inventory_schema.InventoryQueries.inventory_workspace)
    assert "run_offthread" in inspect.getsource(billing_schema.BillingQueryClient.unbilled_revenue_rollup)
    assert "run_offthread" in inspect.getsource(billing_queries.BillingQueries.invoices)
    assert "run_offthread" in inspect.getsource(receipts_queries.ReceiptQueries.receipt_campaign_analytics)
    assert "run_offthread" in inspect.getsource(live_board.LiveBoardQueries.live_shift_board)
    assert "run_offthread" in inspect.getsource(staffing_board.StaffingBoardQueries.staffing_board)
    assert "run_offthread" in inspect.getsource(jump_search.JumpSearchQueries.jump_search)
    assert "run_offthread" in inspect.getsource(plan_results.PlanResultsQueries.field_marketing_plan_results)
    assert "run_offthread" in inspect.getsource(event_queries.EventQueries.event_pnl)
    assert "run_offthread" in inspect.getsource(recap_queries.RecapQueries.executive_summary)
    assert "run_offthread" in inspect.getsource(pilot_schema.PilotQueries.onboarding_state)

    # Verify cached_tenant_report wiring on heavy builders
    assert "cached_tenant_report" in inspect.getsource(field_sampling_report.build_field_sampling_report)
    assert "cached_tenant_report" in inspect.getsource(pnl.event_pnl_rows)
    assert "cached_tenant_report" in inspect.getsource(inventory_service.build_inventory_workspace)
    assert "cached_tenant_report" in inspect.getsource(tenant_overview.tenant_field_cadence)
    assert "cached_tenant_report" in inspect.getsource(plan_results.build_plan_results)
    assert "cached_tenant_report" in inspect.getsource(activation_plans._build_plan_results)
