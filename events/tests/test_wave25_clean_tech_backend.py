"""Wave 25 backend clean-tech performance & schema tests.

Covers:
1. Domain-partitioned ``_STAMP_SQL_BY_DOMAIN`` (``core_recaps``, ``shelf_readings``, ``all``)
   and ``cached_tenant_report(..., domain=...)`` / ``_STAMP_MEMO`` keyed by ``(tenant_id, domain)``.
2. Deduplicated ``tenant_channel_split`` (single ``consumer_rows`` scan + combined
   ``conv_retail + conv_onprem`` for ``conv_store``).
3. Slim ``list_pinned_photo_refs`` + pre-limit ``get_photo_wall(pinned_only=True)``
   + ``pinnedPhotoRefs`` / ``pinnedPhotoIds`` GraphQL fields.
4. Filterable ``account_map_store_signals`` + lightweight ``client_signal_counts``.
5. Selection-set gating ``_selection_requests_custom_field_values`` on ``custom_recaps``.
6. SQL ``.values(...).distinct()`` aggregation in ``compute_account_map_coverage``
   and ``_load_ntb_maps_for_window`` NTB short-circuit in ``brand_insights.roi_pacing``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.db.models.query import QuerySet
from django.test import override_settings
from django.utils import timezone

from brand_insights import photo_wall, roi_pacing
from events import admin_payloads
from recaps import models as rm
from recaps import program_dashboard_insights, queries as recap_queries, report_cache
from recaps import store_signals, tenant_overview
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.recap_types import (
    CHANNEL_ONPREM,
    CHANNEL_RETAIL,
    RECAP_TYPE_EVENT,
    RECAP_TYPE_ONPREM,
    RECAP_TYPE_RETAIL,
)
from utils.tests.recap_answers import add_signal_answer


# ─── 1. Domain-Partitioned Report Cache Stamps ─────────────────────


def test_stamp_sql_by_domain_structure_and_cached_tenant_report_domain():
    cache.clear()
    report_cache.bump_tenant_report_cache(None)

    assert set(report_cache._STAMP_SQL_BY_DOMAIN.keys()) == {
        "core_recaps",
        "shelf_readings",
        "events_requests",
        "pilot_pos",
        "all",
    }

    core_sql = report_cache._STAMP_SQL_BY_DOMAIN["core_recaps"]
    shelf_sql = report_cache._STAMP_SQL_BY_DOMAIN["shelf_readings"]
    all_sql = report_cache._STAMP_SQL_BY_DOMAIN["all"]

    assert core_sql.count("%s") == 10
    assert shelf_sql.count("%s") == 13
    assert all_sql.count("%s") == 26
    assert all_sql == report_cache._STAMP_SQL
    assert report_cache._STAMP_PARAM_COUNT == 26

    for table in (
        "tenants_tenant",
        "events_product",
        "recaps_recapfieldmetricmapping",
        "recaps_customrecap",
        "recaps_recap",
        "events_event",
        "events_request",
        "events_retailer",
        "events_retaileralias",
        "tenants_tenantcommentinsight",
    ):
        assert table in core_sql
        assert table in shelf_sql
        assert table in all_sql

    for shelf_table in (
        "recaps_shelfreading",
        "recaps_shelfreadingcorrection",
        "store_logistics_storelogisticsnote",
    ):
        assert shelf_table not in core_sql
        assert shelf_table in shelf_sql
        assert shelf_table in all_sql

    assert "pilot_canonicalvisit" not in core_sql
    assert "pilot_canonicalvisit" not in shelf_sql
    assert "pilot_canonicalvisit" in all_sql

    executed: list[tuple[int, int]] = []

    class _FakeCursor:
        def __init__(self):
            self._param_count = 0
            self._tid = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, _sql, params):
            self._tid = int(params[0])
            self._param_count = len(params)
            executed.append((self._tid, self._param_count))

        def fetchone(self):
            return (f"stamp-{self._tid}-{self._param_count}-{len(executed)}",)

    runs = {"n": 0}

    def _compute():
        runs["n"] += 1
        return {"run": runs["n"]}

    with (
        override_settings(REPORT_CACHE_STAMP_TTL_SECONDS=30.0),
        patch.object(
            report_cache.connection, "cursor", side_effect=lambda: _FakeCursor()
        ),
    ):
        r1 = report_cache.cached_tenant_report(
            "conv_kpis", 501, {"d": "30d"}, _compute, domain="core_recaps"
        )
        r2 = report_cache.cached_tenant_report(
            "conv_kpis", 501, {"d": "30d"}, _compute, domain="core_recaps"
        )
        assert r1 == r2 == {"run": 1}
        assert runs["n"] == 1
        assert executed == [(501, 10)]
        assert (501, "core_recaps") in report_cache._STAMP_MEMO

        # Different domain uses its own SQL & memo entry without evicting core_recaps.
        s_all = report_cache._tenant_db_stamp(501, domain="all")
        assert s_all.startswith("stamp-501-26-")
        assert (501, "core_recaps") in report_cache._STAMP_MEMO
        assert (501, "all") in report_cache._STAMP_MEMO
        assert executed == [(501, 10), (501, 26)]

        # Prime another tenant so we confirm tenant-scoped invalidation clears all
        # domain memo keys for tenant 501 while keeping tenant 602 intact.
        report_cache._tenant_db_stamp(602, domain="core_recaps")
        report_cache.invalidate_tenant_reports(501)
        assert (501, "core_recaps") not in report_cache._STAMP_MEMO
        assert (501, "all") not in report_cache._STAMP_MEMO
        assert (602, "core_recaps") in report_cache._STAMP_MEMO


# ─── 2. Deduplicated tenant_channel_split ──────────────────────────


def test_combine_conversion_window_totals_and_channel_split_dedup():
    cache.clear()
    report_cache.bump_tenant_report_cache(None)

    retail_conv = {
        "sold": 45,
        "base": 150,
        "n": 3,
        "dry_sold": 5,
        "dry_base": 20,
        "dry_n": 1,
        "unpaired": [12],
    }
    onprem_conv = {
        "sold": 15,
        "base": 50,
        "n": 2,
        "dry_sold": 0,
        "dry_base": 0,
        "dry_n": 0,
        "unpaired": [7],
    }
    combined = tenant_overview._combine_conversion_window_totals(
        retail_conv, onprem_conv
    )
    assert combined == {
        "sold": 60,
        "base": 200,
        "n": 5,
        "dry_sold": 5,
        "dry_base": 20,
        "dry_n": 1,
        "unpaired": [7, 12],
    }
    assert tenant_overview._conversion_pct(combined["sold"], combined["base"]) == 30.0

    # End-to-end tenant_channel_split check with stubbed DB reads:
    # must call consumer_rows ONCE and conversion_window_totals TWICE (retail + onprem).
    sample_rows = [
        {"recap_type": RECAP_TYPE_RETAIL, "consumers": 150, "store": "Whole Foods #1", "kind": "custom"},
        {"recap_type": RECAP_TYPE_ONPREM, "consumers": 50, "store": "Eastside Bar", "kind": "custom"},
        {"recap_type": RECAP_TYPE_EVENT, "consumers": 300, "store": "Austin Fest", "kind": "custom"},
    ]
    conv_channels_called: list[str | None] = []

    def _fake_conv(_tid, _s, _e, **kw):
        ch = kw.get("channel")
        conv_channels_called.append(ch)
        if ch == CHANNEL_RETAIL:
            return retail_conv
        if ch == CHANNEL_ONPREM:
            return onprem_conv
        raise AssertionError(f"Unexpected 3rd conversion_window_totals call: channel={ch!r}")

    compiled_channel_sql: list[str] = []

    def _empty_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            sql, _params = self.query.get_compiler("default").as_sql()
            compiled_channel_sql.append(sql)
            self._result_cache = []

    def _compile_iterator(self: QuerySet, *_args, **_kwargs):
        sql, _params = self.query.get_compiler("default").as_sql()
        compiled_channel_sql.append(sql)
        return iter(())

    with (
        patch("recaps.consumer_breakdown.consumer_rows", return_value=sample_rows) as spy_rows,
        patch.object(tenant_overview, "conversion_window_totals", side_effect=_fake_conv),
        patch.object(QuerySet, "_fetch_all", _empty_fetch),
        patch.object(QuerySet, "iterator", _compile_iterator),
    ):
        split = tenant_overview.tenant_channel_split(
            42, date(2026, 11, 1), date(2026, 11, 30)
        )

    assert len(compiled_channel_sql) >= 2
    from ambassadors.models import Attendance

    att_sql, _ = (
        Attendance.objects.filter(
            event_id__in=[1, 2],
            ambassador_id__isnull=False,
            source__name__in=("clock_in", "clock_out"),
        )
        .values_list("event_id", "ambassador_id", "source__name", "clock_time")
        .query.get_compiler("default")
        .as_sql()
    )
    assert "ambassadors_attendance" in att_sql.lower()

    assert spy_rows.call_count == 1
    assert conv_channels_called == [CHANNEL_RETAIL, CHANNEL_ONPREM]
    assert split["retail_sampled"] == 150
    assert split["onprem_sampled"] == 50
    assert split["store_sampled"] == 200
    assert split["field_sampled"] == 300
    assert split["retail_units_sold"] == 45
    assert split["onprem_units_sold"] == 15
    assert split["store_units_sold"] == 60
    assert split["store_conversion_base"] == 200
    assert split["store_conversion_pct"] == 30.0
    assert split["retail_conversion_pct"] == 30.0
    assert split["onprem_conversion_pct"] == 30.0


# ─── 3. Slim Photo Wall Pins & Pre-Limit Filtering ─────────────────


def test_photo_wall_pinned_only_and_list_pinned_photo_refs():
    access = SimpleNamespace(
        tenant=SimpleNamespace(id=77),
        can_view_brand_consolidated=True,
    )

    compiled_sql: list[str] = []

    # 1) Empty pins + pinned_only=True returns early without querying CustomRecapFile.
    def _empty_pin_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            sql, _params = self.query.get_compiler("default").as_sql()
            compiled_sql.append(sql)
            self._result_cache = []

    with patch.object(QuerySet, "_fetch_all", _empty_pin_fetch):
        res = photo_wall.get_photo_wall(access, pinned_only=True)
    assert res == {
        "total": 0,
        "pinned_count": 0,
        "photos": [],
        "retailers": [],
        "markets": [],
        "skus": [],
        "categories": [],
    }
    assert len(compiled_sql) == 1
    assert "photowallpin" in compiled_sql[0].lower()

    # 2) Non-empty pins + pinned_only=True applies `id IN (...)` BEFORE `LIMIT 600`.
    compiled_sql.clear()
    fake_pin = SimpleNamespace(
        custom_recap_file_id=888,
        note="Hero endcap",
        created_at=datetime(2026, 12, 1, 12, 0, tzinfo=dt_tz.utc),
    )

    def _pins_then_files_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            sql, _params = self.query.get_compiler("default").as_sql()
            compiled_sql.append(sql)
            if "photowallpin" in sql.lower():
                self._result_cache = [fake_pin]
            else:
                self._result_cache = []

    with patch.object(QuerySet, "_fetch_all", _pins_then_files_fetch):
        photo_wall.get_photo_wall(access, pinned_only=True)

    assert len(compiled_sql) == 2
    file_sql = compiled_sql[1].upper()
    assert "IN (" in file_sql
    assert "LIMIT 600" in file_sql
    assert file_sql.index("IN (") < file_sql.index("LIMIT 600")

    # 3) list_pinned_photo_refs runs 1 indexed query and returns photo_id/recap_uuid/url.
    compiled_sql.clear()
    fake_recap = SimpleNamespace(uuid="11111111-2222-3333-4444-555555555555")
    fake_rf = SimpleNamespace(
        id=888,
        url="recap_files/demo/shelf.jpg",
        custom_recap=fake_recap,
    )
    fake_pin_full = SimpleNamespace(
        custom_recap_file_id=888,
        custom_recap_file=fake_rf,
    )

    def _refs_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            sql, _params = self.query.get_compiler("default").as_sql()
            compiled_sql.append(sql)
            self._result_cache = [fake_pin_full]

    with (
        patch.object(QuerySet, "_fetch_all", _refs_fetch),
        patch.object(photo_wall, "_image_url", return_value="https://cdn.example/shelf.jpg"),
    ):
        refs = photo_wall.list_pinned_photo_refs(access)

    assert len(compiled_sql) == 1
    ref_sql = compiled_sql[0].lower()
    assert "photowallpin" in ref_sql
    assert "recaps_customrecapfile" in ref_sql
    assert "recaps_customrecap" in ref_sql
    assert refs == [
        {
            "photo_id": "888",
            "recap_uuid": "11111111-2222-3333-4444-555555555555",
            "url": "https://cdn.example/shelf.jpg",
        }
    ]


# ─── 4. Store Signals Filtering & client_signal_counts ─────────────


def test_filter_store_signals_and_client_signal_counts():
    sample_rows = [
        {
            "recap_uuid": "r1",
            "store_key": "s1",
            "store_name": "Whole Foods Lamar",
            "chain": "Whole Foods",
            "state_code": "TX",
            "event_date": "2026-12-01",
            "stockout_risk": "Out of stock on Mango",
            "reorder_opportunity": "Buyer wants 4 cases",
        },
        {
            "recap_uuid": "r2",
            "store_key": "s2",
            "store_name": "Sprouts Santa Monica",
            "chain": "Sprouts",
            "state_code": "CA",
            "event_date": "2026-12-10",
            "stockout_risk": "",
            "reorder_opportunity": "Needs 2 cases",
        },
        {
            "recap_uuid": "r3",
            "store_key": "s3",
            "store_name": "H-E-B Mueller",
            "chain": "H-E-B",
            "state_code": "TX",
            "event_date": "2026-11-15",
            "stockout_risk": "Down to 3 cans",
            "reorder_opportunity": "",
        },
    ]

    # Date window filter
    in_dec = store_signals.filter_store_signals(
        sample_rows, start_date="2026-12-01", end_date="2026-12-31"
    )
    assert [r["recap_uuid"] for r in in_dec] == ["r1", "r2"]

    # State filter (case-insensitive input -> uppercase match)
    tx_only = store_signals.filter_store_signals(sample_rows, states=["tx"])
    assert [r["recap_uuid"] for r in tx_only] == ["r1", "r3"]

    # Chain filter: that chain's stores, not every name containing the text
    wf_only = store_signals.filter_store_signals(sample_rows, chains=["whole foods"])
    assert [r["recap_uuid"] for r in wf_only] == ["r1"]
    assert store_signals.filter_store_signals(sample_rows, chains=["lamar"]) == []

    # Limit slicing
    limited = store_signals.filter_store_signals(sample_rows, limit=2)
    assert [r["recap_uuid"] for r in limited] == ["r1", "r2"]

    # compute_client_signal_counts normal path
    with (
        patch.object(
            store_signals, "list_account_map_store_signals", return_value=sample_rows
        ),
        patch.object(store_signals, "_count_shelf_oos_stores", return_value=4),
        patch.object(store_signals, "_count_deck_activity", return_value=7),
    ):
        counts = store_signals.compute_client_signal_counts(
            42, start_date="2026-12-01", end_date="2026-12-31", states=["TX"]
        )
    assert counts == {"oos_count": 4, "leads_count": 1, "deck_activity_count": 7}

    # compute_client_signal_counts shelf OOS failure falls back to stockout_risk count safely
    with (
        patch.object(
            store_signals, "list_account_map_store_signals", return_value=sample_rows
        ),
        patch.object(
            store_signals,
            "_count_shelf_oos_stores",
            side_effect=RuntimeError("synthetic shelf error"),
        ),
        patch.object(store_signals, "_count_deck_activity", return_value=2),
    ):
        fallback_counts = store_signals.compute_client_signal_counts(42)
    assert fallback_counts == {
        "oos_count": 2,
        "leads_count": 3,
        "deck_activity_count": 2,
    }


def test_client_signal_counts_subqueries_compile_sql():
    compiled: list[str] = []

    def _compile_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            sql, _params = self.query.get_compiler("default").as_sql()
            assert "SELECT" in sql.upper()
            compiled.append(sql)
            self._result_cache = []

    with patch.object(QuerySet, "_fetch_all", _compile_fetch):
        assert (
            store_signals._count_shelf_oos_stores(
                42, start=date(2026, 11, 1), end=date(2026, 12, 1), states=["TX"]
            )
            == 0
        )
        assert store_signals._count_deck_activity(42) == 0

    assert len(compiled) >= 4
    joined = "\n".join(compiled).lower()
    assert "recaps_customrecap" in joined
    assert "brand_insights_buyerpitchdeck" in joined
    assert "tenants_tenant" in joined


# ─── 5. Selection-Set Gating on custom_recaps ──────────────────────


def test_selection_requests_custom_field_values_helper():
    class _Field:
        def __init__(self, name: str, selections=None):
            self.name = name
            self.selections = selections or []

    class InlineFragment:
        def __init__(self, selections):
            self.selections = selections

    class FragmentSpread:
        def __init__(self, name: str):
            self.name = name

    # Fail-safe defaults
    assert recap_queries._selection_requests_custom_field_values(None) is True
    assert (
        recap_queries._selection_requests_custom_field_values(
            SimpleNamespace(selected_fields=[])
        )
        is True
    )

    # Slim photo query (ReportsFieldPhotosQuery shape) skips custom_field_value prefetch!
    photo_info = SimpleNamespace(
        selected_fields=[
            _Field(
                "customRecaps",
                [
                    _Field(
                        "edges",
                        [
                            _Field(
                                "node",
                                [
                                    _Field("id"),
                                    _Field("uuid"),
                                    _Field("eventDate"),
                                    _Field("eventRetailer"),
                                    _Field("eventState"),
                                    _Field(
                                        "customRecapFiles",
                                        [_Field("url"), _Field("displayUrl")],
                                    ),
                                ],
                            )
                        ],
                    )
                ],
            )
        ]
    )
    assert recap_queries._selection_requests_custom_field_values(photo_info) is False

    # Any custom_field_value-dependent field (direct or inside InlineFragment) enables prefetch!
    for field_name in (
        "customField",
        "customFieldValues",
        "customFieldValue",
        "soldUnits",
        "consumersSampled",
        "isDryDemo",
        "peopleEngaged",
        "accountSpend",
        "baDisplayName",
    ):
        info_with_field = SimpleNamespace(
            selected_fields=[
                _Field(
                    "customRecaps",
                    [
                        _Field(
                            "edges",
                            [
                                _Field(
                                    "node",
                                    [InlineFragment([_Field("id"), _Field(field_name)])],
                                )
                            ],
                        )
                    ],
                )
            ]
        )
        assert (
            recap_queries._selection_requests_custom_field_values(info_with_field)
            is True
        ), f"Expected True for {field_name}"

    # Unexpanded FragmentSpread fails safe to True
    frag_info = SimpleNamespace(
        selected_fields=[
            _Field("customRecaps", [_Field("edges", [_Field("node", [FragmentSpread("RecapFields")])])])
        ]
    )
    assert recap_queries._selection_requests_custom_field_values(frag_info) is True

    # CustomRecapQueriesService.get_queryset supports skipping custom_field_value prefetch
    svc = recap_queries.CustomRecapQueriesService()
    qs_full = svc.get_queryset()
    qs_slim = svc.get_queryset(prefetch_custom_field_values=False)
    full_lookups = [getattr(p, "prefetch_to", p) for p in qs_full._prefetch_related_lookups]
    slim_lookups = [getattr(p, "prefetch_to", p) for p in qs_slim._prefetch_related_lookups]
    assert "custom_field_value" in full_lookups
    assert "custom_field_value" not in slim_lookups


# ─── 6. SQL Aggregation in compute_account_map_coverage & NTB Short-Circuit ─


def test_compute_account_map_coverage_sql_compilation_and_dedupe():
    qs_legacy = admin_payloads._filed_retailer_event_pairs_qs(
        rm.Recap, legacy_filed_q(), tenant_id=42
    )
    qs_custom = admin_payloads._filed_retailer_event_pairs_qs(
        rm.CustomRecap, custom_filed_q(), tenant_id=42
    )
    qs_req_legacy = admin_payloads._filed_request_event_pairs_qs(
        rm.Recap, legacy_filed_q(), tenant_id=42
    )
    qs_req_custom = admin_payloads._filed_request_event_pairs_qs(
        rm.CustomRecap, custom_filed_q(), tenant_id=42
    )

    for qs in (qs_legacy, qs_custom):
        sql, params = qs.query.get_compiler("default").as_sql()
        upper = sql.upper()
        assert "SELECT DISTINCT" in upper
        assert "COALESCE" in upper
        assert 42 in params

    for qs in (qs_req_legacy, qs_req_custom):
        sql, params = qs.query.get_compiler("default").as_sql()
        assert "SELECT DISTINCT" in sql.upper()
        assert 42 in params

    # Same event_id present in BOTH legacy Recap and CustomRecap counts as 1 visit!
    def _fake_pairs(model, _filed_q, _tid, _distributor_ids=None):
        if model is rm.Recap:
            return [
                {"_resolved_retailer_id": 10, "event_id": 100},
                {"_resolved_retailer_id": 20, "event_id": 200},
            ]
        return [
            {"_resolved_retailer_id": 10, "event_id": 100},  # duplicate event across legacy+custom
            {"_resolved_retailer_id": 20, "event_id": 201},  # second event -> repeat
        ]

    with patch.object(
        admin_payloads, "_filed_retailer_event_pairs_qs", side_effect=_fake_pairs
    ):
        counts = admin_payloads.retailer_visit_counts(42)
    assert counts == {10: 1, 20: 2}

    # Empty roster short-circuits without calling retailer_visit_counts or planned_retailer_ids.
    def _empty_roster_fetch(self: QuerySet) -> None:
        if self._result_cache is None:
            self._result_cache = []

    with (
        patch.object(QuerySet, "_fetch_all", _empty_roster_fetch),
        patch.object(
            admin_payloads,
            "retailer_visit_counts",
            side_effect=AssertionError("should not run when roster is empty"),
        ),
    ):
        empty_cov = admin_payloads._compute_account_map_coverage_uncached(42)
    assert empty_cov == admin_payloads.AccountMapCoverageData(
        roster_total=0, sampled=0, repeat=0, never_visited=0, planned=0
    )


def test_roi_pacing_ntb_short_circuit_and_cfv_index_scan():
    # 1) When tenant has no NTB CustomFields and no legacy ConsumerEngagements,
    #    _load_ntb_maps_for_window returns ({}, {}) BEFORE recap_facts / CustomFieldValue.
    with (
        patch.object(roi_pacing, "_tenant_ntb_custom_field_ids", return_value=[]),
        patch.object(QuerySet, "exists", return_value=False),
        patch(
            "recaps.explain_facts.recap_facts",
            side_effect=AssertionError("recap_facts must not be called when no NTB fields exist"),
        ),
        patch(
            "recaps.program_dashboard_insights.load_ntb_by_recap",
            side_effect=AssertionError("load_ntb_by_recap must not be called"),
        ),
    ):
        by_ev, by_store = roi_pacing._load_ntb_maps_for_window(
            42, date(2026, 11, 1), date(2026, 11, 30)
        )
    assert (by_ev, by_store) == ({}, {})

    # 2) load_ntb_by_recap with explicit empty custom_field_ids skips CustomFieldValue completely.
    with patch.object(
        QuerySet,
        "iterator",
        side_effect=AssertionError("CustomFieldValue must not be queried when custom_field_ids=[]"),
    ):
        assert (
            program_dashboard_insights.load_ntb_by_recap(
                [1, 2, 3], [], {"C1": 50}, custom_field_ids=[]
            )
            == {}
        )

    # 3) load_ntb_by_recap with non-empty custom_field_ids uses B-tree custom_field_id IN (...) scan.
    cfv_sqls: list[str] = []

    def _spy_iterator(self: QuerySet, *_args, **_kwargs):
        sql, _params = self.query.get_compiler("default").as_sql()
        cfv_sqls.append(sql)
        return iter([(101, "18 consumers")])

    with patch.object(QuerySet, "iterator", _spy_iterator):
        ntb = program_dashboard_insights.load_ntb_by_recap(
            [101], [], {"C101": 60}, custom_field_ids=[555]
        )
    assert ntb == {"C101": (18, 60)}
    assert len(cfv_sqls) == 1
    assert "custom_field_id" in cfv_sqls[0].lower()
    assert "like" not in cfv_sqls[0].lower()


# ─── 7. PostgreSQL CI End-to-End Integration Test ──────────────────


@pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="ArrayField migrations run on PostgreSQL CI shard suite",
)
@pytest.mark.django_db(transaction=True)
def test_pg_wave25_coverage_pins_and_signal_counts_end_to_end(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    from brand_insights.models import BuyerPitchDeck, PhotoWallPin
    from events import models as em
    from pilot.models import WorkspaceAuditLog, WorkspaceMembership
    from pilot.permissions import resolve_workspace_access
    from pilot.workspaces import upsert_workspace_membership
    from tenants.models import Role, Tenant, User

    role, _ = Role.objects.get_or_create(slug="spark_admin", defaults={"name": "Spark Admin"})
    admin = User.objects.create_user(
        username="wave25-pg@example.com",
        email="wave25-pg@example.com",
        password="pw",
        role=role,
        is_staff=True,
    )
    tenant = Tenant.objects.create(
        name="Wave 25 PG Brand",
        slug="wave-25-pg-brand",
        program_share_enabled=True,
        program_share_views=5,
        created_by=admin,
    )
    staff_access = resolve_workspace_access(admin, tenant=tenant)
    upsert_workspace_membership(
        staff_access,
        target_user=admin,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
    )

    state = em.State.objects.create(name="Texas", code="TX", created_by=admin)
    loc = em.Location.objects.create(
        name="Austin", code="AUS", zip="78701", state=state, created_by=admin
    )
    et = em.EventType.objects.create(name="Retail Sampling", tenant=tenant, created_by=admin)
    tpl = rm.CustomRecapTemplate.objects.create(
        name="Retail Demo Template",
        event_type=et,
        tenant=tenant,
        created_by=admin,
        updated_by=admin,
    )
    ret = em.Retailer.objects.create(
        name="Whole Foods #101",
        address="525 N Lamar Blvd, Austin, TX 78703",
        location=loc,
        tenant=tenant,
        created_by=admin,
    )
    now = timezone.now()
    ev = em.Event.objects.create(
        name="WF Austin Demo",
        tenant=tenant,
        retailer=ret,
        location=loc,
        state=state,
        event_type=et,
        date=now - timedelta(days=2),
        address="525 N Lamar Blvd, Austin, TX 78703",
        created_by=admin,
        updated_by=admin,
    )
    recap = rm.CustomRecap.objects.create(
        name="WF Recap",
        tenant=tenant,
        event=ev,
        retailer=ret,
        state=state,
        custom_recap_template=tpl,
        approved=True,
        submitted_at=now - timedelta(days=2),
        store_signals={
            "has_signal": True,
            "stockout_risk": {"flagged": True, "detail": "Empty Mango facing"},
            "reorder_opportunity": {"flagged": True, "detail": "Buyer asked for 3 cases"},
            "manager_contact": {"flagged": False, "contact": "", "detail": ""},
            "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
        },
        created_by=admin,
        updated_by=admin,
    )
    add_signal_answer(recap)
    ft = rm.FileType.objects.create(name="image/jpeg", created_by=admin)
    cat = rm.FileRecapCategory.objects.create(
        name="Shelf Photo", tenant=tenant, created_by=admin
    )
    rf = rm.CustomRecapFile.objects.create(
        name="shelf.jpg",
        url="recap_files/wave25/shelf.jpg",
        custom_recap=recap,
        file_type=ft,
        file_recap_category=cat,
        created_by=admin,
    )
    PhotoWallPin.objects.create(tenant=tenant, custom_recap_file=rf, pinned_by=admin)

    cov = admin_payloads.compute_account_map_coverage(tenant.id)
    assert cov.roster_total == 1
    assert cov.sampled == 1
    assert cov.repeat == 0
    assert cov.never_visited == 0

    refs = photo_wall.list_pinned_photo_refs(staff_access)
    assert len(refs) == 1
    assert refs[0]["photo_id"] == str(rf.id)
    assert refs[0]["recap_uuid"] == str(recap.uuid)
    assert refs[0]["url"].endswith("recap_files/wave25/shelf.jpg")

    wall = photo_wall.get_photo_wall(staff_access, pinned_only=True)
    assert wall["total"] == 1
    assert wall["pinned_count"] == 1

    deck = BuyerPitchDeck.objects.create(
        tenant=tenant,
        token="wave25-test-token",
        title="Wave 25 QBR",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 12, 1),
        view_count=3,
        created_by=admin,
    )
    WorkspaceAuditLog.objects.create(
        tenant=tenant,
        category="buyer_inquiry",
        action="reorder",
        target_type="buyer_pitch_deck",
        target_id=str(deck.uuid),
        summary="Buyer inquiry",
        metadata={"sourceKind": "pitch", "deckUuid": str(deck.uuid)},
    )
    counts = store_signals.compute_client_signal_counts(tenant.id, states=["TX"])
    assert counts["leads_count"] == 1
    # 1 active viewed deck + 1 active viewed program link + 1 buyer inquiry = 3
    assert counts["deck_activity_count"] == 3
