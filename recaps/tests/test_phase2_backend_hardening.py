"""Unit tests for Phase 2 backend hardening (zero DB migrations).

Covers:
1. Ops-admin-only lock on ``approveRecap`` / ``approveCustomRecap``
2. Read-only client Billing & Invoices (drafts hidden, writes admin-only)
3. ``RequestQueriesService`` N+1 select_related/prefetch + ``activation_plan`` cache hit
4. ``get_signoff_resolution`` per-instance memoization (1 query across 3 GraphQL fields)
5. ``utils.date_bounds`` index-friendly UTC date range bounds
6. ``pilot.webhooks._NoRedirectHandler`` SSRF 3xx redirect rejection
7. ``utils.private_media.signed_read_url`` shared Django L2 cache reuse
"""

from __future__ import annotations

import datetime
import time
import urllib.error
import urllib.request
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core.cache import cache as django_cache

from billing.mutations import BillingMutations
from billing.queries import BillingQueries, InvoiceQueriesService
from events.queries import RequestQueriesService
from events.types import Request as RequestGraphQLType
from pilot.webhooks import _NoRedirectHandler
from recaps.client_signoff import (
    _clear_signoff_resolution,
    get_signoff_resolution,
)
from recaps.inputs import ApproveCustomRecapInput, ApproveRecapInput
from recaps.mutations import RecapMutationService
from utils.date_bounds import (
    date_gte_bound,
    date_lt_next_bound,
    date_range_q,
    exact_date_q,
)
from utils import private_media


def test_date_bounds_produces_index_friendly_utc_bounds():
    start_dt = date_gte_bound("2026-12-01")
    end_dt = date_lt_next_bound(datetime.date(2026, 12, 6))
    assert start_dt == datetime.datetime(
        2026, 12, 1, 0, 0, tzinfo=datetime.timezone.utc
    )
    assert end_dt == datetime.datetime(
        2026, 12, 7, 0, 0, tzinfo=datetime.timezone.utc
    )

    q_exact = exact_date_q("event__date", "2026-12-06")
    assert dict(q_exact.children) == {
        "event__date__gte": datetime.datetime(
            2026, 12, 6, 0, 0, tzinfo=datetime.timezone.utc
        ),
        "event__date__lt": datetime.datetime(
            2026, 12, 7, 0, 0, tzinfo=datetime.timezone.utc
        ),
    }

    q_range = date_range_q("date", start="2026-11-01", end="2026-11-30")
    assert dict(q_range.children) == {
        "date__gte": datetime.datetime(
            2026, 11, 1, 0, 0, tzinfo=datetime.timezone.utc
        ),
        "date__lt": datetime.datetime(
            2026, 12, 1, 0, 0, tzinfo=datetime.timezone.utc
        ),
    }


def test_request_queries_select_related_eliminates_tracker_n_plus_one():
    sr = set(RequestQueriesService._SELECT_RELATED)
    assert "status" in sr
    assert "request_type" in sr
    assert "activation_plan" in sr


@pytest.mark.asyncio
async def test_activation_plan_resolver_uses_select_related_cache_without_db_hit():
    fake_plan = SimpleNamespace(
        id=42,
        uuid="01900000-0000-7000-8000-000000000042",
        name="Summer Field Wave",
        concept_brief="",
        start_date=datetime.date(2026, 6, 1),
        end_date=datetime.date(2026, 8, 31),
        markets=["CA"],
        activation_types=["field_sampling"],
        stage="active",
        target_count=10,
        target_samples=500,
        budget_dollars=None,
        staffing_required=True,
        default_ba_count=2,
        default_shift_hours=4,
        load_in_notes="",
        dress_code="",
        gear_notes="",
        ba_role_scope="",
        created_at=datetime.datetime(2026, 5, 1, tzinfo=datetime.timezone.utc),
        updated_at=datetime.datetime(2026, 5, 2, tzinfo=datetime.timezone.utc),
    )
    fake_req = SimpleNamespace(
        activation_plan_id=42,
        _state=SimpleNamespace(fields_cache={"activation_plan": fake_plan}),
    )

    with patch("events.models.ActivationPlan.objects") as mock_mgr:
        mock_mgr.filter.side_effect = AssertionError("must not hit DB when prefetched")
        resolver: Any = RequestGraphQLType.activation_plan
        info = SimpleNamespace(context=SimpleNamespace(request=None))
        resolved = await resolver(fake_req, info)

    assert resolved is not None
    assert str(resolved.id) == "42"
    assert resolved.name == "Summer Field Wave"


def test_get_signoff_resolution_memoizes_per_recap_instance():
    recap = SimpleNamespace(pk=777, client_signoff_status="has_feedback")
    row = SimpleNamespace(
        body="Fixed photo count",
        created_at=datetime.datetime(2026, 12, 6, 12, 0, tzinfo=datetime.timezone.utc),
        author_name="Ignite Ops",
    )
    qs = MagicMock()
    qs.order_by.return_value.first.return_value = row

    with patch("recaps.client_signoff._resolution_queryset", return_value=qs) as mock_qs:
        r1 = get_signoff_resolution(recap, kind="custom")
        r2 = get_signoff_resolution(recap, kind="custom")
        r3 = get_signoff_resolution(recap, kind="custom")

    assert r1 == r2 == r3
    assert r1["note"] == "Fixed photo count"
    # Three GraphQL field reads hit the queryset only once!
    assert mock_qs.call_count == 1

    with patch("recaps.client_signoff._resolution_queryset", return_value=qs):
        _clear_signoff_resolution(recap, kind="custom")
        assert not hasattr(recap, "_cached_signoff_resolution")


@pytest.mark.asyncio
async def test_approve_recap_and_custom_recap_reject_non_admin_before_db():
    svc = RecapMutationService.with_input(ApproveRecapInput(id="123", approved=True))
    svc.user = SimpleNamespace(id=9, email="buyer@brand.com", is_authenticated=True)
    with patch.object(svc, "_caller_is_admin", new=AsyncMock(return_value=False)):
        with pytest.raises(Exception, match="authorized"):
            await svc.approve_recap()

    svc_c = RecapMutationService.with_input(
        ApproveCustomRecapInput(id="123", approved=True)
    )
    svc_c.user = SimpleNamespace(id=9, email="buyer@brand.com", is_authenticated=True)
    with patch.object(svc_c, "_caller_is_admin", new=AsyncMock(return_value=False)):
        with pytest.raises(Exception, match="authorized"):
            await svc_c.approve_custom_recap()


@pytest.mark.asyncio
async def test_billing_mutations_reject_brand_client_and_queries_exclude_drafts():
    client_user = SimpleNamespace(
        id=11,
        email="finance@brand.com",
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
    )
    info = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace(user=client_user)))

    from billing.inputs import (
        CreateInvoiceInput,
        DeleteInvoiceInput,
        InvoiceFiltersInput,
        SetInvoiceStatusInput,
        UpdateInvoiceInput,
    )

    with patch(
        "billing.queries.resolve_request_user_access",
        new=AsyncMock(return_value=("client", False, False, "finance@brand.com")),
    ):
        muts = BillingMutations()
        res_create = await muts.create_invoice(info, CreateInvoiceInput(tenant_id="5"))
        res_update = await muts.update_invoice(info, UpdateInvoiceInput(id="5"))
        res_status = await muts.set_invoice_status(
            info, SetInvoiceStatusInput(id="5", status="paid")
        )
        res_delete = await muts.delete_invoice(info, DeleteInvoiceInput(id="5"))

        for res in (res_create, res_update, res_status, res_delete):
            assert res.success is False
            assert "admin" in res.message.lower()

        # Client asking for draft invoices gets empty list immediately
        queries = BillingQueries()
        with patch.object(
            InvoiceQueriesService, "get_user", new=AsyncMock(return_value=client_user)
        ), patch.object(
            InvoiceQueriesService,
            "get_user_tenant",
            new=AsyncMock(return_value=SimpleNamespace(id=5)),
        ):
            drafts = await queries.invoices(
                info, InvoiceFiltersInput(tenant_id="99", status="draft")
            )
            assert drafts == []


def test_webhook_no_redirect_handler_blocks_3xx_ssrf():
    handler = _NoRedirectHandler()
    req = urllib.request.Request("https://hooks.brand.example/spark", method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        handler.redirect_request(
            req,
            fp=None,
            code=302,
            msg="Found",
            headers={},
            newurl="http://169.254.169.254/latest/meta-data/",
        )
    assert exc_info.value.code == 302
    assert "Redirects are not permitted" in str(exc_info.value.reason)


def test_private_media_signed_read_url_shares_across_workers_via_django_cache():
    private_media.clear_signed_cache()
    django_cache.clear()
    calls = []

    def _fake_sign(blob, *, expiration_minutes, response_type=None, response_disposition=None):
        calls.append((blob, expiration_minutes))
        return f"https://storage.googleapis.com/signed/{blob}?sig=1"

    with patch("utils.gcs.generate_download_url", side_effect=_fake_sign):
        url1, exp1 = private_media.signed_read_url("recaps/1/hero.jpg")
        assert len(calls) == 1
        assert exp1 > time.time()

        # Simulate a second Cloud Run worker with an empty process-local dict
        private_media._SIGNED_CACHE.clear()
        url2, exp2 = private_media.signed_read_url("recaps/1/hero.jpg")
        assert url2 == url1
        assert abs(exp2 - exp1) < 0.01
        assert len(calls) == 1  # Served from shared Django cache!
