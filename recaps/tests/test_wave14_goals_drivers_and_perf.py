"""Wave 14 Track B2 verification suite:
- Item #6: Backend performance, roi_pacing bulk 6-month fetch & can_edit_budget
  cache-key isolation, field_efficiency lightweight hours & projections,
  run_offthread migration, and RetailerSalesRow .only() projection.
- Item #7: Annual tenantGoals forecasting, hit-date ETA, required demo run-rate,
  scheduled demos remaining, and caching.
- Item #8: Structured multi-factor whatChanged drivers (chain/state/sku across
  sampled + conversion simultaneously), EfficiencyHeatmapCell.samplesPerHour,
  and banner-normalized BA leaderboard with reliability_pct & approved_only.
- SQL compilation checks across every new/modified ORM queryset + GraphQL SDL check.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.db.models import Q

from ambassadors.models import AmbassadorEvent, Attendance
from brand_insights.models import DemoBudgetTarget
from brand_insights.roi_pacing import (
    PacingSummary,
    ScopeTarget,
    _can_edit,
    compute_monthly_pacing_trend,
    compute_pacing_leaderboard_and_trend,
)
from brand_insights.schema import BrandInsightPacingQueries
from events.models import Event
from pilot.models import BrandCostLine, CanonicalVisit, RetailerSalesRow, StoreRecommendationAction
from recaps.explain_schema import DashboardExplainQueries
from recaps.field_efficiency import (
    _EVENT_ONLY_FIELDS,
    _clock_hours_by_event,
    _compute_tenant_field_efficiency,
    summarize_efficiency,
)
from recaps.models import (
    CustomRecap,
    CustomRecapProductSample,
    ProductSamples,
    Recap,
)
from recaps.report_types import (
    _build_tenant_goals,
    _compute_goal_forecast,
    _scheduled_demos_remaining_qs,
)
from recaps.tenant_ba_leaderboard import (
    RELIABILITY_SUPPORTED,
    _ba_display_name,
    _scope_event_qs,
    _scope_recap_qs,
    tenant_ba_leaderboard,
)
from recaps.what_changed import compute_what_changed


def _make_access(
    *,
    tenant_id: int = 101,
    is_brand_admin: bool = True,
    can_edit_brand_ops: bool = False,
    can_edit_finance: bool = False,
    can_view_brand_consolidated: bool = True,
    is_provider_scoped: bool = False,
    provider_id: int | None = None,
):
    tenant = SimpleNamespace(id=tenant_id, name="Wave14 Brand", slug="wave14")
    provider = SimpleNamespace(id=provider_id, name="Agency A") if provider_id else None
    return SimpleNamespace(
        tenant=tenant,
        user=SimpleNamespace(id=1, email="user@brand.test"),
        is_brand_admin=is_brand_admin,
        is_ignite_admin=False,
        sees_every_recap=False,
        can_edit_brand_ops=can_edit_brand_ops,
        can_edit_finance=can_edit_finance,
        can_view_brand_consolidated=can_view_brand_consolidated,
        is_provider_scoped=is_provider_scoped,
        provider=provider,
        provider_id=provider_id,
        allowed_canonical_visits_q=lambda: Q(tenant_id=tenant_id),
    )


def _visit(
    vid: int,
    vdate: date,
    *,
    status: str = CanonicalVisit.STATUS_COMPLETED,
    cached_supported_cost: Decimal | None = Decimal("200.00"),
    cached_total_cost: Decimal | None = Decimal("200.00"),
    cached_cost_incomplete: bool = False,
    store_key: str = "tw:1",
    chain_key: str = "total-wine",
    chain_label: str = "Total Wine",
    store_label: str = "Total Wine #1",
    rep_observed_units: int | None = 25,
    event_id: int | None = None,
):
    return SimpleNamespace(
        id=vid,
        visit_date=vdate,
        status=status,
        cached_supported_cost=cached_supported_cost,
        cached_total_cost=cached_total_cost,
        cached_cost_incomplete=cached_cost_incomplete,
        store_key=store_key,
        chain_key=chain_key,
        chain_label=chain_label,
        address="",
        store_label=store_label,
        market="TX",
        state_code="TX",
        retailer_id=None,
        retailer=None,
        rep_observed_units=rep_observed_units,
        event_id=event_id,
    )


# ---------------------------------------------------------------------------
# 1. Item #6 — ROI Pacing Bulk 6-Month Fetch + can_edit_budget Cache Isolation
# ---------------------------------------------------------------------------


class TestRoiPacingBulkAndCacheIsolation:
    def test_monthly_pacing_trend_uses_single_bulk_fetch_not_six_calls(self):
        access = _make_access(tenant_id=701)
        today = date(2026, 11, 15)
        anchor = date(2026, 11, 1)

        v_oct = _visit(1, date(2026, 10, 10), cached_supported_cost=Decimal("250.00"))
        v_nov_past = _visit(2, date(2026, 11, 5), cached_supported_cost=Decimal("300.00"))
        v_nov_future = _visit(
            3,
            date(2026, 11, 25),
            status=CanonicalVisit.STATUS_SCHEDULED,
            cached_supported_cost=Decimal("150.00"),
            cached_total_cost=None,
            cached_cost_incomplete=True,
        )
        rebook = SimpleNamespace(
            target_date=date(2026, 11, 28),
            outcome_visit_id=None,
            budget_amount=Decimal("100.00"),
        )
        targets_by_month = {
            date(2026, 6, 1): [],
            date(2026, 7, 1): [],
            date(2026, 8, 1): [],
            date(2026, 9, 1): [],
            date(2026, 10, 1): [
                ScopeTarget("workspace", "", "Workspace", Decimal("1000.00"), "", "u1")
            ],
            date(2026, 11, 1): [
                ScopeTarget("workspace", "", "Workspace", Decimal("2000.00"), "", "u2")
            ],
        }
        fake_bundle = {
            "month_starts": list(targets_by_month.keys()),
            "visits_by_month": {
                date(2026, 6, 1): [],
                date(2026, 7, 1): [],
                date(2026, 8, 1): [],
                date(2026, 9, 1): [],
                date(2026, 10, 1): [v_oct],
                date(2026, 11, 1): [v_nov_past, v_nov_future],
            },
            "lines_by_visit": {},
            "open_rebooks": [rebook],
            "targets_by_month": targets_by_month,
        }

        with (
            patch(
                "brand_insights.roi_pacing._load_bulk_pacing_bundle",
                return_value=fake_bundle,
            ) as spy_bulk,
            patch(
                "brand_insights.roi_pacing.compute_budget_pacing",
                side_effect=AssertionError("must not loop compute_budget_pacing"),
            ),
        ):
            trend = compute_monthly_pacing_trend(
                access, end_month=anchor, months=6, today=today
            )

        assert spy_bulk.call_count == 1
        assert len(trend) == 6
        assert [t["month"] for t in trend] == [
            "2026-06",
            "2026-07",
            "2026-08",
            "2026-09",
            "2026-10",
            "2026-11",
        ]
        oct_pt = trend[4]
        assert oct_pt["target_amount"] == "1000.00"
        assert oct_pt["spent_amount"] == "250.00"
        assert oct_pt["committed_amount"] == "0.00"
        assert oct_pt["projected_amount"] == "250.00"
        assert oct_pt["visit_count"] == 1

        nov_pt = trend[5]
        assert nov_pt["target_amount"] == "2000.00"
        assert nov_pt["spent_amount"] == "300.00"
        # Future incomplete $150 + Nov rebook $100 = $250 committed, no double count
        assert nov_pt["committed_amount"] == "250.00"
        assert nov_pt["projected_amount"] == "550.00"
        assert nov_pt["visit_count"] == 2

    def test_combined_pacing_leaderboard_trend_shares_one_bulk_bundle(self):
        access = _make_access(tenant_id=702)
        today = date(2026, 11, 15)
        anchor = date(2026, 11, 1)
        v1 = _visit(11, date(2026, 11, 4), cached_supported_cost=Decimal("200.00"))
        fake_bundle = {
            "month_starts": [
                date(2026, 6, 1),
                date(2026, 7, 1),
                date(2026, 8, 1),
                date(2026, 9, 1),
                date(2026, 10, 1),
                date(2026, 11, 1),
            ],
            "visits_by_month": {
                date(2026, 6, 1): [],
                date(2026, 7, 1): [],
                date(2026, 8, 1): [],
                date(2026, 9, 1): [],
                date(2026, 10, 1): [],
                date(2026, 11, 1): [v1],
            },
            "lines_by_visit": {},
            "open_rebooks": [],
            "targets_by_month": {
                date(2026, 11, 1): [
                    ScopeTarget("workspace", "", "Workspace", Decimal("500.00"), "", "u")
                ]
            },
        }
        empty_sales_qs = MagicMock()
        empty_sales_qs.filter.return_value = empty_sales_qs
        empty_sales_qs.__iter__.return_value = iter([])

        with (
            patch(
                "brand_insights.roi_pacing._load_bulk_pacing_bundle",
                return_value=fake_bundle,
            ) as spy_bulk,
            patch(
                "brand_insights.roi_pacing._load_ntb_maps_for_window",
                return_value=({}, {}),
            ) as spy_ntb,
            # Units come from approved recaps, read separately from the visits.
            patch("pilot.recap_outcomes.recap_outcomes_by_event", return_value={}),
            patch("brand_insights.roi_pacing.accepted_alias_map", return_value={}),
            patch(
                "brand_insights.roi_pacing._visits_qs",
                side_effect=AssertionError("leaderboard must reuse preloaded visits"),
            ),
            patch(
                "brand_insights.roi_pacing.RetailerSalesRow.objects.filter",
                return_value=empty_sales_qs,
            ),
        ):
            pacing, board, trend = compute_pacing_leaderboard_and_trend(
                access, month=anchor, today=today
            )

        assert spy_bulk.call_count == 1
        assert spy_ntb.call_count == 1
        assert pacing.spent_amount == Decimal("200.00")
        assert len(board) == 1
        assert board[0].group_key == "totalwineandmore"
        assert len(trend) == 6
        assert trend[-1]["spent_amount"] == "200.00"

    def test_can_edit_budget_never_leaks_from_admin_to_viewer_through_cache(self):
        cache.clear()
        admin_access = _make_access(tenant_id=703, is_brand_admin=True)
        viewer_access = _make_access(
            tenant_id=703,
            is_brand_admin=False,
            can_edit_brand_ops=False,
            can_edit_finance=False,
            can_view_brand_consolidated=True,
        )
        assert _can_edit(admin_access) is True
        assert _can_edit(viewer_access) is False

        fake_pacing = PacingSummary(
            month=date(2026, 11, 1),
            month_end=date(2026, 11, 30),
            target_amount=Decimal("1000.00"),
            spent_amount=Decimal("400.00"),
            committed_amount=Decimal("100.00"),
            projected_amount=Decimal("500.00"),
            elapsed_days=15,
            days_in_month=30,
            elapsed_pct=Decimal("0.50"),
            expected_spend_to_date=Decimal("500.00"),
            pace_status="under_booked",
            pace_note="Under pace",
            visit_count=2,
            incomplete_cost_visits=0,
            can_edit_budget=True,
            targets=[],
        )
        info = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(user=None)))

        with patch(
            "brand_insights.roi_pacing.compute_pacing_leaderboard_and_trend",
            return_value=(fake_pacing, [], []),
        ) as spy_compute:
            with patch(
                "brand_insights.schema._access_or_none", return_value=admin_access
            ):
                admin_res = asyncio.run(
                    BrandInsightPacingQueries().demo_budget_pacing_and_leaderboard(
                        info, month="2026-11"
                    )
                )
            with patch(
                "brand_insights.schema._access_or_none", return_value=viewer_access
            ):
                viewer_res = asyncio.run(
                    BrandInsightPacingQueries().demo_budget_pacing_and_leaderboard(
                        info, month="2026-11"
                    )
                )

        assert admin_res is not None and admin_res.can_edit_budget is True
        assert viewer_res is not None and viewer_res.can_edit_budget is False
        # Viewer reused the single cached pure-data bundle without leaking canEditBudget!
        assert spy_compute.call_count == 1

    def test_today_attention_queue_is_cached_for_staff_and_blocked_for_clients(self):
        cache.clear()
        staff_access = _make_access(tenant_id=704)
        fake_queue = SimpleNamespace(total_count=2, buckets=[])
        info = SimpleNamespace(
            context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=99)))
        )

        with (
            patch(
                "pilot.permissions.is_ignite_staff_user", return_value=True
            ),
            patch(
                "brand_insights.schema._access_or_none", return_value=staff_access
            ),
            patch(
                "brand_insights.attention_queue.build_today_attention_queue",
                return_value=fake_queue,
            ) as spy_build,
        ):
            r1 = asyncio.run(BrandInsightPacingQueries().today_attention_queue(info))
            r2 = asyncio.run(BrandInsightPacingQueries().today_attention_queue(info))

        assert r1 is not None and r1.total_count == 2
        assert r2 is not None and r2.total_count == 2
        assert spy_build.call_count == 1

        with patch("pilot.permissions.is_ignite_staff_user", return_value=False):
            denied = asyncio.run(BrandInsightPacingQueries().today_attention_queue(info))
        assert denied is None

    def test_campaign_cost_caches_per_tenant_and_short_circuits_non_admin(self):
        from events.campaign_pnl import CampaignPnlQueries

        cache.clear()
        info = SimpleNamespace(
            context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=7)))
        )
        # Non-admin returns empty WITHOUT querying Event.objects
        with (
            patch(
                "events.campaign_pnl._accessible_tenants",
                new=AsyncMock(return_value=(False, {909})),
            ),
            patch(
                "events.campaign_pnl.Event.objects",
                side_effect=AssertionError("non-admin must short-circuit before Event query"),
            ),
        ):
            empty = asyncio.run(
                CampaignPnlQueries().campaign_cost(
                    info, start_date="2026-11-01", end_date="2026-11-30"
                )
            )
        assert empty.rows == []

        # Admin single-tenant query caches and hits cache on second call
        ev_qs = MagicMock()
        ev_qs.filter.return_value = ev_qs
        ev_qs.values_list.return_value = ev_qs
        ev_qs.distinct.return_value = [909]
        tn_qs = MagicMock()
        tn_qs.filter.return_value = tn_qs
        tn_qs.values_list.return_value = [(909, "Cache Brand")]
        fake_pnl = [
            {
                "event_id": 1,
                "ba_count": 1,
                "hours": 4.0,
                "labor_cost": 100.0,
                "spend": 25.0,
                "total_cost": 125.0,
                "missing_rates": 0,
                "billable_revenue": 400.0,
                "invoiced_revenue": 400.0,
                "is_billed": True,
            }
        ]
        with (
            patch(
                "events.campaign_pnl._accessible_tenants",
                new=AsyncMock(return_value=(True, None)),
            ),
            patch("events.campaign_pnl.Event.objects", ev_qs),
            patch("tenants.models.Tenant.objects", tn_qs),
            patch("events.pnl.event_pnl_rows", return_value=fake_pnl) as spy_pnl,
            patch(
                "events.campaign_pnl._program_output",
                return_value={"samples": 50, "engagements": 60, "units_sold": 10},
            ),
        ):
            c1 = asyncio.run(
                CampaignPnlQueries().campaign_cost(
                    info,
                    start_date="2026-11-01",
                    end_date="2026-11-30",
                    tenant_id="909",
                )
            )
            c2 = asyncio.run(
                CampaignPnlQueries().campaign_cost(
                    info,
                    start_date="2026-11-01",
                    end_date="2026-11-30",
                    tenant_id="909",
                )
            )
        assert spy_pnl.call_count == 1
        assert c1.total_cost == 125.0 and c2.total_cost == 125.0


# ---------------------------------------------------------------------------
# 2. Item #6 & #8 — field_efficiency: Samples Given fallback, samples_per_hour,
#    lightweight clock hours (zero calls to event_pnl_rows)
# ---------------------------------------------------------------------------


class TestFieldEfficiencyUpgrades:
    def test_heatmap_cells_expose_samples_per_hour_and_hold_impossible_rates(self):
        rows = [
            {"sampled": 80, "sold": 16, "hours": 4.0, "weekday": 4, "hour": 12, "store": "Costco",
             "conv_sold": 16, "conv_base": 80},
            {"sampled": 600, "sold": 300, "hours": 1.0, "weekday": 0, "hour": 9, "store": "Chevron"},
        ]
        summary = summarize_efficiency(rows)
        by_cell = {(c["weekday"], c["daypart"]): c for c in summary["heatmap"]}
        fri_mid = by_cell[("Fri", "Midday")]
        assert fri_mid["samples_per_hour"] == 20.0
        assert fri_mid["units_per_hour"] == 4.0
        assert fri_mid["conversion_pct"] == 20.0

        mon_morn = by_cell[("Mon", "Morning")]
        # 600/hr exceeds MAX_SAMPLES_PER_HOUR (120) -> held as None
        assert mon_morn["samples_per_hour"] is None
        assert mon_morn["units_per_hour"] is None
        assert mon_morn["sampled"] == 600

    def test_samples_given_fallback_and_zero_calls_to_event_pnl_rows(self):
        ev = SimpleNamespace(
            id=501,
            name="Girl Beer Demo",
            date=datetime(2026, 11, 6, 18, 0, tzinfo=dt_tz.utc),
            start_time=datetime(2026, 11, 6, 18, 0, tzinfo=dt_tz.utc),
            end_time=datetime(2026, 11, 6, 22, 0, tzinfo=dt_tz.utc),
            address="100 Main St, Austin, TX 78701",
            timezone=None,
            state=SimpleNamespace(code="TX"),
            retailer=SimpleNamespace(name="H-E-B"),
            event_type=SimpleNamespace(name="Retail Sampling"),
            request=None,
        )
        recap = SimpleNamespace(
            id=901,
            custom_recap_template_id=12,
            store_number="614",
            retailer=SimpleNamespace(name="H-E-B"),
            event_id=501,
            event=ev,
        )

        fake_recaps_qs = MagicMock()
        fake_recaps_qs.filter.return_value = fake_recaps_qs
        fake_recaps_qs.select_related.return_value = fake_recaps_qs
        fake_recaps_qs.only.return_value = [recap]

        fake_legacy_qs = MagicMock()
        fake_legacy_qs.filter.return_value = fake_legacy_qs
        fake_legacy_qs.select_related.return_value = fake_legacy_qs
        fake_legacy_qs.only.return_value = []

        fake_cfv_qs = MagicMock()
        fake_cfv_qs.values_list.return_value = fake_cfv_qs
        fake_cfv_qs.order_by.return_value = fake_cfv_qs
        fake_cfv_qs.iterator.return_value = iter(
            [
                (901, 1, "120"),  # "Total Samples Given Out" (no consumers_sampled!)
                (901, 2, "24"),  # "Units Sold"
            ]
        )

        with (
            patch(
                "events.pnl.event_pnl_rows",
                side_effect=AssertionError("field_efficiency must NOT call event_pnl_rows"),
            ),
            patch("recaps.field_efficiency.CustomRecap.objects.filter", return_value=fake_recaps_qs),
            patch("recaps.models.Recap.objects.filter", return_value=fake_legacy_qs),
            patch("recaps.field_efficiency._approved_only", side_effect=lambda qs, _p: qs),
            patch(
                "recaps.field_efficiency.conversion_window_totals",
                return_value={
                    "recaps": [
                        {"kind": "custom", "id": 901, "units": 24, "base": 120, "counted": True}
                    ]
                },
            ),
            patch("recaps.field_efficiency._filter_event_window", side_effect=lambda qs, _p, _w: qs),
            patch(
                "recaps.field_efficiency.kpi_field_map_for_templates",
                return_value={1: "Total Samples Given Out", 2: "Units Sold"},
            ),
            patch(
                "recaps.field_efficiency.CustomFieldValue.objects.filter",
                return_value=fake_cfv_qs,
            ),
            patch(
                "recaps.field_efficiency._clock_hours_by_event",
                return_value={501: 4.0},
            ) as spy_clock,
            patch("events.retailer_aliases.accepted_alias_map", return_value={}),
            patch(
                "recaps.store_places.tenant_places",
                return_value=SimpleNamespace(for_event_ids=lambda _ids: {}),
            ),
            patch(
                "recaps.field_efficiency._with_headline",
                side_effect=lambda _t, _s, _e, summary: {
                    **summary,
                    "headline": "",
                    "headline_source": "template",
                },
            ),
        ):
            summary = _compute_tenant_field_efficiency(
                tenant_id=55, start=date(2026, 11, 1), end=date(2026, 11, 30)
            )

        assert spy_clock.call_count == 1
        assert summary["total"]["sampled"] == 120
        assert summary["total"]["sold"] == 24
        assert summary["total"]["hours"] == 4.0
        assert summary["total"]["samples_per_hour"] == 30.0
        assert summary["total"]["units_per_hour"] == 6.0
        assert [s["label"] for s in summary["top_stores"]] == ["H-E-B #614 — Austin, TX"]
        fri_mid = next(
            c for c in summary["heatmap"] if c["weekday"] == "Fri" and c["daypart"] == "Midday"
        )
        assert fri_mid["samples_per_hour"] == 30.0

    def test_clock_hours_by_event_prefers_attendance_and_falls_back_to_scheduled(self):
        t0 = datetime(2026, 11, 6, 16, 0, tzinfo=dt_tz.utc)
        ae_qs = MagicMock()
        ae_qs.values_list.return_value = [(10, 1), (10, 2), (20, 3)]
        att_qs = MagicMock()
        att_qs.values_list.return_value = [
            (10, 1, "clock_in", t0),
            (10, 1, "clock_out", t0 + timedelta(hours=3, minutes=30)),
            # BA 2 on event 10 has no clock punches -> falls back to 4.0h scheduled
            # Event 20 BA 3 has only clock_in (no out) -> falls back to 5.0h scheduled
            (20, 3, "clock_in", t0),
        ]
        with (
            patch("ambassadors.models.AmbassadorEvent.objects.filter", return_value=ae_qs),
            patch("ambassadors.models.Attendance.objects.filter", return_value=att_qs),
        ):
            hours = _clock_hours_by_event({10, 20, 30}, {10: 4.0, 20: 5.0, 30: 4.0})

        assert hours[10] == 7.5  # 3.5 + 4.0
        assert hours[20] == 5.0
        assert 30 not in hours  # unstaffed event with no punches -> not invented


# ---------------------------------------------------------------------------
# 3. Item #7 — Annual tenantGoals Forecasting Math & Caching
# ---------------------------------------------------------------------------


class TestTenantGoalsForecasting:
    def test_forecast_statuses_eta_and_required_demo_run_rate(self):
        # July 2, 2026 = day 183 of 365 -> expected_pace_pct = 50.1%, remaining = 182 days
        today = date(2026, 7, 2)

        # Ahead (+19.9 pts vs expected 50.1%)
        ahead = _compute_goal_forecast(
            year=2026,
            today=today,
            target=10000,
            current=7000,
            recent_30=1500,
            completed_demos=70,
            scheduled_demos_remaining=40,
        )
        assert ahead["pace_pct"] == 70.0
        assert ahead["expected_pace_pct"] == 50.1
        assert ahead["pace_gap_pts"] == 19.9
        assert ahead["pace_status"] == "ahead"
        assert ahead["remaining_needed"] == 3000
        assert ahead["avg_per_demo"] == 100.0
        assert ahead["estimated_demos_needed"] == 30
        assert ahead["scheduled_demos_remaining"] == 40
        assert ahead["projected_year_end"] > 10000
        assert ahead["projected_hit_date"] is not None
        assert ahead["projected_hit_date"] < "2026-12-31"
        assert ahead["required_monthly_rate"] == int(round(3000 / (182 / 30.4375)))

        # On track (-1.1 pts)
        on_track = _compute_goal_forecast(
            year=2026,
            today=today,
            target=10000,
            current=4900,
            recent_30=800,
            completed_demos=49,
            scheduled_demos_remaining=55,
        )
        assert on_track["pace_status"] == "on_track"

        # At risk (-10.1 pts)
        at_risk = _compute_goal_forecast(
            year=2026,
            today=today,
            target=10000,
            current=4000,
            recent_30=600,
            completed_demos=40,
            scheduled_demos_remaining=20,
        )
        assert at_risk["pace_status"] == "at_risk"

        # Behind (-30.1 pts)
        behind = _compute_goal_forecast(
            year=2026,
            today=today,
            target=10000,
            current=2000,
            recent_30=300,
            completed_demos=20,
            scheduled_demos_remaining=10,
        )
        assert behind["pace_status"] == "behind"
        assert behind["estimated_demos_needed"] == 80

        # Met (>= 100%)
        met = _compute_goal_forecast(
            year=2026,
            today=today,
            target=10000,
            current=10500,
            recent_30=1200,
            completed_demos=100,
            scheduled_demos_remaining=12,
        )
        assert met["pace_status"] == "met"
        assert met["remaining_needed"] == 0
        assert met["projected_hit_date"] is None
        assert met["required_monthly_rate"] == 0
        assert met["estimated_demos_needed"] == 0

        # Zero run-rate -> projected_hit_date is None
        stalled = _compute_goal_forecast(
            year=2026,
            today=today,
            target=5000,
            current=0,
            recent_30=0,
            completed_demos=0,
            scheduled_demos_remaining=5,
        )
        assert stalled["projected_hit_date"] is None
        assert stalled["avg_per_demo"] is None
        assert stalled["estimated_demos_needed"] is None

    def test_build_tenant_goals_caches_and_separates_territory_keys(self):
        cache.clear()
        fake_goal = SimpleNamespace(
            target_consumers_reached=5000,
            target_samples_distributed=5000,
            target_products_sold=1000,
            target_total_engagements=6000,
        )
        fake_totals = SimpleNamespace(
            consumers_reached=2500,
            samples_distributed=2600,
            products_sold=500,
            total_engagements=3000,
        )
        fake_goal_qs = MagicMock()
        fake_goal_qs.first.return_value = fake_goal
        fake_sched_qs = MagicMock()
        fake_sched_qs.count.return_value = 18

        with (
            patch("tenants.models.TenantGoal.objects.filter", return_value=fake_goal_qs),
            patch(
                "recaps.report_types.tenant_kpi_totals", return_value=fake_totals
            ) as spy_totals,
            patch(
                "recaps.report_types._tenant_kpi_totals_window",
                return_value=fake_totals,
            ),
            patch(
                "recaps.report_types._tenant_event_recap_counts_window",
                return_value=(25, 25),
            ),
            patch(
                "recaps.report_types._scheduled_demos_remaining_qs",
                return_value=fake_sched_qs,
            ),
        ):
            g1 = _build_tenant_goals(801, 2026, today=date(2026, 7, 2))
            g2 = _build_tenant_goals(801, 2026, today=date(2026, 7, 2))
            # Scoped request must NOT hit unscoped cache entry
            g_tx = _build_tenant_goals(
                801, 2026, states=["TX"], today=date(2026, 7, 2)
            )

        assert spy_totals.call_count == 1
        assert g1 == g2
        by_m = {i.metric: i for i in g1.items}
        assert by_m["consumers_reached"].scheduled_demos_remaining == 18
        assert by_m["consumers_reached"].avg_per_demo == 100.0
        assert by_m["consumers_reached"].estimated_demos_needed == 25
        assert by_m["consumers_reached"].pace_status == "on_track"
        assert g_tx.year == 2026


# ---------------------------------------------------------------------------
# 4. Item #8A — Structured Multi-Factor whatChanged Drivers
# ---------------------------------------------------------------------------


class TestWhatChangedStructuredDrivers:
    def test_emits_chain_state_sku_drivers_for_sampled_and_conversion_simultaneously(self):
        # 10 recaps before vs 14 recaps now:
        # - Costco CA: 10 recaps both windows, conversion jumps 10% -> 25% (+15 pts!)
        # - Kroger TX: 4 new recaps (+400 sampled!)
        # - SKU "Mango": 200 -> 600 (+400 samples, AND conversion 10% -> 25%!)
        prev_facts = [
            {
                "kind": "custom",
                "id": i,
                "event_id": i,
                "day": date(2026, 10, 5),
                "store": "Costco",
                "chain": "Costco",
                "place": f"{i} main st",
                "state": "CA",
                "city": "LA",
                "consumers": 100,
                "base": 100,
                "units": 10,
            }
            for i in range(1, 11)
        ]
        cur_facts = [
            {
                "kind": "custom",
                "id": 100 + i,
                "event_id": 100 + i,
                "day": date(2026, 11, 5),
                "store": "Costco",
                "chain": "Costco",
                "place": f"{i} main st",
                "state": "CA",
                "city": "LA",
                "consumers": 100,
                "base": 100,
                "units": 25,
            }
            for i in range(1, 11)
        ] + [
            {
                "kind": "custom",
                "id": 200 + i,
                "event_id": 200 + i,
                "day": date(2026, 11, 6),
                "store": "Kroger",
                "chain": "Kroger",
                "place": f"{i} texas ave",
                "state": "TX",
                "city": "Houston",
                "consumers": 100,
                "base": 100,
                "units": 20,
            }
            for i in range(1, 5)
        ]

        prev_products = [
            {"label": "Mango", "samples": 200, "recaps": 6, "sold": 20, "sold_recaps": 6},
            {"label": "Lime", "samples": 300, "recaps": 6, "sold": 30, "sold_recaps": 6},
        ]
        cur_products = [
            {"label": "Mango", "samples": 600, "recaps": 10, "sold": 150, "sold_recaps": 10},
            {"label": "Lime", "samples": 180, "recaps": 6, "sold": 18, "sold_recaps": 6},
        ]

        with (
            patch(
                "recaps.what_changed.recap_facts",
                side_effect=[cur_facts, prev_facts],
            ),
            patch(
                "recaps.what_changed.product_facts",
                side_effect=[cur_products, prev_products],
            ) as spy_prod,
            patch(
                "recaps.what_changed.state_names",
                return_value={"CA": "California", "TX": "Texas"},
            ),
        ):
            res = compute_what_changed(
                tenant_id=42, start=date(2026, 11, 1), end=date(2026, 11, 30)
            )

        assert res is not None
        # Mutual exclusion is fixed: product_facts ran EVEN THOUGH conversion moved!
        assert spy_prod.call_count == 2
        assert res["conversion"] is not None
        assert res["product"] is not None
        assert res["product"]["label"] == "Mango"
        # Overall conversion: before = 100/1000 = 10.0%, now = (250+80)/1400 = 23.6% -> +13.6 pts
        assert res["conversion_delta_pts"] == 13.6

        drivers = res["drivers"]
        assert 1 <= len(drivers) <= 6
        dims = {d["dimension"] for d in drivers}
        metrics = {d["metric"] for d in drivers}
        assert "chain" in dims
        assert "state" in dims
        assert "sku" in dims
        assert "sampled" in metrics
        assert "conversion" in metrics

        # Check specific drivers
        costco_conv = next(
            d
            for d in drivers
            if d["dimension"] == "chain"
            and d["key"] == "Costco"
            and d["metric"] == "conversion"
        )
        assert costco_conv["delta"] == 15.0
        assert costco_conv["prior_value"] == 10.0
        assert costco_conv["current_value"] == 25.0
        assert costco_conv["direction"] == "up"

        tx_sampled = next(
            d
            for d in drivers
            if d["dimension"] == "state"
            and d["key"] == "TX"
            and d["metric"] == "sampled"
        )
        assert tx_sampled["label"] == "Texas"
        assert tx_sampled["delta"] == 400.0
        assert tx_sampled["share_of_change_pct"] == 100.0

    def test_graphql_tenant_what_changed_maps_drivers_and_conversion_delta(self):
        fake_facts = {
            "days": 30,
            "previous_start": date(2026, 10, 2),
            "previous_end": date(2026, 10, 31),
            "consumers": 1400,
            "consumers_before": 1000,
            "pct": 40,
            "level": False,
            "recaps": 14,
            "recaps_before": 10,
            "driver": None,
            "conversion": None,
            "conversion_delta_pts": 5.2,
            "product": None,
            "drivers": [
                {
                    "dimension": "state",
                    "key": "TX",
                    "label": "Texas",
                    "metric": "sampled",
                    "delta": 400.0,
                    "prior_value": 0.0,
                    "current_value": 400.0,
                    "direction": "up",
                    "share_of_change_pct": 100.0,
                }
            ],
        }
        info = SimpleNamespace(
            context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=1)))
        )
        with (
            patch(
                "recaps.explain_schema._scope",
                new=AsyncMock(return_value=(42, False)),
            ),
            patch("events.distributor_scope.user_distributor_ids", return_value=None),
            patch("recaps.what_changed.compute_what_changed", return_value=fake_facts),
            patch(
                "recaps.explain_text.write",
                return_value=[SimpleNamespace(text="Up 40%.", source="template")],
            ),
        ):
            out = asyncio.run(
                DashboardExplainQueries().tenant_what_changed(
                    info,
                    tenant_id="42",
                    start_date="2026-11-01",
                    end_date="2026-11-30",
                )
            )

        assert out is not None
        assert out.conversion_delta_pts == 5.2
        assert len(out.drivers) == 1
        assert out.drivers[0].dimension == "state"
        assert out.drivers[0].key == "TX"
        assert out.drivers[0].share_of_change_pct == 100.0


# ---------------------------------------------------------------------------
# 5. Item #8B — Banner-Normalized BA Leaderboard + Reliability + PII Masking
# ---------------------------------------------------------------------------


class TestBaLeaderboardUpgrades:
    def test_banner_normalized_conversion_hours_rates_and_reliability(self):
        assert RELIABILITY_SUPPORTED is True
        now = datetime(2026, 11, 20, 12, 0, tzinfo=dt_tz.utc)
        past_start = now - timedelta(days=3)
        past_end = past_start + timedelta(hours=4)

        # Whole Foods: Alice 30/100 (30%), Bob 10/100 (10%) -> Brand WF avg = 40/200 = 20%
        # Target:      Alice 20/100 (20%), External 0/100 (0%) -> Brand Target avg = 20/200 = 10%
        # Alice expected across (100 WF @ 20% + 100 Target @ 10%) = 30/200 = 15.0%;
        # Alice actual = 50/200 = 25.0% -> conversion_vs_banner_avg_pts = +10.0!
        # Bob expected across (100 WF @ 20%) = 20.0%; actual = 10.0% -> -10.0!
        custom_rows = [
            # (id, ba_id, ev_id, tpl_id, tot_eng, r_ret, typed, ev_ret, req_ret, req_name)
            (1, 10, 101, 1, 100, "Whole Foods #101", "", None, None, None),
            (2, 10, 102, 1, 100, "Target #22", "", None, None, None),
            (3, 20, 103, 1, 100, "Whole Foods #204", "", None, None, None),
            (4, None, 104, 1, 100, "Target #99", "", None, None, None),  # external BA
        ]
        cfv_rows = [
            (1, 99, "30"),  # Alice WF sold 30
            (2, 99, "20"),  # Alice Target sold 20
            (3, 99, "10"),  # Bob WF sold 10
            (4, 99, "0"),  # External Target sold 0
        ]

        # Approved shifts:
        # Alice (10): 4 past approved shifts (101, 102, 105, 106); completed 3 (101/102 recaps + 105 attendance), missed 106 -> 75.0%
        # Bob (20): 1 past approved shift (103); completed 1 -> 100.0%
        approved_ae_rows = [
            (10, 101, past_start, past_start, past_end, None),
            (10, 102, past_start, past_start, past_end, None),
            (10, 105, past_start, past_start, past_end, None),
            (10, 106, past_start, past_start, past_end, past_start),  # no-show
            (20, 103, past_start, past_start, past_end, None),
        ]
        att_rows = [
            # Alice clocked 4h on 101, 4h on 102, 2h on 105 = 10.0 hours total
            (101, 10, "clock_in", past_start),
            (101, 10, "clock_out", past_start + timedelta(hours=4)),
            (102, 10, "clock_in", past_start),
            (102, 10, "clock_out", past_start + timedelta(hours=4)),
            (105, 10, "clock_in", past_start),
            (105, 10, "clock_out", past_start + timedelta(hours=2)),
            # Bob clocked 4h on 103
            (103, 20, "clock_in", past_start),
            (103, 20, "clock_out", past_start + timedelta(hours=4)),
        ]

        legacy_qs = MagicMock()
        legacy_qs.filter.return_value = legacy_qs
        legacy_qs.values_list.return_value = []

        custom_qs = MagicMock()
        custom_qs.filter.return_value = custom_qs
        custom_qs.values_list.return_value = custom_rows

        cfv_qs = MagicMock()
        cfv_qs.values_list.return_value = cfv_qs
        cfv_qs.order_by.return_value = cfv_qs
        cfv_qs.iterator.return_value = iter(cfv_rows)

        ae_qs = MagicMock()
        ae_qs.filter.return_value = ae_qs
        ae_qs.exclude.return_value = ae_qs
        ae_qs.values_list.return_value = approved_ae_rows

        att_qs = MagicMock()
        att_qs.values_list.return_value = att_rows

        with (
            patch("recaps.tenant_ba_leaderboard._shifts_worked", return_value={10: 4, 20: 1}),
            patch("recaps.tenant_ba_leaderboard._shown_ambassadors", side_effect=lambda _t, ids, _d: ids),
            patch("recaps.tenant_ba_leaderboard._ratings", return_value={10: (4.8, 2), 20: (4.0, 1)}),
            patch("recaps.tenant_ba_leaderboard._samples_distributed", return_value={10: 250, 20: 100}),
            patch("recaps.tenant_ba_leaderboard._names_for", return_value={10: "Alice Ace", 20: "Bob Bee"}),
            patch("recaps.tenant_ba_leaderboard.Recap.objects.filter", return_value=legacy_qs),
            patch("recaps.tenant_ba_leaderboard.CustomRecap.objects.filter", return_value=custom_qs),
            patch("recaps.tenant_ba_leaderboard._filter_event_window", side_effect=lambda qs, _p, _w: qs),
            patch(
                "recaps.tenant_ba_leaderboard.kpi_field_map_for_templates",
                return_value={99: "Units Sold"},
            ),
            patch("recaps.tenant_ba_leaderboard.CustomFieldValue.objects.filter", return_value=cfv_qs),
            patch("events.retailer_aliases.accepted_alias_map", return_value={}),
            patch("recaps.tenant_ba_leaderboard.AmbassadorEvent.objects.filter", return_value=ae_qs),
            patch("recaps.tenant_ba_leaderboard.Attendance.objects.filter", return_value=att_qs),
            patch("recaps.tenant_ba_leaderboard.late_people", return_value=set()) as late,
            patch("recaps.tenant_ba_leaderboard.timezone.now", return_value=now),
        ):
            entries = tenant_ba_leaderboard(tenant_id=50, approved_only=True)

        late.assert_called_once_with(past_start - timedelta(days=1))
        by_id = {e["ba_id"]: e for e in entries}
        alice = by_id[10]
        bob = by_id[20]

        assert alice["units_sold"] == 50
        assert alice["conversion_pct"] == 25.0
        assert alice["hours_worked"] == 10.0
        assert alice["samples_per_hour"] == 25.0  # 250 / 10h
        assert alice["units_per_hour"] == 5.0  # 50 / 10h
        assert alice["reliability_pct"] == 75.0  # 3 / 4
        assert alice["conversion_vs_banner_avg_pts"] == 10.0

        assert bob["units_sold"] == 10
        assert bob["conversion_pct"] == 10.0
        assert bob["hours_worked"] == 4.0
        assert bob["samples_per_hour"] == 25.0  # 100 / 4h
        assert bob["units_per_hour"] == 2.5  # 10 / 4h
        assert bob["reliability_pct"] == 100.0
        assert bob["conversion_vs_banner_avg_pts"] == -10.0

        # Ensure approved_only=True actually filtered Recap & CustomRecap on approved=True
        legacy_qs.filter.assert_any_call(approved=True)
        custom_qs.filter.assert_any_call(approved=True)

    def test_ba_display_name_masks_email_for_client_callers(self):
        ba_email_only = SimpleNamespace(
            user=SimpleNamespace(first_name="", last_name="", email="secret.ba@example.com")
        )
        assert _ba_display_name(ba_email_only, mask_email=False) == "secret.ba@example.com"
        assert _ba_display_name(ba_email_only, mask_email=True) == "(ambassador)"


# ---------------------------------------------------------------------------
# 6. SQL Compilation, run_offthread Audit & GraphQL SDL Verification
# ---------------------------------------------------------------------------


class TestSqlCompilationAndGraphqlSdl:
    def test_all_new_and_modified_orm_queries_compile_to_valid_sql(self):
        # 1. field_efficiency .select_related(...).only(...) projections
        fe_custom_qs = CustomRecap.objects.filter(
            tenant_id=1, archived_at__isnull=True, approved=True
        ).select_related(
            "retailer",
            "event",
            "event__timezone",
            "event__retailer",
            "event__state",
            "event__event_type",
            "event__request",
            "event__request__retailer",
        ).only(
            "id",
            "custom_recap_template_id",
            "store_number",
            "retailer_id",
            "retailer__name",
            "event_id",
            *_EVENT_ONLY_FIELDS,
        )
        sql, _ = fe_custom_qs.query.get_compiler("default").as_sql()
        assert "recaps_customrecap" in sql and "store_number" in sql

        fe_legacy_qs = Recap.objects.filter(
            event__tenant_id=1, archived_at__isnull=True, approved=True
        ).select_related(
            "retailer",
            "event",
            "event__timezone",
            "event__retailer",
            "event__state",
            "event__event_type",
            "event__request",
            "event__request__retailer",
        ).only(
            "id",
            "total_engagements",
            "products_sold",
            "retailer_id",
            "retailer__name",
            "event_id",
            *_EVENT_ONLY_FIELDS,
        )
        sql, _ = fe_legacy_qs.query.get_compiler("default").as_sql()
        assert "recaps_recap" in sql

        # 2. pilot/pos.py RetailerSalesRow .only(...)
        pos_hist_qs = (
            RetailerSalesRow.objects.filter(
                tenant_id=1,
                sales_import__is_active_version=True,
                match_status=RetailerSalesRow.MATCH_MATCHED,
            )
            .exclude(week_start__isnull=True)
            .only(
                "id",
                "store_key",
                "product_id",
                "week_start",
                "register_units",
                "has_pack_change",
                "has_stockout",
            )
            .order_by("week_start")
        )
        sql, _ = pos_hist_qs.query.get_compiler("default").as_sql()
        assert "pilot_retailersalesrow" in sql and "has_pack_change" in sql

        # 3. tenantGoals _scheduled_demos_remaining_qs (unscoped & territory+distributor scoped)
        sched_unscoped = _scheduled_demos_remaining_qs(1, 2026, date(2026, 7, 2))
        sql, _ = sched_unscoped.query.get_compiler("default").as_sql()
        assert "events_event" in sql

        sched_scoped = _scheduled_demos_remaining_qs(
            1,
            2026,
            date(2026, 7, 2),
            states=["TX"],
            chains=["Costco"],
            distributor_ids=[5],
        )
        sql, _ = sched_scoped.query.get_compiler("default").as_sql()
        assert "events_event" in sql

        # 4. tenant_ba_leaderboard scoped recap, samples, reliability & attendance queries
        ba_custom = _scope_recap_qs(
            CustomRecap.objects.filter(
                tenant_id=1, archived_at__isnull=True, exclude_from_aggregates=False
            ),
            is_custom=True,
            states=["CA"],
            chains=["Whole Foods"],
            distributor_ids=[3],
            approved_only=True,
        ).values_list(
            "id",
            "ambassador_id",
            "event_id",
            "custom_recap_template_id",
            "total_engagements",
            "retailer__name",
            "typed_store_name",
            "event__retailer__name",
            "event__request__retailer__name",
            "event__request__retailer_name",
        )
        sql, _ = ba_custom.query.get_compiler("default").as_sql()
        assert "recaps_customrecap" in sql and "archived_at" in sql

        ba_legacy = _scope_recap_qs(
            Recap.objects.filter(event__tenant_id=1, archived_at__isnull=True),
            is_custom=False,
            states=["CA"],
            chains=["Whole Foods"],
            distributor_ids=[3],
            approved_only=True,
        ).values_list(
            "id",
            "ambassador_id",
            "event_id",
            "total_engagements",
            "products_sold",
            "retailer__name",
            "event__retailer__name",
            "event__request__retailer__name",
            "event__request__retailer_name",
        )
        sql, _ = ba_legacy.query.get_compiler("default").as_sql()
        assert "recaps_recap" in sql

        ba_ae = _scope_event_qs(
            AmbassadorEvent.objects.filter(tenant_id=1, is_approved=True)
            .filter(
                Q(event__request__isnull=True)
                | Q(event__request__deleted_at__isnull=True)
            )
            .exclude(event__status__slug__in={"cancelled", "canceled"}),
            prefix="event__",
            states=["TX"],
            chains=["Kroger"],
            distributor_ids=[2],
        ).values_list(
            "ambassador_id",
            "event_id",
            "event__date",
            "event__start_time",
            "event__end_time",
            "no_show_alerted_at",
        )
        sql, _ = ba_ae.query.get_compiler("default").as_sql()
        assert "ambassadors_ambassadorevent" in sql

        ba_ps = _scope_recap_qs(
            ProductSamples.objects.filter(
                recap__event__tenant_id=1,
                recap__ambassador__isnull=False,
                recap__archived_at__isnull=True,
            ),
            is_custom=False,
            recap_prefix="recap__",
            event_prefix="recap__event__",
            states=["CA"],
            approved_only=True,
        )
        sql, _ = ba_ps.query.get_compiler("default").as_sql()
        assert "recaps_productsamples" in sql

        ba_cps = _scope_recap_qs(
            CustomRecapProductSample.objects.filter(
                custom_recap__tenant_id=1,
                custom_recap__ambassador__isnull=False,
                custom_recap__archived_at__isnull=True,
                custom_recap__exclude_from_aggregates=False,
            ),
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
            chains=["Costco"],
            approved_only=True,
        )
        sql, _ = ba_cps.query.get_compiler("default").as_sql()
        assert "recaps_customrecapproductsample" in sql

        att_qs = Attendance.objects.filter(
            event_id__in=[1, 2], ambassador_id__isnull=False
        ).values_list("event_id", "ambassador_id", "source__name", "clock_time")
        sql, _ = att_qs.query.get_compiler("default").as_sql()
        assert "ambassadors_attendance" in sql

        # 5. roi_pacing bulk queries
        for qs in (
            BrandCostLine.objects.filter(canonical_visit_id__in=[1, 2]),
            StoreRecommendationAction.objects.filter(
                tenant_id=1,
                action_type=StoreRecommendationAction.ACTION_REBOOK,
                budget_amount__isnull=False,
            ),
            DemoBudgetTarget.objects.filter(
                tenant_id=1, month__in=[date(2026, 10, 1), date(2026, 11, 1)]
            ),
            Event.objects.filter(tenant_id=1, date__date__gte=date(2026, 11, 1)),
        ):
            sql, _ = qs.query.get_compiler("default").as_sql()
            assert "SELECT" in sql

    def test_upgraded_resolvers_use_run_offthread_not_thread_sensitive_true(self):
        from brand_insights.schema import BrandInsightPacingQueries, BrandInsightQueries
        from events.campaign_pnl import CampaignPnlQueries
        from pilot.schema import PilotQueries
        from recaps.report_types import CampaignReportQueries

        resolvers = [
            BrandInsightQueries.tenant_store_insights,
            BrandInsightQueries.brand_insight_review,
            BrandInsightPacingQueries.demo_budget_pacing_and_leaderboard,
            BrandInsightPacingQueries.today_attention_queue,
            PilotQueries.workspace_overview,
            PilotQueries.brand_cost_dashboard,
            PilotQueries.finance_exception_queue,
            PilotQueries.retailer_pos_dashboard,
            PilotQueries.multi_brand_portfolio,
            PilotQueries.weekly_buyer_store_report,
            PilotQueries.executive_snapshot,
            CampaignPnlQueries.campaign_cost,
            CampaignReportQueries.tenant_kpi_comparison,
            CampaignReportQueries.tenant_insights,
            CampaignReportQueries.tenant_goals,
            CampaignReportQueries.tenant_ba_leaderboard,
            CampaignReportQueries.tenant_field_sampling_report,
            CampaignReportQueries.tenant_field_cadence,
            CampaignReportQueries.client_today_completion,
        ]
        for field in resolvers:
            fn = getattr(field, "base_resolver", None)
            wrapped = fn.wrapped_func if fn is not None else field
            src = inspect.getsource(wrapped)
            assert "run_offthread" in src, f"{wrapped.__qualname__} missing run_offthread"
            assert (
                "thread_sensitive=True" not in src
            ), f"{wrapped.__qualname__} still uses thread_sensitive=True"

    def test_graphql_sdl_exposes_all_wave14_fields_and_territory_args(self):
        from config.schema_client import schema_clients

        sdl = schema_clients.as_str()

        def _block(type_header: str) -> str:
            idx = sdl.index(type_header)
            return sdl[idx : sdl.index("}", idx) + 1]

        cell_sdl = _block("type EfficiencyHeatmapCell {")
        assert "samplesPerHour: Float" in cell_sdl

        goal_sdl = _block("type TenantGoalItem {")
        for expected in (
            "expectedPacePct: Float!",
            "paceGapPts: Float!",
            "paceStatus: String!",
            "projectedYearEnd: Int!",
            "projectedHitDate: String",
            "remainingNeeded: Int!",
            "requiredMonthlyRate: Int!",
            "avgPerDemo: Float",
            "estimatedDemosNeeded: Int",
            "scheduledDemosRemaining: Int!",
        ):
            assert expected in goal_sdl, f"Missing {expected} in TenantGoalItem"

        driver_sdl = _block("type ChangeDriver {")
        for expected in (
            "dimension: String!",
            "key: String!",
            "label: String!",
            "metric: String!",
            "delta: Float!",
            "priorValue: Float!",
            "currentValue: Float!",
            "direction: String!",
            "shareOfChangePct: Float",
        ):
            assert expected in driver_sdl, f"Missing {expected} in ChangeDriver"

        wc_sdl = _block("type WhatChanged {")
        assert "conversionDeltaPts: Float" in wc_sdl
        assert "drivers: [ChangeDriver!]!" in wc_sdl

        ba_sdl = _block("type BaLeaderboardEntry {")
        for expected in (
            "reliabilityPct: Float",
            "unitsSold: Int!",
            "conversionPct: Float",
            "hoursWorked: Float!",
            "samplesPerHour: Float",
            "unitsPerHour: Float",
            "conversionVsBannerAvgPts: Float",
        ):
            assert expected in ba_sdl, f"Missing {expected} in BaLeaderboardEntry"

        for qname in (
            "tenantKpis(",
            "tenantKpiComparison(",
            "tenantInsights(",
            "tenantGoals(",
            "tenantBaLeaderboard(",
            "tenantFieldSamplingReport(",
            "tenantFieldCadence(",
            "clientTodayCompletion(",
        ):
            line = next(ln for ln in sdl.splitlines() if qname in ln)
            assert "states: [String!]" in line, f"{qname} missing states arg"
            assert "chains: [String!]" in line, f"{qname} missing chains arg"
