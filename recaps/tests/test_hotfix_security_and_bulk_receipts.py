"""Regression tests for the Dec 7 hotfix batch:

- Consumer Rebates bulk mutations (`bulkApproveCleanReceipts`, `bulkMarkReceiptsPaid`,
  `exportReceiptsPaypalMassPayCsv`) using the 3-arg `_enforce_client_tenant` signature
  and rejecting unscoped admin bulk requests.
- Data Portability revocable BI feed tokens (`WorkspaceAuditLog` cutoff), rotation,
  and outside field-agency (`PROVIDER_ROLES`) isolation.
- `pilot/portfolio.py` tuple/dict unpacking for `_tenant_event_recap_counts_window`
  and `conversion_window_totals`.
- `check_cron_health` coverage of `send-saved-view-digests` and active recurring jobs.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import patch

from digest.management.commands.check_cron_health import EXPECTED_MAX_HOURS
from pilot.models import WorkspaceAuditLog
from receipts import mutations as receipt_mutations
from receipts import queries as receipt_queries
from recaps.data_portability import (
    BI_FEED_AUDIT_CATEGORY,
    BI_FEED_REVOKED_ACTION,
    BRAND_ONLY_DATASETS,
    mint_bi_feed_token,
    verify_bi_feed_token,
)


def test_enforce_client_tenant_signature_matches_bulk_mutations():
    sig = inspect.signature(receipt_queries._enforce_client_tenant)
    assert list(sig.parameters.keys()) == ["service", "info", "filters_tenant_id"]
    src = inspect.getsource(receipt_mutations)
    assert "_enforce_client_tenant(info," not in src
    assert "_enforce_client_tenant(service, info, raw_tenant_id)" in src


def test_bi_feed_token_revocation_and_rotation():
    old_token = mint_bi_feed_token(42)

    # Without any revocation audit log, token verifies cleanly.
    with patch("recaps.data_portability._bi_feed_revoked_before_ts", return_value=0.0):
        assert verify_bi_feed_token(old_token) == 42

    # Once revoked at cutoff >= old_token iat, old_token is rejected.
    cutoff = 9999999999.0
    with patch("recaps.data_portability._bi_feed_revoked_before_ts", return_value=cutoff):
        assert verify_bi_feed_token(old_token) is None

    # Rotating with min_iat=cutoff yields a token strictly newer than cutoff.
    rotated_token = mint_bi_feed_token(42, min_iat=cutoff)
    with patch("recaps.data_portability._bi_feed_revoked_before_ts", return_value=cutoff):
        assert verify_bi_feed_token(rotated_token) == 42

    # Legacy v1 token without `iat` is invalidated whenever any revocation exists.
    from django.core import signing
    from recaps.data_portability import BI_FEED_SALT

    legacy_v1 = signing.dumps({"t": 42, "v": 1}, salt=BI_FEED_SALT, compress=True)
    with patch("recaps.data_portability._bi_feed_revoked_before_ts", return_value=1.0):
        assert verify_bi_feed_token(legacy_v1) is None


def test_bi_audit_query_compiles_and_brand_only_datasets():
    qs = WorkspaceAuditLog.objects.filter(
        tenant_id=1,
        category=BI_FEED_AUDIT_CATEGORY,
        action=BI_FEED_REVOKED_ACTION,
    ).order_by("-created_at", "-id")
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "SELECT" in sql.upper()
    assert {"pos", "rebates", "inventory"} == BRAND_ONLY_DATASETS


def test_check_cron_health_watches_saved_view_digests_and_core_crons():
    for slug in (
        "send-saved-view-digests",
        "shift-ops-tick",
        "noshow-cascade",
        "no-show-alerts",
        "read-recap-receipts",
        "read-shelf-photos",
        "score-recap-photos",
        "build-recap-decks",
        "generate-brand-insights",
        "send-monthly-executive-snapshots",
        "sales-assist",
        "refresh-product-knowledge",
    ):
        assert slug in EXPECTED_MAX_HOURS, f"{slug} missing from EXPECTED_MAX_HOURS"


def test_portfolio_unpacks_event_recap_tuple_and_conversion_base_sold():
    from pilot.portfolio import build_multi_brand_portfolio

    fake_tenant = SimpleNamespace(id=77, uuid="00000000-0000-0000-0000-000000000077", name="Brand A")
    fake_kpis = SimpleNamespace(consumers_reached=200, products_sold=50)

    class _ZeroQS:
        def filter(self, *a, **k):
            return self

        def order_by(self, *a, **k):
            return self

        def first(self):
            return None

        def aggregate(self, *a, **k):
            return {"total": 0}

        def count(self):
            return 0

    zero = _ZeroQS()
    with (
        patch("pilot.portfolio.accessible_portfolio_tenants", return_value=([fake_tenant], True)),
        patch("pilot.portfolio._tenant_kpi_totals_window", return_value=fake_kpis),
        patch("pilot.portfolio._tenant_event_recap_counts_window", return_value=(4, 6)),
        patch(
            "pilot.portfolio.conversion_window_totals",
            return_value={"base": 200, "sold": 50, "n": 6},
        ),
        patch("pilot.portfolio.DemoBudgetTarget.objects", zero),
        patch("pilot.portfolio.BrandCostLine.objects", zero),
        patch("pilot.portfolio.Event.objects", zero),
        patch("pilot.portfolio.Recap.objects", zero),
        patch("pilot.portfolio.CustomRecap.objects", zero),
        patch("pilot.portfolio.RetailerSalesImport.objects", zero),
    ):
        out = build_multi_brand_portfolio(SimpleNamespace(id=1, is_staff=True))
    assert out["brand_count"] == 1
    assert out["total_recaps_approved"] == 6
    assert out["overall_conversion_pct"] == 25.0
    assert out["brands"][0]["recaps_approved"] == 6
    assert out["brands"][0]["conversion_pct"] == 25.0
