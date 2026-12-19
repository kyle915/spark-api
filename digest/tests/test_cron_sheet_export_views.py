"""Unit tests for extracted ``digest.cron_sheet_export_views`` indirection."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.test import RequestFactory, override_settings

from digest import cron_sheet_export_views, cron_views


EXTRACTED_VIEWS = (
    "AddLdOthersRowView",
    "AddLdTypeRowsView",
    "BuildPoliTabView",
    "BuildTorchCombinedTabView",
    "DescribeSheetTabsView",
    "DiagnoseTorchSheetView",
    "ExplainRequestMirrorView",
    "ExportExpenseReceiptsView",
    "ExportGirlbeerSummaryView",
    "ExportLdRecapsView",
    "ExportLdSummaryView",
    "ExportRecapPdfView",
    "ExportRecapsToSheetView",
    "FixLdKpiTotalsView",
    "FixLdOrphanLogRowsView",
    "FlattenTorchSheetView",
    "ReconcileTrackerRowsView",
    "ReflowTorchSheetView",
    "SyncEventCalendarScheduleView",
    "SyncSheetStaffingView",
    "SyncTenantToSheetIncrementalView",
    "WeeklyMileageReportView",
)


def test_reexported_and_registered_from_cron_views():
    registered = set(cron_views._registered_views().values())
    for name in EXTRACTED_VIEWS:
        cls = getattr(cron_sheet_export_views, name)
        assert getattr(cron_views, name) is cls
        assert cls in registered


@override_settings(INTERNAL_CRON_SECRET="secret")
@patch("digest.cron_views.call_command")
def test_export_recaps_to_sheet_routes_call_command_via_cron_views(mock_call):
    req = RequestFactory().post(
        "/internal/cron/export-recaps-to-sheet?tenant_slug=girl-beer&dry_run=true",
        HTTP_X_CRON_SECRET="secret",
    )
    resp = cron_views.ExportRecapsToSheetView.as_view()(req)
    assert resp.status_code == 200
    assert mock_call.called
    assert mock_call.call_args.args[0] == "export_recaps_to_sheet"


@pytest.mark.asyncio
@override_settings(INTERNAL_CRON_SECRET="secret")
async def test_sync_sheet_staffing_routes_lock_and_call_command_via_cron_views():
    @contextmanager
    def _acquired(_name):
        yield True

    req = RequestFactory().post(
        "/internal/cron/sync-sheet-staffing",
        HTTP_X_CRON_SECRET="secret",
    )
    with (
        patch("digest.cron_views.cron_advisory_lock", side_effect=_acquired) as mock_lock,
        patch("digest.cron_views.call_command") as mock_call,
    ):
        resp = await cron_views.SyncSheetStaffingView().post(req)
    assert resp.status_code == 200
    assert mock_lock.called
    assert mock_call.called
    assert mock_call.call_args.args[0] == "sync_sheet_staffing"
