"""Unit and SQL-compilation tests for the Spark audit backend track.

Runs locally without PostgreSQL via:
    DATABASE_URL=sqlite:///:memory: SECRET_KEY=test-secret DEBUG=True \
      ALLOWED_HOSTS=localhost uv run pytest --noconftest utils/tests/test_audit_backend_track.py
"""

from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest
from django.core.cache import cache
from django.db.models import Avg, Count, Exists, OuterRef, Q
from django.test import override_settings

from billing import queries as billing_queries
from events import account_map_intel, jump_search
from events import models as event_models
from pilot import finance as pilot_finance
from pilot import schema as pilot_schema
from pilot import views as pilot_views
from recaps import models as recap_models
from recaps import report_cache
from receipts import queries as receipts_queries
from spark_mcp import models as mcp_models
from spark_mcp import schema as mcp_schema
from staffing import models as staffing_models
from staffing import schema as staffing_schema
from utils import sidebar_counts_cache


def test_report_cache_new_domains_and_param_counts():
    assert "events_requests" in report_cache._STAMP_SQL_BY_DOMAIN
    assert "pilot_pos" in report_cache._STAMP_SQL_BY_DOMAIN
    assert (
        report_cache._STAMP_PARAM_COUNT_BY_DOMAIN["events_requests"]
        < report_cache._STAMP_PARAM_COUNT_BY_DOMAIN["all"]
    )
    assert (
        report_cache._STAMP_PARAM_COUNT_BY_DOMAIN["pilot_pos"]
        < report_cache._STAMP_PARAM_COUNT_BY_DOMAIN["all"]
    )
    for dom, sql in report_cache._STAMP_SQL_BY_DOMAIN.items():
        assert report_cache._STAMP_PARAM_COUNT_BY_DOMAIN[dom] == sql.count("%s")


def test_report_cache_all_non_test_callers_specify_domain():
    root = pathlib.Path(__file__).resolve().parents[2]
    missing: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if (
            "tests" in path.parts
            or path.name.startswith("test_")
            or path.name == "report_cache.py"
            or "migrations" in path.parts
        ):
            continue
        text = path.read_text()
        if "cached_tenant_report(" not in text and "tenant_data_stamp(" not in text:
            continue
        lines = text.splitlines()
        for idx, line in enumerate(lines, 1):
            if "cached_tenant_report(" in line or "tenant_data_stamp(" in line:
                snippet = " ".join(lines[idx - 1 : min(len(lines), idx + 35)])
                if "domain=" not in snippet:
                    missing.append(f"{path.relative_to(root)}:{idx}")
    assert missing == []


def test_sidebar_counts_uses_django_cache_and_tenant_scoping():
    cache.clear()
    sidebar_counts_cache.invalidate_sidebar_counts()
    calls = {"a": 0, "b": 0}

    def _inc(k: str) -> int:
        calls[k] += 1
        return calls[k]

    with override_settings(SIDEBAR_COUNTS_CACHE_TTL_SECONDS=60.0):
        assert (
            sidebar_counts_cache.cached_sidebar_value(
                ("sidebar_request_counts", 11), lambda: _inc("a")
            )
            == 1
        )
        # Cached hit comes from Django CACHES["default"].
        assert (
            sidebar_counts_cache.cached_sidebar_value(
                ("sidebar_request_counts", 11), lambda: _inc("a")
            )
            == 1
        )
        assert (
            sidebar_counts_cache.cached_sidebar_value(
                ("sidebar_request_counts", 22), lambda: _inc("b")
            )
            == 1
        )
        # Tenant 11 invalidation busts tenant 11 only, not tenant 22.
        sidebar_counts_cache.invalidate_sidebar_counts(tenant_id=11)
        assert (
            sidebar_counts_cache.cached_sidebar_value(
                ("sidebar_request_counts", 11), lambda: _inc("a")
            )
            == 2
        )
        assert (
            sidebar_counts_cache.cached_sidebar_value(
                ("sidebar_request_counts", 22), lambda: _inc("b")
            )
            == 1
        )
        # Ignored model leaves epoch untouched.
        before = sidebar_counts_cache._EPOCH
        fake_sender = type("CronRun", (), {})
        sidebar_counts_cache.invalidate_sidebar_counts(sender=fake_sender)
        assert sidebar_counts_cache._EPOCH == before


def test_account_map_intel_and_jump_search_use_django_cache():
    cache.clear()
    account_map_intel.clear_intel_cache()
    account_map_intel._cache_set("place:123", {"ok": True}, ttl=60)
    assert account_map_intel._cache_get("place:123") == {"ok": True}
    account_map_intel.clear_intel_cache()
    assert account_map_intel._cache_get("place:123") is None

    gen_before = jump_search._store_cache_gen()
    jump_search.clear_jump_store_cache()
    assert jump_search._store_cache_gen() != gen_before


def test_resolve_evidence_proof_url_private_and_external():
    with override_settings(
        GS_BUCKET_NAME="spark-test-bucket",
        PRIVATE_MEDIA_ENABLED=True,
        PUBLIC_API_BASE_URL="https://api.igniteproductions.co",
    ):
        ev_blob = SimpleNamespace(
            proof_url="",
            recap_file_id=7,
            recap_file=SimpleNamespace(url=SimpleNamespace(name="recap_files/slip.jpg")),
        )
        resolved = pilot_schema._resolve_evidence_proof_url(ev_blob)
        assert "/api/public/media/o/" in resolved
        assert resolved.endswith("/slip.jpg")

        ev_gcs = SimpleNamespace(
            proof_url="https://storage.googleapis.com/spark-test-bucket/recap_files/slip2.jpg",
            recap_file_id=None,
            recap_file=None,
        )
        resolved_gcs = pilot_schema._resolve_evidence_proof_url(ev_gcs)
        assert "/api/public/media/o/" in resolved_gcs
        assert resolved_gcs.endswith("/slip2.jpg")

        ev_ext = SimpleNamespace(
            proof_url="https://cdn.example/summary-slip.jpg",
            recap_file_id=None,
            recap_file=None,
        )
        assert (
            pilot_schema._resolve_evidence_proof_url(ev_ext)
            == "https://cdn.example/summary-slip.jpg"
        )

    with override_settings(
        GS_BUCKET_NAME="spark-test-bucket",
        PRIVATE_MEDIA_ENABLED=False,
    ):
        ev_blob_pub = SimpleNamespace(
            proof_url="",
            recap_file_id=8,
            recap_file=SimpleNamespace(url=SimpleNamespace(name="recap_files/slip3.jpg")),
        )
        assert (
            pilot_schema._resolve_evidence_proof_url(ev_blob_pub)
            == "https://storage.googleapis.com/spark-test-bucket/recap_files/slip3.jpg"
        )


def test_persist_provider_uploads_uses_durable_public_url():
    fake_file = SimpleNamespace(
        name="receipt.jpg",
        content_type="image/jpeg",
        size=12,
        read=lambda: b"fake-jpeg-12",
    )
    with (
        mock.patch("utils.gcs.upload_bytes") as mock_upload,
        mock.patch(
            "utils.gcs.public_url", return_value="https://api.example/durable"
        ) as mock_public_url,
    ):
        urls = pilot_views._persist_provider_uploads(
            tenant_id=5,
            code="PROV1",
            files=[fake_file],
            bucket_folder="receipts",
        )
    assert urls == ["https://api.example/durable"]
    mock_upload.assert_called_once()
    assert mock_public_url.call_args.kwargs.get("durable") is True


def test_selected_subfields_helper():
    class SelectedField:
        def __init__(self, name: str, selections=()):
            self.name = name
            self.selections = list(selections)

    class InlineFragment:
        def __init__(self, selections):
            self.selections = list(selections)

    class FragmentSpread:
        name = "SomeFrag"

    info_simple = SimpleNamespace(
        selected_fields=[
            SelectedField(
                "workspaceOverview",
                [SelectedField("tenantName"), SelectedField("auditLogs")],
            )
        ]
    )
    assert pilot_schema._selected_subfields(cast(Any, info_simple)) == frozenset(
        {"tenantname", "auditlogs"}
    )

    info_inline = SimpleNamespace(
        selected_fields=[
            SelectedField(
                "canonicalVisits",
                [InlineFragment([SelectedField("uuid"), SelectedField("costLines")])],
            )
        ]
    )
    assert pilot_schema._selected_subfields(cast(Any, info_inline)) == frozenset(
        {"uuid", "costlines"}
    )

    info_frag = SimpleNamespace(
        selected_fields=[SelectedField("canonicalVisits", [FragmentSpread()])]
    )
    assert pilot_schema._selected_subfields(cast(Any, info_frag)) is None
    assert (
        pilot_schema._selected_subfields(cast(Any, SimpleNamespace(selected_fields=[])))
        is None
    )


def test_sql_compiles_exists_without_distinct_and_mcp_usage_and_finance_queue():
    # 1. Event dashboard Exists(...) query compiles cleanly without SELECT DISTINCT.
    has_legacy = Exists(recap_models.Recap.objects.filter(event_id=OuterRef("pk")))
    has_custom = Exists(recap_models.CustomRecap.objects.filter(event_id=OuterRef("pk")))
    ev_qs = event_models.Event.objects.filter(has_legacy | has_custom)
    ev_sql, _ = ev_qs.query.get_compiler("default").as_sql()
    assert "EXISTS(" in ev_sql.upper()
    assert "SELECT DISTINCT" not in ev_sql.upper()

    # 2. MCP per-tool usage aggregation compiles cleanly.
    mcp_qs = (
        mcp_models.McpToolCall.objects.filter(connection__revoked_at__isnull=True)
        .values("tool")
        .annotate(
            calls=Count("id"),
            errors=Count("id", filter=~Q(status=mcp_models.McpToolCall.STATUS_OK)),
            avg_latency=Avg("latency_ms"),
        )
        .order_by("-calls", "tool")[:50]
    )
    mcp_sql, _ = mcp_qs.query.get_compiler("default").as_sql()
    assert "AVG(" in mcp_sql.upper()
    assert "LIMIT 50" in mcp_sql.upper()

    # 3. Finance exception queue compiles cleanly with LIMIT/OFFSET bounds.
    from pilot import models as pilot_models

    fin_qs = pilot_models.FinanceException.objects.select_related(
        "canonical_visit",
        "cost_line",
        "provider",
        "owner",
        "resolved_by",
        "recap_file",
    ).filter(tenant_id=1)[10:35]
    fin_sql, _ = fin_qs.query.get_compiler("default").as_sql()
    assert "LIMIT 25" in fin_sql.upper()
    assert "OFFSET 10" in fin_sql.upper()

    assert pilot_finance.FINANCE_QUEUE_DEFAULT_LIMIT == 200
    assert pilot_finance.FINANCE_QUEUE_MAX_LIMIT == 500
    assert billing_queries.INVOICES_DEFAULT_LIMIT == 200
    assert billing_queries.INVOICES_MAX_LIMIT == 500
    assert receipts_queries.RECEIPTS_LIST_MAX_LIMIT == 500


@pytest.mark.asyncio
async def test_canonical_visits_and_finance_queue_do_not_write_on_read():
    fake_access = SimpleNamespace(
        is_ignite_admin=True,
        tenant=SimpleNamespace(id=1, name="Brand"),
        can_view_brand_consolidated=True,
        provider=None,
        allowed_canonical_visits_q=lambda: Q(tenant_id=1),
    )
    info = SimpleNamespace(selected_fields=[])

    empty_qs = mock.MagicMock()
    empty_qs.filter.return_value = empty_qs
    empty_qs.prefetch_related.return_value = empty_qs
    empty_qs.order_by.return_value = []

    with (
        mock.patch.object(pilot_schema, "_access_for_info", return_value=fake_access),
        mock.patch.object(
            pilot_schema, "sync_existing_events_to_canonical_visits"
        ) as mock_sync,
        mock.patch.object(pilot_schema, "evaluate_finance_exceptions") as mock_eval,
        mock.patch.object(
            pilot_schema.CanonicalVisit.objects,
            "select_related",
            return_value=empty_qs,
        ),
        mock.patch.object(
            pilot_schema, "list_finance_exceptions", return_value=[]
        ) as mock_list,
        mock.patch.object(
            pilot_schema, "list_operational_field_notices", return_value=[]
        ),
    ):
        visits = await pilot_schema.PilotQueries().canonical_visits(info)
        queue = await pilot_schema.PilotQueries().finance_exception_queue(
            info, limit=50, offset=10
        )

    assert visits == []
    assert queue.exceptions == []
    mock_sync.assert_not_called()
    mock_eval.assert_not_called()
    assert mock_list.call_args.kwargs["limit"] == 50
    assert mock_list.call_args.kwargs["offset"] == 10


@pytest.mark.asyncio
async def test_resolve_no_show_cascade_validation_and_mcp_schema_fields():
    # AiConnectorInfo exposes tool_usage_last_30_days field.
    strawberry_def = getattr(mcp_schema.AiConnectorInfo, "__strawberry_definition__")
    field_names = {f.python_name for f in strawberry_def.fields}
    assert "tool_usage_last_30_days" in field_names

    # resolve_no_show_cascade rejects non-staff and invalid status.
    inp_bad = staffing_schema.ResolveNoShowCascadeInput(
        alert_uuid="00000000-0000-0000-0000-000000000001",
        status="open",
    )
    with mock.patch.object(
        staffing_schema._StaffingAccess,
        "is_ignite_staff",
        new=mock.AsyncMock(return_value=False),
    ):
        res_denied = await staffing_schema.IgniteStaffingMutations().resolve_no_show_cascade(
            SimpleNamespace(), inp_bad
        )
    assert res_denied.success is False
    assert "staff" in res_denied.message.lower()

    with mock.patch.object(
        staffing_schema._StaffingAccess,
        "is_ignite_staff",
        new=mock.AsyncMock(return_value=True),
    ):
        res_bad_status = await staffing_schema.IgniteStaffingMutations().resolve_no_show_cascade(
            SimpleNamespace(), inp_bad
        )
    assert res_bad_status.success is False
    assert "covered" in res_bad_status.message.lower()

    fake_alert = SimpleNamespace(
        id=9,
        uuid="00000000-0000-0000-0000-000000000009",
        tenant_id=1,
        tenant=SimpleNamespace(name="Test Brand"),
        event_id=2,
        event=SimpleNamespace(uuid="ev-uuid", name="Demo"),
        trigger_reason=staffing_models.NoShowCascadeAlert.REASON_MANUAL,
        status=staffing_models.NoShowCascadeAlert.STATUS_OPEN,
        minutes_past_start=20,
        notified_backup_bas=[],
        delivery_audit=[],
        ops_notified_emails=[],
        notes="Initial",
        dispatched_at=None,
        resolved_at=None,
        created_at=staffing_schema.timezone.now(),
        save=mock.MagicMock(),
    )
    fake_qs = mock.MagicMock()
    fake_qs.filter.return_value.first.return_value = fake_alert
    inp_ok = staffing_schema.ResolveNoShowCascadeInput(
        alert_uuid=fake_alert.uuid,
        status="covered",
        notes="Backup BA confirmed.",
    )
    with (
        mock.patch.object(
            staffing_schema._StaffingAccess,
            "is_ignite_staff",
            new=mock.AsyncMock(return_value=True),
        ),
        mock.patch.object(
            staffing_schema.NoShowCascadeAlert.objects,
            "select_related",
            return_value=fake_qs,
        ),
    ):
        res_ok = await staffing_schema.IgniteStaffingMutations().resolve_no_show_cascade(
            SimpleNamespace(), inp_ok
        )
    assert res_ok.success is True
    assert fake_alert.status == "covered"
    assert fake_alert.resolved_at is not None
    assert "Initial\nBackup BA confirmed." == fake_alert.notes
    fake_alert.save.assert_called_once_with(
        update_fields=["status", "notes", "resolved_at", "updated_at"]
    )
