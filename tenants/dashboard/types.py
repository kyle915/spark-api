"""
GraphQL types for dashboard queries.

This module defines all response types for Event Dashboard and Recap Dashboard data queries.
"""
from __future__ import annotations

import strawberry
from typing import List

# Shared Filter Option Types (used by both Event and Recap Dashboards)


@strawberry.type
class DistributorOption:
    """Distributor option for filters."""
    id: strawberry.ID
    name: str


@strawberry.type
class RetailerOption:
    """Retailer/RMM option for filters."""
    id: strawberry.ID
    name: str
    address: str


@strawberry.type
class QuarterOption:
    """Quarter option for filters."""
    value: str  # e.g., "Q1 2025"
    label: str  # e.g., "Q1 2025"


@strawberry.type
class TenantOption:
    """Tenant option for filters."""
    id: strawberry.ID
    name: str


@strawberry.type
class EventDashboardFilterOptions:
    """Available filter options for Event Dashboard."""
    distributors: List[DistributorOption] | None = None
    rmms: List[RetailerOption] | None = None  # RMM = Retailer
    quarters: List[QuarterOption] | None = None
    tenants: List[TenantOption] | None = None


@strawberry.type
class ComparisonValues:
    """Period-over-period comparison values."""
    total_events: int
    consumers_sampled: int
    # 0.0 when nobody answered; the base beside it is null then.
    brand_awareness: float
    purchase_intent: float
    brand_awareness_base: int | None = None
    purchase_intent_base: int | None = None


@strawberry.type
class EventDashboardMetrics:
    """Key metrics for Event Dashboard."""
    total_events: int
    consumers_sampled: int
    # Percentages. None = the tenant's recaps carry no awareness/intent
    # data at all (e.g. Girl Beer's template never asks) — the FE renders
    # "—" instead of a misleading 0.0%. Not rounded: the page rounds once, when
    # it prints, so 1,262 of 2,406 is 52% and not 52.5%, then 53%.
    brand_awareness: float | None
    purchase_intent: float | None
    comparison_period: str | None = None  # e.g., "Q4 2024"
    comparison_values: ComparisonValues | None = None
    # Consumers sampled on recaps that recorded an answer and a sampled count.
    # Not the number of people asked, which is not recorded. None when no
    # recap recorded both.
    brand_awareness_base: int | None = None
    purchase_intent_base: int | None = None


@strawberry.type
class MonthlyDataPoint:
    """Monthly performance data point."""
    month: str  # e.g., "2025-01"
    consumers_sampled: int
    willing_to_purchase: int
    conversion_rate: float  # Percentage
    events_count: int


@strawberry.type
class MonthlyPerformanceTrend:
    """Monthly performance trends chart data."""
    data_points: List[MonthlyDataPoint]


@strawberry.type
class BestMonth:
    """Best performing month."""
    month: str  # e.g., "2025-06"
    events_count: int
    consumers_count: int


@strawberry.type
class PerformanceInsights:
    """Performance insights section."""
    knew_about_brand: int
    # None = no awareness/intent data collected (see EventDashboardMetrics).
    knew_about_brand_percentage: float | None
    willing_to_purchase: int
    willing_to_purchase_percentage: float | None
    best_month: BestMonth | None = None
    # Percent change in events against last year. 0.0 when the two periods
    # can't be compared (see recaps.period_change).
    growth_rate: float


@strawberry.type
class RecentEvent:
    """Recent/upcoming event."""
    id: strawberry.ID
    name: str
    date: str  # ISO date string
    location: str  # RMM/Location name
    consumers: int
    intent_rate: float  # Percentage
    status: str  # "Upcoming", "Completed", etc.


@strawberry.type
class GoalProgress:
    """Single goal progress item: name, target, current, percentage complete."""

    name: str
    target: float
    current: float
    percentage_complete: float  # 0-100, or 0 if target is 0


@strawberry.type
class EventDashboard:
    """Main Event Dashboard response."""
    metrics: EventDashboardMetrics
    global_kpis: RecapGlobalKPIs
    monthly_trends: MonthlyPerformanceTrend
    performance_insights: PerformanceInsights
    recent_events: List[RecentEvent] | None = None
    goals_progress: List[GoalProgress] | None = None


# Recap Dashboard Types

@strawberry.type
class RecapDashboardFilterOptions:
    """Available filter options for Recap Dashboard."""
    distributors: List[DistributorOption] | None = None
    rmms: List[RetailerOption] | None = None  # RMM = Retailer
    quarters: List[QuarterOption] | None = None
    tenants: List[TenantOption] | None = None


@strawberry.type
class RecapGlobalKPIByRMM:
    """Global cans/packs sold KPI grouped by RMM."""
    rmm_id: strawberry.ID
    rmm_name: str
    single_cans_sold: int
    multi_packs_sold: int


@strawberry.type
class RecapGlobalKPIs:
    """Global cans/packs sold KPIs for Recap Dashboard."""
    single_cans_sold: int
    multi_packs_sold: int
    # Cans-equivalent of multi_packs_sold with the pack size parsed from
    # each custom field label ("6-packs Sold" → ×6; legacy packs keep the
    # historical ×12). The FE's old client-side ×12 overstated 6-pack
    # brands by 2× — use this instead.
    by_rmm: List[RecapGlobalKPIByRMM]
    pack_cans_equivalent: int = 0
    # Total units sold for tenants that DON'T break sales into cans/packs
    # (bread, etc.) — derived from the same two-tier matcher the recap list
    # uses (recaps.types._sold_units_from_fields). The FE shows this as a
    # single "Products sold" tile when single_cans_sold + multi_packs_sold
    # is 0, so non-drink tenants get a real number instead of empty drink
    # tiles. 0 for drink tenants (they show the cans/packs tiles instead).
    products_sold: int = 0


@strawberry.type
class RecapComparisonValues:
    """Period-over-period comparison values for Recap Dashboard."""
    total_consumers_sampled: int
    total_purchases: int
    conversion_rate: float
    revenue_generated: float


@strawberry.type
class RecapDashboardMetrics:
    """Key metrics for Recap Dashboard."""
    total_consumers_sampled: int
    total_purchases: int
    conversion_rate: float  # Percentage
    revenue_generated: float
    comparison_period: str | None = None  # e.g., "Q4 2024"
    comparison_values: RecapComparisonValues | None = None


@strawberry.type
class RecapMonthlyDataPoint:
    """Monthly performance data point for Recap Dashboard."""
    month: str  # e.g., "2025-01"
    consumers_sampled: int
    purchases: int
    conversion_rate: float  # Percentage
    revenue: float
    recaps_count: int


@strawberry.type
class RecapMonthlyTrends:
    """Monthly performance trends chart data for Recap Dashboard."""
    data_points: List[RecapMonthlyDataPoint]


@strawberry.type
class BestRecapMonth:
    """Best performing month for Recap Dashboard (month with most recaps)."""
    month: str  # e.g., "2025-06"
    recaps_count: int
    consumers_count: int


@strawberry.type
class TopConvertingMarket:
    """Market/retailer with the highest conversion rate (first by conversion desc)."""
    market_name: str
    conversion_rate: float  # Percentage (0-100+)


@strawberry.type
class MarketWithWillingness:
    """Market/retailer with the highest count of willing-to-purchase consumers."""
    market_name: str
    willing_count: int


@strawberry.type
class MarketWithBrandAwareness:
    """Market/retailer with the highest count of brand-aware consumers."""
    market_name: str
    brand_aware_count: int


@strawberry.type
class RecapPerformanceInsights:
    """Performance insights section for Recap Dashboard."""
    new_customers_sampled: int
    new_customers_percentage: float  # Percentage
    brand_awareness: int
    brand_awareness_percentage: float  # Percentage
    willing_to_purchase: int
    willing_to_purchase_percentage: float  # Percentage
    best_month: BestRecapMonth | None = None
    growth_rate: float  # Percentage (recaps growth vs last year)
    top_converting_market: TopConvertingMarket | None = None
    highest_willingness_to_buy: MarketWithWillingness | None = None
    strongest_brand_awareness: MarketWithBrandAwareness | None = None


@strawberry.type
class MarketPerformanceData:
    """Market performance data point."""
    market_id: strawberry.ID  # Retailer ID
    market_name: str  # Retailer name
    consumers: int
    purchases: int
    conversion: float  # Percentage
    demos: int  # total_engagements
    efficiency: float  # Calculated metric (percentage)


@strawberry.type
class MarketPerformanceAnalysis:
    """Market performance analysis section."""
    data_points: List[MarketPerformanceData]


@strawberry.type
class RMMPerformanceData:
    """RMM performance data point."""
    rmm_id: strawberry.ID  # Retailer ID
    rmm_name: str  # Retailer name
    consumers_sampled: int
    demos: int
    conversion_rate: float  # Percentage


@strawberry.type
class RMMPerformance:
    """RMM performance section."""
    data_points: List[RMMPerformanceData]


@strawberry.type
class RecapDashboard:
    """Main Recap Dashboard response."""
    metrics: RecapDashboardMetrics
    monthly_trends: RecapMonthlyTrends
    performance_insights: RecapPerformanceInsights
    market_analysis: MarketPerformanceAnalysis
    rmm_performance: RMMPerformance


# Insights Types

@strawberry.type
class InsightReport:
    """Individual insight report generated by AI."""
    id: strawberry.ID
    uuid: str
    title: str
    content: str
    priority: str  # "high", "medium", "low"
    createdAt: str


@strawberry.type
class Insights:
    """AI-generated insights analysis for a tenant."""
    id: strawberry.ID
    uuid: str
    tenantId: strawberry.ID
    fromDate: str  # ISO date string
    toDate: str  # ISO date string
    totalFeedbackCount: int
    reports: List[InsightReport]
    createdAt: str


@strawberry.type
class GoalUser:
    """Minimal user object embedded in Goal responses."""

    id: strawberry.ID
    uuid: str
    email: str
    first_name: str
    last_name: str


@strawberry.type
class Goal:
    """Per-user, per-tenant, per-year goals (targets and optional current values for progress)."""

    id: strawberry.ID
    uuid: str
    tenant_id: strawberry.ID
    user: GoalUser
    user_id: strawberry.ID
    year: int
    event_target_goal: int | None = None
    consumer_sampling_goal: int | None = None
    brand_awareness_goal: float | None = None
    purchase_intent_goal: float | None = None
    female_participation_goal: float | None = None
    first_time_buyers_goal: int | None = None
    # Current values (populated when date range provided; used for progress)
    current_events_count: int | None = None
    current_consumer_sampling: int | None = None
    current_brand_awareness: float | None = None
    current_purchase_intent: float | None = None
    current_first_time_buyers: int | None = None
    current_female_participation: float | None = None


@strawberry.type
class EnqueueCreateGoalsForTenantPayload:
    """Result of enqueueCreateGoalsForTenant mutation."""

    success: bool
    enqueued: bool


@strawberry.type
class EnqueueCreateGoalsForAllTenantsPayload:
    """Result of enqueueCreateGoalsForAllTenants mutation."""

    success: bool
    enqueued: bool
