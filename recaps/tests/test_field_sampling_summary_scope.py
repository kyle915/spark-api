"""The field report's AI summary reads the same recaps the report shows.

A brand user gets approved recaps only and a distributor user only their own;
Ignite staff still get every filed recap.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest

from recaps import report_types


def _run(*, is_staff: bool, distributor_ids):
    resolver = report_types.FieldSamplingReportMutations.generate_field_sampling_callout_summary
    func = getattr(resolver, "base_resolver", None)
    call = func.wrapped_func if func is not None else resolver
    service = mock.Mock()
    service.resolve_target_tenant_id = mock.AsyncMock(return_value=7)
    service.is_ambassador_caller = mock.AsyncMock(return_value=False)
    service.is_staff_caller = mock.AsyncMock(return_value=is_staff)

    async def _inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    with (
        mock.patch.object(report_types, "_CampaignReportService", return_value=service),
        mock.patch.object(report_types, "run_offthread", side_effect=_inline),
        mock.patch.object(
            report_types, "_caller_distributor_ids", return_value=distributor_ids
        ),
        mock.patch(
            "spark_mcp.privacy.Scrubber", return_value=SimpleNamespace(text=str)
        ),
        mock.patch("tenants.models.Tenant.objects") as tenants,
        mock.patch(
            "recaps.field_sampling_report.field_callouts",
            return_value=[{"text": "Shoppers liked mango."}],
        ) as callouts,
        mock.patch(
            "recaps.field_sampling_report.samples_per_hour", return_value={}
        ) as rate,
        mock.patch(
            "recaps.report_types.generate_ai_callout_summary",
            return_value="Mango did well.",
            create=True,
        ),
        mock.patch(
            "recaps.field_sampling_report.generate_ai_callout_summary",
            return_value="Mango did well.",
        ),
    ):
        tenants.filter.return_value.first.return_value = SimpleNamespace(id=7, name="Brand")
        result = asyncio.run(
            call(None, SimpleNamespace(), "7", "2026-12-01", "2026-12-07")
        )
    return result, callouts, rate


@pytest.mark.parametrize(
    ("is_staff", "distributor_ids"),
    [(False, None), (False, [3]), (True, None)],
)
def test_summary_uses_the_callers_own_scope(is_staff, distributor_ids):
    result, callouts, rate = _run(is_staff=is_staff, distributor_ids=distributor_ids)
    assert result.summary == "Mango did well."
    for spy in (callouts, rate):
        assert spy.call_args.kwargs == {
            "approved_only": not is_staff,
            "distributor_ids": distributor_ids,
        }
