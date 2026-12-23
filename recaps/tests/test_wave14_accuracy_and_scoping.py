"""Wave 14 Track B1 verification tests:
- Live distributor `event_prefix` crash fixes (`recap_field_totals`, `photo_gallery`)
- Archived/unapproved guards (`client_counted_q`, `tenant_metro_breakdown`, `field_sampling_report`)
- Territory & distributor scoping parity (`tenant_overview`, `month_highlight`, `shelf_schema`, `territory.event_states_q`)
- Metric math reconciliation (`_sold_unit_lines`, `samples_distributed` precedence, `extract_state_code` counts)
- Legacy dashboard 1-to-N fan-out prevention, custom-recap wiring, `goals_service`, and `run_offthread`

Fast local unit + ORM SQL-compilation tests run in <1s on SQLite; full
PostgreSQL `@pytest.mark.django_db(transaction=True)` integration tests run in CI.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import date, datetime, timezone as dt_tz
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone

from events import models as event_models
from events.distributor_scope import recap_distributor_q
from recaps import metric_mapping
from recaps import models as recap_models
from recaps.aggregates import client_counted_q, exclude_non_aggregate_recaps
from recaps.field_sampling_report import (
    _windowed_recaps,
    build_field_sampling_report,
    field_callouts,
    locations_hit,
    samples_per_hour,
    sku_breakdown,
    upcoming_shifts,
)
from recaps.month_highlight import (
    MonthHighlight,
    MonthHighlightQueries,
    _pick_photo,
    build_month_highlight,
)
from recaps.photo_gallery import tenant_photo_gallery
from recaps.recap_field_totals import tenant_recap_field_totals
from recaps.report_service import CampaignReportKpis, _accumulate_custom
from recaps.shelf_check import (
    _SHELF_SUMMARY_FILE_ONLY_FIELDS,
    SHELF_CATEGORY_IREGEX,
    _image_q,
    shelf_summary,
)
from recaps.shelf_schema import ShelfCheckQueries
from recaps.tenant_overview import (
    _apply_recap_territory_and_distributor,
    _apply_request_territory_and_distributor,
    _approved_only,
    _custom_kpis_window,
    _custom_market_kpis,
    _filter_event_window,
    _grouped_count_state_or_address,
    _recaps_and_events_by_state,
    _tenant_event_recap_counts_window,
    _tenant_kpi_totals_window,
    emails_collected_metrics,
    sales_program_metrics,
    tenant_activation_breakdown,
    tenant_event_recap_counts,
    tenant_field_cadence,
    tenant_kpi_comparison,
    tenant_kpi_totals,
    tenant_market_performance,
    tenant_metro_breakdown,
    tenant_monthly_trend,
    tenant_program_health,
)
from tenants.dashboard.goals_service import _event_date_range_q
from tenants.dashboard.queries import (
    DashboardQueries,
    _sum_custom_recap_metrics_for_events,
)
from utils.graphql.territory import event_states_q, request_states_q

REPO_ROOT = Path(__file__).resolve().parents[2]


def _compile(qs) -> tuple[str, tuple]:
    sql, params = qs.query.get_compiler("default").as_sql()
    assert "SELECT" in sql.upper()
    return sql, params


# ---------------------------------------------------------------------------
# 1. Live distributor `event_prefix` crash fixes
# ---------------------------------------------------------------------------


def test_distributor_event_prefix_no_longer_crashes_recap_field_totals_or_photo_gallery():
    # Source guard: zero `recap_distributor_q(..., prefix=...)` calls remain.
    for rel in ("recaps/recap_field_totals.py", "recaps/photo_gallery.py"):
        src = (REPO_ROOT / rel).read_text()
        assert "recap_distributor_q(" in src
        assert 'prefix="custom_recap__event__"' in src
        assert 'recap_distributor_q(distributor_ids, prefix=' not in src

    # Direct SQL compilation with event_prefix="custom_recap__event__"
    for model in (recap_models.CustomFieldValue, recap_models.CustomRecapFile):
        sql, _ = _compile(
            model.objects.filter(
                recap_distributor_q([10, 20], event_prefix="custom_recap__event__")
            )
        )
        assert "distributor_id" in sql

    # Exercise tenant_recap_field_totals with distributor_ids=[7] (must not TypeError)
    fake_qs = MagicMock()
    fake_qs.filter.return_value = fake_qs
    fake_qs.order_by.return_value = fake_qs
    fake_qs.values_list.return_value.iterator.return_value = iter([])

    fake_cr_qs = MagicMock()
    fake_cr_qs.values_list.return_value.distinct.return_value = [1]
    fake_cf_qs = MagicMock()
    fake_cf_qs.values_list.return_value = [(10, "Single cans sold", "number")]

    with (
        patch.object(recap_models.CustomRecap.objects, "filter", return_value=fake_cr_qs),
        patch.object(recap_models.CustomField.objects, "filter", return_value=fake_cf_qs),
        patch.object(recap_models.CustomFieldValue.objects, "filter", return_value=fake_qs),
    ):
        res = tenant_recap_field_totals(
            1,
            None,
            None,
            one_per_booth_day=False,
            distributor_ids=[7],
        )
    assert res == []

    # Exercise tenant_photo_gallery with distributor_ids=[7] (must not TypeError)
    fake_pg_qs = MagicMock()
    fake_pg_qs.filter.return_value = fake_pg_qs
    fake_pg_qs.exclude.return_value = fake_pg_qs
    fake_pg_qs.annotate.return_value = fake_pg_qs
    fake_pg_qs.values_list.return_value.distinct.return_value = []
    fake_pg_qs.count.return_value = 0
    fake_pg_qs.select_related.return_value.order_by.return_value.__getitem__.return_value = []

    with patch("recaps.photo_gallery._base_queryset", return_value=fake_pg_qs):
        gallery = tenant_photo_gallery(tenant_id=1, distributor_ids=[7])
    assert gallery["total"] == 0
    assert gallery["photos"] == []


# ---------------------------------------------------------------------------
# 2. Archived/unapproved guards, territory/distributor scoping & query collapse
# ---------------------------------------------------------------------------


def test_client_counted_q_enforces_approved_and_non_archived_and_compiles():
    for prefix, model in (
        ("", recap_models.Recap),
        ("", recap_models.CustomRecap),
        ("recap__", recap_models.ConsumerEngagements),
        ("custom_recap__", recap_models.CustomFieldValue),
        ("custom_recap__", recap_models.CustomRecapFile),
    ):
        q = client_counted_q(prefix)
        sql, _params = _compile(model.objects.filter(q))
        where = sql.split(" WHERE ", 1)[1]
        assert "approved" in where
        assert "archived_at" in where
        assert "IS NULL" in where.upper()

    # _approved_only stays byte-for-byte identical to client_counted_q
    qs = recap_models.Recap.objects.all()
    assert str(_approved_only(qs, "").query) == str(qs.filter(client_counted_q("")).query)


def test_event_states_q_guards_address_icontains_behind_null_state_and_location():
    for code in ("IN", "OR", "DE", "LA", "ME", "OH"):
        ev_q = event_states_q([code])
        assert ev_q is not None
        sql, _ = _compile(event_models.Event.objects.filter(ev_q))
        assert '"state_id" IS NULL' in sql or "state_id IS NULL" in sql
        assert '"location_id" IS NULL' in sql or "location_id IS NULL" in sql

        # Also verify prefixed usage (Recap / CustomRecap / CustomFieldValue)
        pref_q = event_states_q([code], prefix="event__")
        assert pref_q is not None
        sql_r, _ = _compile(recap_models.CustomRecap.objects.filter(pref_q))
        assert "state_id" in sql_r and "IS NULL" in sql_r.upper()

    # Structure parity with request_states_q: address fallback is inside an AND
    # branch with state__isnull=True and location__isnull=True, never a bare top-level OR.
    ev_q = event_states_q(["IN"])
    req_q = request_states_q(["IN"])
    assert ev_q is not None and req_q is not None

    def _find_address_parent(node):
        for child in node.children:
            if isinstance(child, Q):
                if any(
                    isinstance(gc, Q)
                    and any(
                        isinstance(leaf, tuple) and "address__icontains" in leaf[0]
                        for leaf in gc.children
                    )
                    for gc in child.children
                ):
                    return child
                found = _find_address_parent(child)
                if found is not None:
                    return found
        return None

    parent_and = _find_address_parent(ev_q)
    assert parent_and is not None
    assert parent_and.connector == Q.AND
    assert ("state__isnull", True) in parent_and.children
    assert ("location__isnull", True) in parent_and.children


def test_tenant_overview_functions_accept_territory_and_distributor_kwargs():
    expected_kw = ("states", "chains", "distributor_ids")
    for fn in (
        tenant_kpi_totals,
        _tenant_kpi_totals_window,
        tenant_event_recap_counts,
        _tenant_event_recap_counts_window,
        tenant_kpi_comparison,
        tenant_monthly_trend,
        tenant_metro_breakdown,
        tenant_activation_breakdown,
        tenant_program_health,
        tenant_field_cadence,
        sales_program_metrics,
        emails_collected_metrics,
    ):
        sig = inspect.signature(fn)
        for kw in expected_kw:
            assert kw in sig.parameters, f"{fn.__name__} missing kwarg {kw}"
            assert sig.parameters[kw].default is None

    # tenant_metro_breakdown defaults to approved_only=True
    metro_sig = inspect.signature(tenant_metro_breakdown)
    assert metro_sig.parameters["approved_only"].default is True

    # Request territory + distributor helper compiles cleanly
    req_qs = _apply_request_territory_and_distributor(
        event_models.Request.objects.filter(tenant_id=1, deleted_at__isnull=True),
        states=["TX", "CA"],
        chains=["Whole Foods"],
        distributor_ids=[11, 12],
    )
    sql, _ = _compile(req_qs)
    assert "distributor_id" in sql


def test_tenant_event_recap_counts_window_collapses_to_two_aggregates_and_deducts_overlap():
    # Case 1: Single shape (custom only) -> strictly 2 aggregate queries, no overlap query
    leg_qs = MagicMock()
    leg_qs.aggregate.return_value = {"recaps": 0, "events": 0}
    cust_qs = MagicMock()
    cust_qs.aggregate.return_value = {"recaps": 9, "events": 5}

    with (
        patch("recaps.tenant_overview._apply_recap_territory_and_distributor", side_effect=[leg_qs, cust_qs]),
        patch.object(event_models.Event.objects, "filter") as mock_ev_filter,
    ):
        events, recaps = _tenant_event_recap_counts_window(1, None)
    assert (events, recaps) == (5, 9)
    leg_qs.aggregate.assert_called_once()
    cust_qs.aggregate.assert_called_once()
    leg_qs.count.assert_not_called()
    cust_qs.count.assert_not_called()
    leg_qs.values_list.assert_not_called()
    cust_qs.values_list.assert_not_called()
    mock_ev_filter.assert_not_called()

    # Case 2: Both shapes present -> inclusion-exclusion deducts shared events
    leg_qs2 = MagicMock()
    leg_qs2.aggregate.return_value = {"recaps": 4, "events": 3}
    leg_qs2.filter.return_value = leg_qs2
    cust_qs2 = MagicMock()
    cust_qs2.aggregate.return_value = {"recaps": 5, "events": 4}
    cust_qs2.filter.return_value = cust_qs2
    mock_overlap_qs = MagicMock()
    mock_overlap_qs.filter.return_value.count.return_value = 1

    with (
        patch("recaps.tenant_overview._apply_recap_territory_and_distributor", side_effect=[leg_qs2, cust_qs2]),
        patch.object(event_models.Event.objects, "filter", return_value=mock_overlap_qs),
    ):
        events2, recaps2 = _tenant_event_recap_counts_window(1, None)
    assert (events2, recaps2) == (6, 9)  # 3 + 4 - 1 = 6 distinct events, 4 + 5 = 9 recaps

    # SQL compilation of the overlap Exists query with window + territory + distributor
    window = (
        datetime(2026, 1, 1, tzinfo=dt_tz.utc),
        datetime(2026, 12, 31, tzinfo=dt_tz.utc),
    )
    real_leg = _apply_recap_territory_and_distributor(
        _approved_only(
            _filter_event_window(
                recap_models.Recap.objects.filter(event__tenant_id=1), "event__", window
            ),
            "",
        ),
        is_custom=False,
        states=["TX"],
        chains=["H-E-B"],
        distributor_ids=[5],
    )
    real_cust = _apply_recap_territory_and_distributor(
        _approved_only(
            _filter_event_window(
                recap_models.CustomRecap.objects.filter(tenant_id=1), "event__", window
            ),
            "",
        ),
        is_custom=True,
        states=["TX"],
        chains=["H-E-B"],
        distributor_ids=[5],
    )
    overlap_qs = event_models.Event.objects.filter(tenant_id=1).filter(
        Exists(real_leg.filter(event_id=OuterRef("pk"))),
        Exists(real_cust.filter(event_id=OuterRef("pk"))),
    )
    sql, _ = _compile(overlap_qs)
    assert "EXISTS" in sql.upper()
    assert "archived_at" in sql


def test_field_sampling_report_enforces_archived_approved_and_scoping_sql():
    start = datetime(2026, 6, 1, tzinfo=dt_tz.utc)
    end = datetime(2026, 6, 30, tzinfo=dt_tz.utc)

    # Signature parity across all public functions
    for fn in (
        _windowed_recaps,
        sku_breakdown,
        samples_per_hour,
        field_callouts,
        build_field_sampling_report,
    ):
        params = inspect.signature(fn).parameters
        for kw in ("approved_only", "states", "chains", "distributor_ids"):
            assert kw in params, f"{fn.__name__} missing {kw}"
    for fn in (locations_hit, upcoming_shifts):
        params = inspect.signature(fn).parameters
        for kw in ("states", "chains", "distributor_ids"):
            assert kw in params, f"{fn.__name__} missing {kw}"

    # approved_only=False: still enforces archived_at__isnull=True, omits approved=True
    qs_staff = _windowed_recaps(
        1,
        start,
        end,
        approved_only=False,
        states=["FL"],
        chains=["Sprouts"],
        distributor_ids=[3],
    )
    sql_staff, _ = _compile(qs_staff)
    where_staff = sql_staff.split(" WHERE ", 1)[1]
    assert "archived_at" in where_staff
    assert "distributor_id" in where_staff
    assert "approved" not in where_staff

    # approved_only=True: enforces BOTH approved=True and archived_at__isnull=True
    qs_client = _windowed_recaps(
        1,
        start,
        end,
        approved_only=True,
        states=["FL"],
        chains=["Sprouts"],
        distributor_ids=[3],
    )
    sql_client, _params_client = _compile(qs_client)
    where_client = sql_client.split(" WHERE ", 1)[1]
    assert "archived_at" in where_client
    assert "approved" in where_client
    assert "distributor_id" in where_client


def test_month_highlight_scoping_caching_and_run_offthread():
    # Resolver signature accepts optional states & chains and uses run_offthread
    resolver_src = inspect.getsource(MonthHighlightQueries.month_highlight)
    assert "run_offthread" in resolver_src
    assert "sync_to_async" not in resolver_src
    assert "user_distributor_ids" in resolver_src

    res_params = inspect.signature(MonthHighlightQueries.month_highlight).parameters
    assert "states" in res_params and res_params["states"].default is None
    assert "chains" in res_params and res_params["chains"].default is None

    # build_month_highlight uses cached_tenant_report with scoped cache keys
    seen_calls: list[tuple] = []

    def _fake_cached(name, tid, params, fn, **kwargs):
        seen_calls.append((name, tid, dict(params)))
        return fn()

    with (
        patch("recaps.report_cache.cached_tenant_report", side_effect=_fake_cached),
        patch("recaps.explain_facts.recap_facts", return_value=[]) as mock_facts,
    ):
        res = build_month_highlight(
            42,
            "2026-10",
            states=["tx", "CA"],
            chains=[" Whole Foods "],
            distributor_ids=[9, 2],
        )
    assert res is None  # < MIN_MONTH_RECAPS
    assert len(seen_calls) == 1
    assert seen_calls[0] == (
        "month_highlight_v2",
        42,
        {
            "month": "2026-10",
            "states": ["CA", "TX"],
            "chains": ["Whole Foods"],
            "dist": [2, 9],
        },
    )
    mock_facts.assert_called_once_with(
        42,
        date(2026, 10, 1),
        date(2026, 10, 31),
        states=["CA", "TX"],
        chains=["Whole Foods"],
        distributor_ids=[2, 9],
    )

    # _pick_photo compiles with territory + distributor_ids (event_prefix="custom_recap__event__")
    fake_photo_qs = MagicMock()
    fake_photo_qs.exclude.return_value = fake_photo_qs
    fake_photo_qs.select_related.return_value = fake_photo_qs
    fake_photo_qs.filter.return_value = fake_photo_qs
    fake_photo_qs.order_by.return_value = fake_photo_qs
    fake_photo_qs.__getitem__.return_value = []
    with patch("recaps.photo_gallery._base_queryset", return_value=fake_photo_qs):
        assert (
            _pick_photo(
                42,
                date(2026, 10, 1),
                date(2026, 10, 31),
                [],
                states=["TX"],
                chains=["H-E-B"],
                distributor_ids=[5],
            )
            is None
        )

    # Resolver calls build_month_highlight with user_distributor_ids via run_offthread
    fake_info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=7)))
    )
    fake_highlight = MonthHighlight(
        month="2026-10",
        label="October 2026",
        caption="Test",
        caption_source="template",
        recaps=6,
        store=None,
        quote=None,
        photo=None,
    )

    async def _fake_scope(_info, _tid):
        return 42, False

    with (
        patch("recaps.explain_schema._scope", side_effect=_fake_scope),
        patch("events.distributor_scope.user_distributor_ids", return_value=[3, 8]),
        patch("recaps.month_highlight.build_month_highlight", return_value=fake_highlight) as mock_build,
    ):
        out = asyncio.run(
            MonthHighlightQueries().month_highlight(
                fake_info,
                "42",
                "2026-10",
                states=["TX"],
                chains=["H-E-B"],
            )
        )
    assert out == fake_highlight
    mock_build.assert_called_once_with(
        42,
        "2026-10",
        states=["TX"],
        chains=["H-E-B"],
        distributor_ids=[3, 8],
    )


def test_shelf_voice_hub_distributor_scope_offthread_and_shelf_summary_caching_only():
    # shelf_voice_hub uses run_offthread, not sync_to_async
    hub_src = inspect.getsource(ShelfCheckQueries.shelf_voice_hub)
    assert "run_offthread" in hub_src
    assert "sync_to_async" not in hub_src
    assert "user_distributor_ids" in hub_src

    fake_info = SimpleNamespace(
        context=SimpleNamespace(request=SimpleNamespace(user=SimpleNamespace(id=15)))
    )

    async def _allow_tenant(_user):
        return False, {42}

    # Case A: build_shelf_voice_hub does NOT accept distributor_ids -> fail-closed unavailable
    def _hub_without_dist(tenant_id, start, end, *, states=None, chains=None):
        raise AssertionError("Should not run unfiltered for distributor-scoped user")

    with (
        patch("recaps.shelf_schema._accessible_tenants", side_effect=_allow_tenant),
        patch("events.distributor_scope.user_distributor_ids", return_value=[99]),
        patch("recaps.shelf_voice_hub.build_shelf_voice_hub", _hub_without_dist),
    ):
        res_blocked = asyncio.run(
            ShelfCheckQueries().shelf_voice_hub(fake_info, "42")
        )
    assert res_blocked.status == "unavailable"
    assert res_blocked.audited_visits == 0

    # Case B: build_shelf_voice_hub DOES accept distributor_ids -> passes dids through
    received_kwargs: dict = {}

    def _hub_with_dist(
        tenant_id, start, end, *, states=None, chains=None, distributor_ids=None
    ):
        received_kwargs["distributor_ids"] = distributor_ids
        return {
            "status": "ready",
            "start_date": "2026-10-01",
            "end_date": "2026-10-31",
            "audited_visits": 2,
            "unread_visits": 0,
            "on_shelf_count": 2,
            "not_found_count": 0,
            "unclear_count": 0,
            "osa_rate_pct": 100.0,
            "price_tag_visible_count": 2,
            "missing_tag_count": 0,
            "price_tag_rate_pct": 100.0,
            "oos_gaps_count": 0,
            "avg_facings": 4.0,
            "median_price": "3.99",
            "min_price": "3.99",
            "max_price": "3.99",
            "priced_visits_count": 2,
            "stores": [],
            "shelf_photos": [],
            "before_after_pairs": [],
            "competitor_markets": [],
            "competitor_promos": [],
        }

    with (
        patch("recaps.shelf_schema._accessible_tenants", side_effect=_allow_tenant),
        patch("events.distributor_scope.user_distributor_ids", return_value=[99]),
        patch("recaps.shelf_voice_hub.build_shelf_voice_hub", _hub_with_dist),
    ):
        res_ok = asyncio.run(ShelfCheckQueries().shelf_voice_hub(fake_info, "42"))
    assert res_ok.status == "ready"
    assert res_ok.audited_visits == 2
    assert received_kwargs["distributor_ids"] == [99]

    # shelf_summary uses cached_tenant_report with normalized scope params
    seen_cache_params: list[dict] = []

    def _fake_report_cache(name, tid, params, fn, **kwargs):
        seen_cache_params.append({"name": name, "tid": tid, "params": params})
        return {"visits": 0, "on_shelf": 0, "not_found": 0, "unclear": 0, "price_tag": 0, "unread_visits": 0, "not_found_stores": [], "not_found_more": 0}

    with patch("recaps.report_cache.cached_tenant_report", side_effect=_fake_report_cache):
        shelf_summary(
            42,
            date(2026, 10, 1),
            date(2026, 10, 31),
            states=["tx"],
            chains=["H-E-B"],
            distributor_ids=[7, 2],
        )
    assert seen_cache_params == [
        {
            "name": "shelf_summary",
            "tid": 42,
            "params": {
                "start": "2026-10-01",
                "end": "2026-10-31",
                "states": ["TX"],
                "chains": ["H-E-B"],
                "dist": [2, 7],
            },
        }
    ]

    # .only(...) projection on CustomRecapFile + ShelfReading + ShelfReadingCorrection
    files_qs = (
        recap_models.CustomRecapFile.objects.filter(
            custom_recap_id__in=[1, 2],
            file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
        )
        .filter(_image_q())
        .select_related("shelf_reading", "shelf_correction")
        .only(*_SHELF_SUMMARY_FILE_ONLY_FIELDS)
    )
    sql, _ = _compile(files_qs)
    select_clause = sql.split(" FROM ")[0]
    assert "product_on_shelf" in select_clause
    assert "price_tag_visible" in select_clause
    assert "out_of_stock_gap" in select_clause
    # Staff-only ShelfReadingCorrection.note & corrected_by_id must NOT be projected
    assert '"note"' not in select_clause and ".note" not in select_clause
    assert "corrected_by_id" not in select_clause


# ---------------------------------------------------------------------------
# 3. Metric Math Reconciliation
# ---------------------------------------------------------------------------


def test_cans_and_packs_use_sold_unit_lines_excluding_inventory_and_rollups():
    def _fake_custom_recap(pairs):
        cfvs = [
            SimpleNamespace(
                custom_field_id=idx + 1,
                custom_field=SimpleNamespace(id=idx + 1, pk=idx + 1, name=name),
                value=val,
            )
            for idx, (name, val) in enumerate(pairs)
        ]
        return SimpleNamespace(
            total_engagements=0,
            custom_field_value=SimpleNamespace(all=lambda: cfvs),
            custom_recap_product_sample=SimpleNamespace(all=lambda: []),
        )

    # Case 1: SKU lines present + inventory cans/packs -> inventory fields must NOT inflate cans_sold/packs_sold
    kpis1 = CampaignReportKpis()
    pairs1 = [
        ("Units sold: Mango 12oz", "10"),
        ("Remaining cans in cooler", "50"),
        ("Leftover packs in storage", "12"),
    ]
    _accumulate_custom(_fake_custom_recap(pairs1), kpis1, confirmed={})
    assert kpis1.products_sold == 10
    assert kpis1.cans_sold == 0
    assert kpis1.packs_sold == 0

    # Case 2: Granular cans + packs + rollup "Total cans sold" + giveaway cans -> no double-counting
    kpis2 = CampaignReportKpis()
    pairs2 = [
        ("Single cans sold", "12"),
        ("6-Packs sold", "3"),
        ("Total cans sold", "15"),
        ("Cans given away", "40"),
    ]
    _accumulate_custom(_fake_custom_recap(pairs2), kpis2, confirmed={})
    assert kpis2.products_sold == 15
    assert kpis2.cans_sold == 12
    assert kpis2.packs_sold == 3

    # Case 3: Staff-confirmed IGNORE on an inventory can field -> excluded in BOTH report_service & _custom_kpis_window
    confirmed = {
        1: (metric_mapping.UNITS_SOLD_SINGLE, None),
        2: (metric_mapping.UNITS_SOLD_PACK, 6),
        3: (metric_mapping.NONE, None),
    }
    kpis3 = CampaignReportKpis()
    pairs3 = [
        ("Singles moved", "8"),
        ("Multi-units moved", "4"),
        ("Remaining cans in cooler", "60"),
    ]
    _accumulate_custom(_fake_custom_recap(pairs3), kpis3, confirmed=confirmed)
    assert kpis3.products_sold == 12
    assert kpis3.cans_sold == 8
    assert kpis3.packs_sold == 4

    # Verify _custom_kpis_window produces identical numbers for Cases 1, 2, and 3
    for expected_products, expected_cans, expected_packs, raw_pairs, fmap_confirmed in (
        (10, 0, 0, pairs1, {}),
        (15, 12, 3, pairs2, {}),
        (12, 8, 4, pairs3, confirmed),
    ):
        tagged_map = {
            idx + 1: metric_mapping.tag_name(name, idx + 1, fmap_confirmed)
            for idx, (name, _val) in enumerate(raw_pairs)
        }
        fake_rows = [(100, idx + 1, val) for idx, (_name, val) in enumerate(raw_pairs)]
        fake_cfv_qs = MagicMock()
        fake_cfv_qs.values_list.return_value.order_by.return_value.iterator.return_value = iter(
            fake_rows
        )
        with (
            patch("recaps.tenant_overview._sum", return_value=0),
            patch("recaps.tenant_overview.kpi_field_map_for_templates", return_value=tagged_map),
            patch("recaps.tenant_overview._scoped_rows", return_value=fake_cfv_qs),
            patch(
                "recaps.tenant_overview._apply_recap_territory_and_distributor",
                return_value=fake_cfv_qs,
            ),
        ):
            out = _custom_kpis_window(1, None)
        assert out["products_sold"] == expected_products
        assert out["cans_sold"] == expected_cans
        assert out["packs_sold"] == expected_packs


def test_samples_distributed_precedence_matches_tenant_kpi_totals_in_market_and_metro():
    # Precedence: consumers_reached FIRST -> samples_given_total -> structured_samples
    cases = [
        # (consumers_sampled, samples_given, structured_qty, expected_samples_distributed)
        ("120", "90", 30, 120),
        (None, "90", 30, 90),
        (None, None, 30, 30),
    ]
    for consumers_val, given_val, structured_qty, expected in cases:
        tagged = {1: "Consumers Sampled", 2: "Total Samples Given Out"}
        cfv_rows_kpi = []
        cfv_rows_mkt = []
        cfv_rows_metro = []
        if consumers_val is not None:
            cfv_rows_kpi.append((501, 1, consumers_val))
            cfv_rows_mkt.append((501, "TX", None, "Austin, TX", 1, consumers_val))
            cfv_rows_metro.append((501, 1, consumers_val))
        if given_val is not None:
            cfv_rows_kpi.append((501, 2, given_val))
            cfv_rows_mkt.append((501, "TX", None, "Austin, TX", 2, given_val))
            cfv_rows_metro.append((501, 2, given_val))

        # 1. _custom_kpis_window (the KPI headline)
        mock_kpi_qs = MagicMock()
        mock_kpi_qs.values_list.return_value.order_by.return_value.iterator.return_value = iter(
            cfv_rows_kpi
        )
        with (
            patch("recaps.tenant_overview._sum", side_effect=[0, structured_qty]),
            patch("recaps.tenant_overview.kpi_field_map_for_templates", return_value=tagged),
            patch("recaps.tenant_overview._scoped_rows", return_value=mock_kpi_qs),
            patch("recaps.tenant_overview._apply_recap_territory_and_distributor", return_value=mock_kpi_qs),
        ):
            kpi_out = _custom_kpis_window(1, None)

        # 2. _custom_market_kpis (per-state breakdown)
        mock_mkt_cfv = MagicMock()
        mock_mkt_cfv.values_list.return_value.order_by.return_value.iterator.return_value = iter(
            cfv_rows_mkt
        )
        with (
            patch("recaps.tenant_overview._grouped_sum_state_or_address", side_effect=[{}, {"TX": structured_qty}]),
            patch("recaps.tenant_overview.kpi_field_map_for_templates", return_value=tagged),
            patch("recaps.tenant_overview._approved_only", return_value=mock_mkt_cfv),
            patch("recaps.tenant_overview._filter_event_window", return_value=mock_mkt_cfv),
        ):
            mkt_out = _custom_market_kpis(1)

        # 3. tenant_metro_breakdown (per-metro/week breakdown)
        evtdate = datetime(2026, 6, 10, 12, 0, tzinfo=dt_tz.utc)
        mock_metro_qs = MagicMock()
        mock_metro_qs.values_list.return_value = [(501, 701, "Miami — Wynwood · 6/10", evtdate, 10)]
        mock_sample_qs = MagicMock()
        mock_sample_qs.values_list.return_value = [(501, structured_qty)]
        mock_metro_cfv = MagicMock()
        mock_metro_cfv.values_list.return_value.order_by.return_value = cfv_rows_metro

        with (
            patch("recaps.tenant_overview._filter_event_window", return_value=mock_metro_qs),
            patch("recaps.tenant_overview._approved_only", return_value=mock_metro_qs),
            patch("recaps.tenant_overview._apply_recap_territory_and_distributor", return_value=mock_metro_qs),
            patch.object(recap_models.CustomRecapProductSample.objects, "filter", return_value=mock_sample_qs),
            patch("recaps.tenant_overview.kpi_field_map_for_templates", return_value=tagged),
            patch.object(recap_models.CustomFieldValue.objects, "filter", return_value=mock_metro_cfv),
        ):
            metro_out = tenant_metro_breakdown(
                1,
                datetime(2026, 6, 1, tzinfo=dt_tz.utc),
                datetime(2026, 6, 30, tzinfo=dt_tz.utc),
            )

        assert kpi_out["samples_distributed"] == expected
        assert mkt_out["TX"]["samples_distributed"] == expected
        assert metro_out["weeks"][0]["cells"]["Miami"]["samples_distributed"] == expected


def test_grouped_count_state_or_address_aligns_address_only_events():
    fake_qs = MagicMock()
    fake_qs.values.return_value.annotate.return_value.values_list.return_value = [
        ("TX", "100 Main St, Austin, TX 78701", 2),
        (None, "400 Congress Ave, Austin, TX 78701, USA", 3),
        ("", "500 Biscayne Blvd, Miami, FL 33132", 4),
        (None, "", 9),
    ]
    counts = _grouped_count_state_or_address(fake_qs, "state__code", "address")
    assert counts == {"TX": 5, "FL": 4}

    # Recaps are placed the same way, and an event is counted once per state.
    fake_qs.values.return_value.annotate.return_value.values_list.return_value = [
        ("TX", "100 Main St, Austin, TX 78701", 7, 2),
        (None, "400 Congress Ave, Austin, TX 78701, USA", 8, 1),
        ("", "500 Biscayne Blvd, Miami, FL 33132", 9, 4),
        (None, "", 10, 1),
    ]
    recaps, events = _recaps_and_events_by_state(fake_qs, "event__state__code", "event__address")
    assert recaps == {"TX": 3, "FL": 4}
    assert events == {"TX": {7, 8}, "FL": {9}}

    # tenant_market_performance places all three queries by state or address
    src = inspect.getsource(tenant_market_performance)
    assert src.count("_grouped_count_state_or_address(") == 1
    assert src.count("_recaps_and_events_by_state(") == 2
    assert "_grouped_count(" not in src

    # Compile real SQL for the address-fallback count query shapes
    for qs, sp, ap in (
        (event_models.Event.objects.filter(tenant_id=1), "state__code", "address"),
        (recap_models.Recap.objects.filter(event__tenant_id=1), "event__state__code", "event__address"),
    ):
        sql, _ = _compile(
            qs.values(sp, ap).annotate(_v=Count("id")).values_list(sp, ap, "_v")
        )
        assert "GROUP BY" in sql.upper()


# ---------------------------------------------------------------------------
# 4. Legacy Dashboard Fan-Out, Custom-Recap Wiring, Goals Service & run_offthread
# ---------------------------------------------------------------------------


def test_dashboard_queries_use_run_offthread_and_zero_sync_to_async():
    src = (REPO_ROOT / "tenants/dashboard/queries.py").read_text()
    assert "sync_to_async" not in src
    assert "run_offthread" in src

    for name in (
        "event_dashboard_filter_options",
        "event_dashboard",
        "recap_dashboard_filter_options",
        "recap_dashboard",
        "latest_insights",
        "goals",
        "goals_list",
    ):
        method_src = inspect.getsource(getattr(DashboardQueries, name))
        assert "run_offthread" in method_src, f"{name} must use run_offthread"
        assert "sync_to_async" not in method_src

    # Verify recap_dashboard never combines consumer_engagements__ joins with scalar Recap sums
    recap_dash_src = inspect.getsource(DashboardQueries.recap_dashboard)
    assert "consumer_engagements__total_consumer" not in recap_dash_src
    assert "consumer_engagements__willing_to_purchase_consumers" not in recap_dash_src
    assert "consumer_engagements__brand_aware_consumers" not in recap_dash_src
    # Verify non-sargable __date__gte was removed from approved_custom_recaps_queryset
    assert "event__date__date__gte" not in recap_dash_src
    assert "created_at__date__gte" not in recap_dash_src


def test_recap_dashboard_split_aggregation_sql_compiles():
    base_qs = recap_models.Recap.objects.filter(
        event__tenant_id=1, approved=True, archived_at__isnull=True
    )
    retailer_qs = base_qs.filter(retailer__isnull=False)
    ev_retailer_qs = base_qs.filter(
        retailer__isnull=True, event__request__retailer__isnull=False
    )

    querysets = [
        base_qs.annotate(month=TruncMonth("event__date"))
        .values("month")
        .annotate(
            recaps_count=Count("id"),
            purchases=Sum("products_sold", default=0),
            revenue=Sum("total_earnings", default=0),
        )
        .order_by("month"),
        recap_models.ConsumerEngagements.objects.filter(recap__in=base_qs)
        .annotate(month=TruncMonth("recap__event__date"))
        .values("month")
        .annotate(
            consumers=Sum("total_consumer", default=0),
            willing=Sum("willing_to_purchase_consumers", default=0),
        )
        .order_by("month"),
        retailer_qs.values("retailer_id", "retailer__name").annotate(
            purchases=Sum("products_sold", default=0),
            demos=Sum("total_engagements", default=0),
        ),
        recap_models.ConsumerEngagements.objects.filter(recap__in=retailer_qs)
        .values("recap__retailer_id", "recap__retailer__name")
        .annotate(
            consumers=Sum("total_consumer", default=0),
            willing=Sum("willing_to_purchase_consumers", default=0),
            brand_aware=Sum("brand_aware_consumers", default=0),
        ),
        ev_retailer_qs.values(
            "event__request__retailer_id", "event__request__retailer__name"
        ).annotate(
            purchases=Sum("products_sold", default=0),
            demos=Sum("total_engagements", default=0),
        ),
        recap_models.ConsumerEngagements.objects.filter(recap__in=ev_retailer_qs)
        .values(
            "recap__event__request__retailer_id",
            "recap__event__request__retailer__name",
        )
        .annotate(
            consumers=Sum("total_consumer", default=0),
            willing=Sum("willing_to_purchase_consumers", default=0),
            brand_aware=Sum("brand_aware_consumers", default=0),
        ),
    ]
    for qs in querysets:
        _compile(qs)


def test_event_dashboard_custom_recap_helper_populates_monthly_and_by_event():
    dt_oct = datetime(2026, 10, 12, 18, 0, tzinfo=dt_tz.utc)
    dt_nov = datetime(2026, 11, 5, 18, 0, tzinfo=dt_tz.utc)
    fake_rows = [
        # recap 10 (event 100, Oct): 50 consumers, 20 brand aware, 30 willing, 10 cans
        (10, 1, "Total number of consumers sampled", "50", 100, dt_oct),
        (10, 2, "How many knew about the brand?", "20", 100, dt_oct),
        (10, 3, "How many willing to purchase?", "30", 100, dt_oct),
        (10, 4, "Single cans sold", "10", 100, dt_oct),
        # recap 11 (event 101, Nov): 80 consumers, 40 willing, 2 6-packs
        (11, 1, "Total number of consumers sampled", "80", 101, dt_nov),
        (11, 3, "How many willing to purchase?", "40", 101, dt_nov),
        (11, 5, "6-Packs sold", "2", 101, dt_nov),
    ]
    fake_qs = MagicMock()
    fake_qs.annotate.return_value = fake_qs
    fake_qs.values_list.return_value = fake_rows

    with (
        patch.object(recap_models.CustomFieldValue.objects, "filter", return_value=fake_qs),
        patch("recaps.metric_mapping.confirmed_metrics", return_value={}),
    ):
        sums = _sum_custom_recap_metrics_for_events(
            event_models.Event.objects.none(),
            client_counted_q("custom_recap__"),
            include_monthly=True,
            include_by_event=True,
        )

    assert sums["consumers"] == 130
    assert sums["brand"] == 20
    assert sums["brand_base"] == 50
    assert sums["willing"] == 70
    assert sums["willing_base"] == 130
    assert sums["products_sold"] == 12
    assert sums["cans"] == 10
    assert sums["packs"] == 2
    assert sums["pack_cans"] == 12
    assert sums["by_month"]["2026-10"] == {
        "consumers": 50,
        "willing": 30,
        "willing_in_base": 30,
        "willing_base": 50,
    }
    assert sums["by_month"]["2026-11"] == {
        "consumers": 80,
        "willing": 40,
        "willing_in_base": 40,
        "willing_base": 80,
    }
    assert sums["by_event"][100] == {
        "consumers": 50,
        "willing_in_base": 30,
        "willing_base": 50,
    }
    assert sums["by_event"][101] == {
        "consumers": 80,
        "willing_in_base": 40,
        "willing_base": 80,
    }

    # Verify legacy monthly_trends query with Coalesce compiles cleanly
    legacy_monthly_qs = (
        recap_models.ConsumerEngagements.objects.filter(
            client_counted_q("recap__"),
            recap__event__tenant_id=1,
        )
        .annotate(
            month=TruncMonth(
                Coalesce(
                    "recap__event__date",
                    "recap__event__start_time",
                    "recap__event__request__date",
                )
            )
        )
        .values("month")
        .annotate(
            consumers_sampled=Sum("total_consumer", default=0),
            willing_to_purchase=Sum("willing_to_purchase_consumers", default=0),
            events_count=Count("recap__event_id", distinct=True),
        )
        .order_by("month")
    )
    _compile(legacy_monthly_qs)


def test_goals_service_date_range_is_sargable_and_sql_compiles():
    date_q = _event_date_range_q(date(2026, 1, 1), date(2026, 12, 31))
    events_qs = exclude_non_aggregate_recaps(
        event_models.Event.objects.exclude(request__deleted_at__isnull=False)
        .filter(tenant_id=1, rmm_asigned_id=2, exclude_from_dashboard=False)
        .filter(date_q),
        "",
    )
    ev_sql, _ = _compile(events_qs)
    # Index-friendly >= and < bounds; never non-sargable DATE(...) / __date__gte
    assert ">=" in ev_sql and "<" in ev_sql
    assert "django_datetime_cast_date" not in ev_sql
    assert "exclude_from_aggregates" in ev_sql

    legacy_qs = recap_models.ConsumerEngagements.objects.filter(
        client_counted_q("recap__"),
        recap__event__in=events_qs,
    )
    leg_sql, _ = _compile(legacy_qs)
    assert "approved" in leg_sql and "archived_at" in leg_sql

    custom_qs = exclude_non_aggregate_recaps(
        recap_models.CustomFieldValue.objects.filter(
            client_counted_q("custom_recap__"),
            custom_field_id__in=[1, 2],
            custom_recap__tenant_id=1,
            custom_recap__event__in=events_qs,
        ),
        "custom_recap__event__",
    )
    cust_sql, _ = _compile(custom_qs)
    assert "approved" in cust_sql
    assert "archived_at" in cust_sql
    assert "exclude_from_aggregates" in cust_sql


# ---------------------------------------------------------------------------
# PostgreSQL CI integration tests (skipped on local SQLite)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="Full Django DB migrations require PostgreSQL",
)
@pytest.mark.django_db(transaction=True)
class TestWave14PostgresIntegration:
    def test_event_states_q_does_not_false_match_short_state_codes_in_address(self):
        from django.contrib.auth import get_user_model
        from tenants.models import Role, Tenant

        User = get_user_model()
        role, _ = Role.objects.get_or_create(slug="spark_admin", defaults={"name": "Spark Admin"})
        sys_user = User.objects.create_user(
            username="w14_geo_sys", email="w14_geo@test.local", password="pw", role=role
        )

        tenant = Tenant.objects.create(name="Wave14 Geo", created_by=sys_user)
        tx = event_models.State.objects.create(
            name="Texas", code="TX", created_by=sys_user
        )
        ev_tx = event_models.Event.objects.create(
            name="TX Street Containing IN and LA",
            tenant=tenant,
            state=tx,
            address="100 Main St in La Plaza, Austin, TX 78701",
            created_by=sys_user,
        )
        ev_addr_only = event_models.Event.objects.create(
            name="Address-Only IN Event",
            tenant=tenant,
            state=None,
            location=None,
            address="200 Monument Cir, Indianapolis, IN 46204",
            created_by=sys_user,
        )

        matched_in = set(
            event_models.Event.objects.filter(tenant=tenant)
            .filter(event_states_q(["IN"]))
            .values_list("id", flat=True)
        )
        assert ev_tx.id not in matched_in
        assert ev_addr_only.id in matched_in

    def test_recap_dashboard_multi_engagement_rows_do_not_fan_out_scalars(self):
        from django.contrib.auth import get_user_model
        from tenants.dashboard.queries import DashboardQueries
        from tenants.models import Role, Tenant, TenantedUser

        cache.clear()
        User = get_user_model()
        role, _ = Role.objects.get_or_create(slug="client", defaults={"name": "Client"})
        user = User.objects.create_user(
            username="w14_fanout_client",
            email="w14_fanout@test.local",
            password="pw",
            role=role,
        )
        tenant = Tenant.objects.create(name="Wave14 Fanout", created_by=user)
        TenantedUser.objects.create(user=user, tenant=tenant, is_active=True)
        retailer = event_models.Retailer.objects.create(
            name="Fanout Mart",
            address="1 Main St",
            store_contact="1",
            tenant=tenant,
            created_by=user,
        )
        now = timezone.now()
        ev = event_models.Event.objects.create(
            name="Fanout Event",
            tenant=tenant,
            retailer=retailer,
            date=now,
            start_time=now,
            created_by=user,
        )
        recap = recap_models.Recap.objects.create(
            name="Single Recap",
            event=ev,
            retailer=retailer,
            total_engagements=50,
            products_sold=20,
            total_earnings=250.0,
            approved=True,
            created_by=user,
            updated_by=user,
        )
        # Attach TWO ConsumerEngagements rows to ONE Recap (would previously 2x fan out scalars!)
        recap_models.ConsumerEngagements.objects.create(
            recap=recap,
            total_consumer=30,
            first_time_consumers=10,
            brand_aware_consumers=15,
            willing_to_purchase_consumers=12,
            not_willing_consumers=18,
            created_by=user,
        )
        recap_models.ConsumerEngagements.objects.create(
            recap=recap,
            total_consumer=20,
            first_time_consumers=5,
            brand_aware_consumers=10,
            willing_to_purchase_consumers=8,
            not_willing_consumers=12,
            created_by=user,
        )

        info = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(user=user)))
        res = asyncio.run(DashboardQueries().recap_dashboard(info, filters=None))
        assert res.metrics.total_consumers_sampled == 50
        assert res.metrics.total_purchases == 20
        assert res.metrics.revenue_generated == 250.0
        assert len(res.monthly_trends.data_points) == 1
        pt = res.monthly_trends.data_points[0]
        assert pt.recaps_count == 1
        assert pt.purchases == 20
        assert pt.revenue == 250.0
        assert pt.consumers_sampled == 50
        assert res.rmm_performance.data_points[0].demos == 50
        assert res.rmm_performance.data_points[0].consumers_sampled == 50

    def test_client_counted_q_and_metro_breakdown_exclude_archived_and_unapproved(self):
        from django.contrib.auth import get_user_model
        from tenants.models import Role, Tenant

        User = get_user_model()
        role, _ = Role.objects.get_or_create(slug="spark_admin", defaults={"name": "Spark Admin"})
        user = User.objects.create_user(
            username="w14_arch_sys", email="w14_arch@test.local", password="pw", role=role
        )
        tenant = Tenant.objects.create(name="Wave14 Archive", created_by=user)
        et = event_models.EventType.objects.create(
            name="Field Sampling", tenant=tenant, created_by=user
        )
        tpl = recap_models.CustomRecapTemplate.objects.create(
            name="Field Sampling", event_type=et, tenant=tenant, created_by=user
        )
        now = datetime(2026, 6, 10, 18, 0, tzinfo=dt_tz.utc)
        ev = event_models.Event.objects.create(
            name="Miami — Wynwood · 6/10",
            tenant=tenant,
            event_type=et,
            date=now,
            start_time=now,
            created_by=user,
        )
        recap_models.CustomRecap.objects.create(
            name="Approved live",
            event=ev,
            tenant=tenant,
            custom_recap_template=tpl,
            total_engagements=25,
            approved=True,
            created_by=user,
        )
        recap_models.CustomRecap.objects.create(
            name="Approved archived",
            event=ev,
            tenant=tenant,
            custom_recap_template=tpl,
            total_engagements=100,
            approved=True,
            archived_at=timezone.now(),
            created_by=user,
        )
        recap_models.CustomRecap.objects.create(
            name="Unapproved",
            event=ev,
            tenant=tenant,
            custom_recap_template=tpl,
            total_engagements=200,
            approved=False,
            created_by=user,
        )

        totals = tenant_kpi_totals(tenant.id)
        assert totals.total_engagements == 25

        metro = tenant_metro_breakdown(
            tenant.id,
            datetime(2026, 6, 1, tzinfo=dt_tz.utc),
            datetime(2026, 6, 30, tzinfo=dt_tz.utc),
        )
        assert metro["metros"] == ["Miami"]
        cell = metro["weeks"][0]["cells"]["Miami"]
        assert cell["recap_count"] == 1
        assert cell["total_engagements"] == 25

    def test_goals_service_includes_custom_recaps_and_excludes_archived_unapproved(self):
        from django.contrib.auth import get_user_model
        from tenants.dashboard.goals_service import get_current_values_for_user
        from tenants.models import Role, Tenant

        User = get_user_model()
        role, _ = Role.objects.get_or_create(slug="spark_admin", defaults={"name": "Spark Admin"})
        rmm = User.objects.create_user(
            username="w14_goals_rmm", email="w14_goals@test.local", password="pw", role=role
        )
        tenant = Tenant.objects.create(name="Wave14 Goals", created_by=rmm)
        et = event_models.EventType.objects.create(
            name="Retail", tenant=tenant, created_by=rmm
        )
        tpl = recap_models.CustomRecapTemplate.objects.create(
            name="Retail", event_type=et, tenant=tenant, created_by=rmm
        )
        ft = recap_models.CustomRecapFieldType.objects.create(
            name="number", created_by=rmm
        )
        sec = recap_models.RecapSection.objects.create(
            name="KPIs", tenant=tenant, created_by=rmm
        )
        f_sampled = recap_models.CustomField.objects.create(
            name="Consumers Sampled",
            custom_recap_template=tpl,
            custom_field_type=ft,
            recap_section=sec,
            created_by=rmm,
        )
        f_first = recap_models.CustomField.objects.create(
            name="First time consumers",
            custom_recap_template=tpl,
            custom_field_type=ft,
            recap_section=sec,
            created_by=rmm,
        )
        f_aware = recap_models.CustomField.objects.create(
            name="Knew about brand",
            custom_recap_template=tpl,
            custom_field_type=ft,
            recap_section=sec,
            created_by=rmm,
        )
        f_willing = recap_models.CustomField.objects.create(
            name="Willing to purchase",
            custom_recap_template=tpl,
            custom_field_type=ft,
            recap_section=sec,
            created_by=rmm,
        )

        now = timezone.now()
        ev = event_models.Event.objects.create(
            name="Custom Goals Event",
            tenant=tenant,
            event_type=et,
            rmm_asigned=rmm,
            date=now,
            start_time=now,
            created_by=rmm,
        )
        cr_live = recap_models.CustomRecap.objects.create(
            name="Live",
            event=ev,
            tenant=tenant,
            custom_recap_template=tpl,
            approved=True,
            created_by=rmm,
        )
        for fld, val in ((f_sampled, "100"), (f_first, "40"), (f_aware, "50"), (f_willing, "60")):
            recap_models.CustomFieldValue.objects.create(
                custom_recap=cr_live, custom_field=fld, value=val, created_by=rmm
            )
        # Unapproved + archived + exclude_from_aggregates must NOT count
        for kw in (
            {"approved": False},
            {"approved": True, "archived_at": timezone.now()},
            {"approved": True, "exclude_from_aggregates": True},
        ):
            cr_bad = recap_models.CustomRecap.objects.create(
                name="Skip",
                event=ev,
                tenant=tenant,
                custom_recap_template=tpl,
                created_by=rmm,
                **kw,
            )
            recap_models.CustomFieldValue.objects.create(
                custom_recap=cr_bad, custom_field=f_sampled, value="999", created_by=rmm
            )

        vals = get_current_values_for_user(
            tenant.id,
            rmm.id,
            now.date(),
            now.date(),
        )
        assert vals["current_events_count"] == 1
        assert vals["current_consumer_sampling"] == 100
        assert vals["current_first_time_buyers"] == 40
        assert vals["current_brand_awareness"] == 50.0
        assert vals["current_purchase_intent"] == 60.0
