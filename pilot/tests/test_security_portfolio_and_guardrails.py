"""Security, multi-brand portfolio optimization, dashboard isolation, and guardrail tests.

Covers:
1. Buyer inquiry recipient leak fix (excluding ambassadors & PROVIDER_ROLES),
   fail-open Close CRM note sync, store dossier inquiry support, and
   zero-migration inquiry status updates (`updateBuyerInquiryStatus`).
2. Multi-brand portfolio access isolation (rejecting ambassadors & PROVIDER_ROLES)
   and O(1) bulk N+1 elimination + `cached_tenant_report` reuse.
3. Cross-tenant BA read leak fixes on Distributor/Retailer/RequestType/ProductType/
   Product query services, public booking email redaction, and `EventPnlRow` margin fields.
4. Dashboard Goal IDOR fix, per-user `goalsProgress` cache isolation, dynamic
   `_get_available_quarters` (no hardcoded 2026), and active dashboard cache signals.
5. POS inbound email secret settings & fail-closed 503, public provider submission
   input validation / bounds / proof_url scheme enforcement / atomic transaction,
   and webhook HTML escaping + atomic `F("consecutive_failures") + 1` updates.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid as uuid_lib

from django.conf import settings as django_settings
from django.core.cache import cache
from django.db.models import Case, Count, Max, Min, Q, Sum
from django.test import RequestFactory, override_settings
from django.utils import timezone
import pytest

from ambassadors.models import Ambassador, AmbassadorEvent, PushNotification
from brand_insights.models import DemoBudgetTarget
from brand_insights.pitch_decks import (
    BUYER_INQUIRY_STATUSES,
    _sync_buyer_inquiry_to_close,
    list_buyer_inquiries,
    record_store_dossier_buyer_inquiry,
    update_buyer_inquiry_status,
)
from brand_insights.pitch_schema import BuyerInquiryItem
from events.cancelled import active_event_q
from events.models import (
    Distributor,
    Event,
    EventType,
    Product,
    ProductType,
    Request,
    RequestType,
    Retailer,
)
from events.queries import (
    ClientQueries,
    DistributorQueries,
    DistributorQueriesService,
    EventQueries,
    ProductQueriesService,
    ProductTypeQueriesService,
    RequestTypeQueriesService,
    RetailerQueriesService,
)
from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    ProviderAssignment,
    ProviderOrganization,
    RetailerSalesImport,
    WebhookDelivery,
    WebhookEndpoint,
    WorkspaceAuditLog,
    WorkspaceMembership,
)
from pilot.permissions import ResolvedWorkspaceAccess, resolve_workspace_access
from pilot.portfolio import (
    accessible_portfolio_tenants,
    build_multi_brand_portfolio,
)
from pilot.views import (
    _pos_inbound_secret_required,
    public_pos_feed_inbound_email_view,
    public_provider_submission_view,
)
from pilot.webhooks import (
    AUTO_PAUSE_FAILURE_THRESHOLD,
    _deliver_once,
    _notify_webhook_auto_paused,
)
from pilot.workspaces import create_or_update_provider, upsert_workspace_membership
from recaps.models import CustomRecap, Recap
from sales_assist.models import CloseLink
from tenants.dashboard import inputs as dash_inputs
from tenants.dashboard import queries as dash_queries
from tenants.dashboard import signals as dash_signals
from tenants.dashboard import types as dash_types
from tenants.dashboard.services import DashboardQueriesService
from tenants.models import Goal, Role, Tenant, TenantedUser, User
from tenants.tests.base import ensure_role

_REQUIRES_POSTGRES = pytest.mark.skipif(
    "sqlite3" in str((django_settings.DATABASES.get("default") or {}).get("ENGINE", "")),
    reason="Full migration DB tests require PostgreSQL (ArrayField default=list).",
)


def _mk_user(
    email: str,
    role_slug: str = Role.CLIENT_SLUG,
    *,
    is_staff: bool = False,
) -> User:
    role = ensure_role(role_slug.replace("-", " ").title(), slug=role_slug)
    return User.objects.create_user(
        email=email,
        username=email,
        password="test-password-123",
        first_name=email.split("@")[0].title(),
        last_name="Tester",
        role=role,
        is_staff=is_staff,
    )


# ---------------------------------------------------------------------------
# 1. Fast SQL compilation checks (all new/edited ORM queries)
# ---------------------------------------------------------------------------


def test_all_new_and_edited_orm_queries_compile():
    today = date(2026, 12, 9)
    tenant_ids = [1, 2, 3]
    cutoff = timezone.now() - timedelta(days=90)

    querysets = [
        # Buyer inquiry recipient scoping (client & spark-admin only)
        TenantedUser.objects.filter(
            tenant_id=1,
            is_active=True,
            user__is_active=True,
            user__role__slug__in=("client", "spark-admin"),
        ).exclude(user__email__in=("system@spark.local",)),
        WorkspaceMembership.objects.filter(tenant_id=1).filter(
            Q(workspace_role__in=list(WorkspaceMembership.PROVIDER_ROLES))
            | Q(provider__isnull=False)
        ),
        # Close CRM lookup & buyer inquiry audit row lookup
        CloseLink.objects.filter(tenant_id=1, active=True).exclude(close_lead_id=""),
        WorkspaceAuditLog.objects.select_related("tenant").filter(
            uuid=str(uuid_lib.uuid4()),
            category="buyer_inquiry",
        ),
        # Multi-brand portfolio bulk queries (O(1) across tenant_ids)
        DemoBudgetTarget.objects.filter(
            tenant_id__in=tenant_ids,
            month=date(2026, 12, 1),
            scope_type=DemoBudgetTarget.SCOPE_WORKSPACE,
        )
        .order_by("tenant_id", "-updated_at", "-id")
        .values_list("tenant_id", "target_amount"),
        BrandCostLine.objects.filter(
            tenant_id__in=tenant_ids,
            canonical_visit__visit_date__gte=date(2026, 11, 1),
            canonical_visit__visit_date__lte=today,
            amount__isnull=False,
        )
        .values("tenant_id")
        .annotate(total=Sum("amount")),
        Event.objects.filter(
            active_event_q(""),
            tenant_id__in=tenant_ids,
            date__date__gte=today,
            date__date__lte=today + timedelta(days=30),
        )
        .values("tenant_id")
        .annotate(cnt=Count("id")),
        Recap.objects.filter(
            event__tenant_id__in=tenant_ids,
            approved=False,
            archived_at__isnull=True,
        )
        .values("event__tenant_id")
        .annotate(cnt=Count("id")),
        CustomRecap.objects.filter(
            tenant_id__in=tenant_ids,
            approved=False,
            archived_at__isnull=True,
        )
        .values("tenant_id")
        .annotate(cnt=Count("id")),
        RetailerSalesImport.objects.filter(
            tenant_id__in=tenant_ids,
            is_active_version=True,
        )
        .values("tenant_id")
        .annotate(cnt=Count("id")),
        # Booked-shift check for mobile BA catalog access
        AmbassadorEvent.objects.filter(
            ambassador__user_id=1,
            tenant_id=2,
        ).filter(Q(is_approved=True) | Q(event__date__gte=cutoff)),
        # Dynamic quarter bounds queries
        Event.objects.exclude(request__deleted_at__isnull=False).filter(
            tenant_id__in=tenant_ids
        ),
        # Webhook atomic auto-pause predicate
        WebhookEndpoint.objects.filter(
            pk=1,
            is_active=True,
            consecutive_failures__gte=AUTO_PAUSE_FAILURE_THRESHOLD,
        ),
        # Dashboard RMM same-tenant membership validation
        Event.objects.filter(tenant_id=1, rmm_asigned_id=2),
    ]

    for qs in querysets:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()

    # Also compile Min/Max aggregate expressions for dynamic quarters
    agg_qs = Event.objects.annotate(
        d_min=Min("date"),
        d_max=Max("date"),
    )
    sql_agg, _ = agg_qs.query.get_compiler("default").as_sql()
    assert "MIN(" in sql_agg.upper() and "MAX(" in sql_agg.upper()


# ---------------------------------------------------------------------------
# 2. Buyer inquiry leak fix, Close CRM sync, store dossier & status updates
# ---------------------------------------------------------------------------


def test_buyer_inquiry_recipient_filter_excludes_ambassadors_and_providers():
    tenant = Tenant(id=42, name="Suncrest Sparkling")
    fake_audit = SimpleNamespace(uuid=uuid_lib.uuid4())
    captured_pushes: list = []

    mock_tu = MagicMock()
    # Returns brand client (10) AND an agency user (20) who also had a TenantedUser
    mock_tu.filter.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value = [
        10,
        20,
    ]

    mock_wm = MagicMock()
    # Active brand ws returns [11]
    mock_wm.filter.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value = [
        11
    ]
    # Provider membership lookup returns [20] -> must exclude user 20!
    mock_wm.filter.return_value.filter.return_value.values_list.return_value = [20]
    # Revoked lookup returns []
    mock_wm.filter.return_value.values_list.return_value = []

    mock_u = MagicMock()
    mock_u.filter.return_value.filter.return_value.exclude.return_value.exclude.return_value.values_list.return_value.__getitem__.return_value = [
        99
    ]

    with (
        patch("pilot.models.WorkspaceAuditLog.objects.create", return_value=fake_audit) as mock_create,
        patch("tenants.models.TenantedUser.objects", mock_tu),
        patch("pilot.models.WorkspaceMembership.objects", mock_wm),
        patch("tenants.models.User.objects", mock_u),
        patch(
            "ambassadors.models.PushNotification.objects.bulk_create",
            side_effect=lambda rows: captured_pushes.extend(rows),
        ),
        patch("pilot.webhooks.dispatch_webhook_event", return_value=1),
        patch("brand_insights.pitch_decks._sync_buyer_inquiry_to_close", return_value=False) as mock_close,
    ):
        out = record_store_dossier_buyer_inquiry(
            tenant=tenant,
            token="dossier-tok-1",
            name="Alex Buyer",
            email="alex@sprouts.example",
            store_key="sprouts:402",
            store_name="Sprouts #402 Austin",
            company="Sprouts",
            intent="expansion_doors",
            stores_count="25",
            note="Let's expand to TX region.",
        )

    assert out is fake_audit
    # Verify TenantedUser query restricts to client + spark-admin only
    tu_kwargs = mock_tu.filter.call_args.kwargs
    assert tu_kwargs["user__role__slug__in"] == ("client", "spark-admin")

    # Verify provider user 20 was excluded while brand client 10, brand ws 11, and staff 99 received push
    notified_ids = {p.user_id for p in captured_pushes}
    assert notified_ids == {10, 11, 99}
    assert 20 not in notified_ids

    # Verify store_dossier metadata & initial status
    create_kwargs = mock_create.call_args.kwargs
    assert create_kwargs["target_type"] == "store_dossier"
    assert create_kwargs["target_id"] == "sprouts:402"
    meta = create_kwargs["metadata"]
    assert meta["sourceKind"] == "store_dossier"
    assert meta["storeKey"] == "sprouts:402"
    assert meta["storeName"] == "Sprouts #402 Austin"
    assert meta["status"] == "new"
    assert meta["statusUpdatedAt"] is None
    mock_close.assert_called_once()


def test_sync_buyer_inquiry_to_close_fail_open_and_posts_note():
    tenant = Tenant(id=55, name="Fizz Craft")
    payload = {
        "buyerName": "Jordan Buyer",
        "buyerEmail": "jordan@grocer.example",
        "company": "Fresh Grocer",
        "intent": "sample_cases",
        "intentLabel": "Request sample cases",
        "storesCount": "40",
        "sourceKind": "pitch",
        "deckTitle": "Q4 Review",
        "note": "Send 3 cases to buyer office.",
    }

    # Unconfigured Close -> clean no-op without DB access
    with override_settings(CLOSE_API_KEY=""):
        assert _sync_buyer_inquiry_to_close(tenant, payload) is False

    # Configured with active CloseLink -> posts note
    fake_link = SimpleNamespace(close_lead_id="lead_abc123")
    fake_client = MagicMock()
    with patch("sales_assist.models.CloseLink.objects") as mock_links:
        mock_links.filter.return_value.exclude.return_value.first.return_value = fake_link
        ok = _sync_buyer_inquiry_to_close(tenant, payload, client=fake_client)
    assert ok is True
    fake_client.create_note.assert_called_once()
    lead_id_arg, note_arg = fake_client.create_note.call_args.args
    assert lead_id_arg == "lead_abc123"
    assert "Fizz Craft" in note_arg
    assert "Jordan Buyer" in note_arg
    assert "Fresh Grocer" in note_arg
    assert "40" in note_arg

    # Failing Close client -> fail-open (returns False, never raises)
    failing_client = MagicMock()
    failing_client.create_note.side_effect = RuntimeError("Close API 503")
    with patch("sales_assist.models.CloseLink.objects") as mock_links:
        mock_links.filter.return_value.exclude.return_value.first.return_value = fake_link
        assert _sync_buyer_inquiry_to_close(tenant, payload, client=failing_client) is False


def test_update_buyer_inquiry_status_validation_permissions_and_persistence():
    tenant_a = Tenant(id=101, name="Brand A")
    tenant_b = Tenant(id=102, name="Brand B")
    inq_uuid = str(uuid_lib.uuid4())

    fake_row = MagicMock()
    fake_row.uuid = inq_uuid
    fake_row.tenant = tenant_a
    fake_row.tenant_id = tenant_a.id
    fake_row.action = "sample_cases"
    fake_row.summary = "Request sample cases from Pat"
    fake_row.created_at = datetime(2026, 12, 1, 12, 0, tzinfo=dt_tz.utc)
    fake_row.metadata = {
        "sourceKind": "pitch",
        "deckTitle": "Q4 Pack",
        "buyerName": "Pat Buyer",
        "buyerEmail": "pat@retailer.example",
        "company": "Whole Foods",
        "intent": "sample_cases",
        "intentLabel": "Request sample cases",
        "status": "new",
    }

    brand_admin_user = SimpleNamespace(
        id=1,
        email="owner@branda.example",
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug="client"),
    )
    access_a = ResolvedWorkspaceAccess(
        user=brand_admin_user,
        tenant=tenant_a,
        membership=None,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        provider=None,
        is_ignite_admin=False,
        is_legacy_managed_member=False,
        can_approve_recaps=True,
        can_approve_finance=True,
        can_approve_spend=True,
    )
    access_b = ResolvedWorkspaceAccess(
        user=brand_admin_user,
        tenant=tenant_b,
        membership=None,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        provider=None,
        is_ignite_admin=False,
        is_legacy_managed_member=False,
        can_approve_recaps=True,
        can_approve_finance=True,
        can_approve_spend=True,
    )
    access_provider = ResolvedWorkspaceAccess(
        user=brand_admin_user,
        tenant=tenant_a,
        membership=None,
        workspace_role=WorkspaceMembership.ROLE_PROVIDER_MANAGER,
        provider=ProviderOrganization(id=9, name="Agency"),
        is_ignite_admin=False,
        is_legacy_managed_member=False,
        can_approve_recaps=False,
        can_approve_finance=False,
        can_approve_spend=False,
    )
    ba_user = SimpleNamespace(
        id=5,
        email="ba@test.example",
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug="ambassador"),
    )

    with (
        patch("brand_insights.pitch_decks.transaction.atomic"),
        patch("pilot.models.WorkspaceAuditLog.objects") as mock_wal,
    ):
        mock_wal.select_related.return_value.filter.return_value.first.return_value = fake_row

        # Invalid status rejected
        with pytest.raises(ValueError, match="Invalid inquiry status"):
            update_buyer_inquiry_status(access_a, inq_uuid, "invalid_status")

        # Invalid UUID rejected
        with pytest.raises(ValueError, match="Buyer inquiry not found"):
            update_buyer_inquiry_status(access_a, "not-a-uuid", "contacted")

        # Cross-tenant access rejected
        with pytest.raises(PermissionError):
            update_buyer_inquiry_status(access_b, inq_uuid, "contacted")

        # Provider-scoped access rejected
        with pytest.raises(PermissionError):
            update_buyer_inquiry_status(access_provider, inq_uuid, "contacted")

        # Provider-scoped list_buyer_inquiries also rejected
        with pytest.raises(PermissionError):
            list_buyer_inquiries(access_provider)

        # Ambassador user rejected
        with pytest.raises(PermissionError):
            update_buyer_inquiry_status(ba_user, inq_uuid, "contacted")

        # All 4 valid statuses succeed for authorized brand admin
        for st in BUYER_INQUIRY_STATUSES:
            res = update_buyer_inquiry_status(
                access_a, inq_uuid, st, note=f"Moved to {st}"
            )
            assert res["status"] == st
            assert res["status_note"] == f"Moved to {st}"
            assert res["status_updated_at"] is not None
            item = BuyerInquiryItem(**res)
            assert item.status == st
            assert item.status_note == f"Moved to {st}"
        assert fake_row.save.call_count == len(BUYER_INQUIRY_STATUSES)


# ---------------------------------------------------------------------------
# 3. Multi-brand portfolio isolation & bulk N+1 elimination
# ---------------------------------------------------------------------------


def test_accessible_portfolio_tenants_rejects_ambassador_and_provider():
    anon = SimpleNamespace(is_authenticated=False)
    assert accessible_portfolio_tenants(anon) == ([], False)

    ba_user = SimpleNamespace(
        pk=None,
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug=Role.AMBASSADOR_SLUG),
    )
    with patch("pilot.portfolio.TenantedUser.objects") as mock_tu:
        assert accessible_portfolio_tenants(ba_user) == ([], False)
        mock_tu.filter.assert_not_called()

    provider_client = SimpleNamespace(
        pk=None,
        is_authenticated=True,
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug=Role.CLIENT_SLUG),
    )
    with (
        patch("pilot.portfolio.WorkspaceMembership.objects") as mock_wm,
        patch("pilot.portfolio.TenantedUser.objects") as mock_tu,
    ):
        mock_wm.filter.return_value.filter.return_value.filter.return_value.exists.return_value = True
        assert accessible_portfolio_tenants(provider_client) == ([], False)
        mock_tu.filter.assert_not_called()


def test_build_multi_brand_portfolio_uses_bulk_queries_and_caches_rollups():
    cache.clear()
    t1 = SimpleNamespace(id=501, uuid="00000000-0000-0000-0000-000000000501", name="Alpha")
    t2 = SimpleNamespace(id=502, uuid="00000000-0000-0000-0000-000000000502", name="Beta")
    staff = SimpleNamespace(id=1, is_staff=True, is_authenticated=True)

    kpi_calls: list[int] = []

    def _fake_kpis(tid, _window):
        kpi_calls.append(tid)
        return SimpleNamespace(consumers_reached=100 if tid == 501 else 50, products_sold=25)

    with (
        patch("pilot.portfolio.accessible_portfolio_tenants", return_value=([t1, t2], True)),
        patch("pilot.portfolio._tenant_kpi_totals_window", side_effect=_fake_kpis),
        patch("pilot.portfolio._tenant_event_recap_counts_window", return_value=(2, 3)),
        patch(
            "pilot.portfolio.conversion_window_totals",
            return_value={"base": 100, "sold": 25, "n": 3},
        ),
        patch(
            "pilot.portfolio._bulk_budget_targets",
            return_value={501: Decimal("1000.00"), 502: Decimal("500.00")},
        ) as m_budget,
        patch(
            "pilot.portfolio._bulk_spend_by_tenant",
            return_value={501: Decimal("400.00"), 502: Decimal("250.00")},
        ) as m_spend,
        patch(
            "pilot.portfolio._bulk_upcoming_shifts",
            return_value={501: 4, 502: 2},
        ) as m_up,
        patch(
            "pilot.portfolio._bulk_pending_recaps",
            return_value={501: 1, 502: 0},
        ) as m_pend,
        patch(
            "pilot.portfolio._bulk_pos_active_imports",
            return_value={501: 2, 502: 1},
        ) as m_pos,
    ):
        first = build_multi_brand_portfolio(
            staff,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
        )
        # Second call should hit cached_tenant_report -> zero additional KPI calls
        second = build_multi_brand_portfolio(
            staff,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
        )

    assert first["brand_count"] == 2
    assert first["total_spend_amount"] == 650.0
    assert first["total_budget_target"] == 1500.0
    assert first["total_upcoming_shifts"] == 6
    assert first["total_pending_recaps"] == 1
    assert second == first
    # Each bulk helper was invoked once per portfolio call (NOT once per tenant)
    assert m_budget.call_count == 2
    assert m_spend.call_count == 2
    assert m_up.call_count == 2
    assert m_pend.call_count == 2
    assert m_pos.call_count == 2
    # KPI rollup computed once per tenant for current + prior window on cold pass, 0 on warm pass
    assert kpi_calls == [501, 501, 502, 502]


# ---------------------------------------------------------------------------
# 4. Cross-tenant BA catalog read leaks, public email redaction & EventPnlRow
# ---------------------------------------------------------------------------


def test_five_event_catalog_services_block_unrestricted_ambassador_access():
    ba = SimpleNamespace(
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug=Role.AMBASSADOR_SLUG),
    )
    client = SimpleNamespace(
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug=Role.CLIENT_SLUG),
    )
    admin = SimpleNamespace(
        is_staff=False,
        is_superuser=False,
        role=SimpleNamespace(slug=Role.SPARK_ADMIN_SLUG),
    )
    staff = SimpleNamespace(
        is_staff=True,
        is_superuser=False,
        role=None,
    )

    for cls in (
        DistributorQueriesService,
        RetailerQueriesService,
        RequestTypeQueriesService,
        ProductTypeQueriesService,
        ProductQueriesService,
    ):
        svc = cls()
        assert svc.has_unrestricted_tenant_access(ba) is False, cls.__name__
        assert svc.has_unrestricted_tenant_access(client) is False, cls.__name__
        assert svc.has_unrestricted_tenant_access(admin) is True, cls.__name__
        assert svc.has_unrestricted_tenant_access(staff) is True, cls.__name__


@pytest.mark.asyncio
async def test_public_clients_and_public_distributors_redact_emails():
    fake_tenant = SimpleNamespace(id=7, request_url_name="suncrest")
    client_node = SimpleNamespace(id=1, name="Alice Contact", email="secret-client@brand.co")
    dist_node = SimpleNamespace(id=2, name="RNDC Texas", email="ops-secret@rndc.example")
    client_conn = SimpleNamespace(edges=[SimpleNamespace(node=client_node)], total_count=1)
    dist_conn = SimpleNamespace(edges=[SimpleNamespace(node=dist_node)], total_count=1)

    with (
        patch("events.queries.Tenant.objects.get", return_value=fake_tenant),
        patch(
            "events.queries.ClientQueriesService.get_connection",
            return_value=client_conn,
        ),
        patch(
            "events.queries.DistributorQueriesService.get_ordered_queryset",
            return_value=MagicMock(),
        ),
        patch(
            "events.queries.DistributorQueriesService.get_connection",
            return_value=dist_conn,
        ),
    ):
        c_res = await ClientQueries().public_clients(MagicMock(), request_url_name="suncrest")
        d_res = await DistributorQueries().public_distributors(
            MagicMock(), request_url_name="suncrest"
        )

    assert c_res.edges[0].node.email == ""
    assert d_res.edges[0].node.email == ""


@pytest.mark.asyncio
async def test_event_pnl_row_populates_optional_margin_fields_with_safe_defaults():
    info = MagicMock()
    info.context.request.user = SimpleNamespace(pk=1, is_staff=True, email="ops@igniteproductions.co")
    rows_payload = [
        {
            "event_id": 10,
            "uuid": "ev-1",
            "name": "Legacy Row",
            "date": "2026-11-10",
            "ba_count": 1,
            "hours": 4.0,
            "labor_cost": 120.0,
            "spend": 20.0,
            "total_cost": 140.0,
            "estimated": False,
            "missing_rates": 0,
        },
        {
            "event_id": 11,
            "uuid": "ev-2",
            "name": "Enriched Row",
            "date": "2026-11-11",
            "ba_count": 2,
            "hours": 8.0,
            "labor_cost": 240.0,
            "spend": 60.0,
            "total_cost": 300.0,
            "estimated": False,
            "missing_rates": 0,
            "billable_revenue": 600.0,
            "invoiced_revenue": 600.0,
            "gross_margin": 300.0,
            "gross_margin_pct": 50.0,
            "is_billed": True,
        },
    ]

    with (
        patch(
            "utils.graphql.permissions.resolve_request_user_access",
            return_value=("spark-admin", True, False, "ops@igniteproductions.co"),
        ),
        patch("events.pnl.event_pnl_rows", return_value=rows_payload),
    ):
        out = await EventQueries().event_pnl(
            info,
            tenant_id="1",
            start_date="2026-11-01",
            end_date="2026-11-30",
        )

    assert len(out) == 2
    assert out[0].billable_revenue is None
    assert out[0].invoiced_revenue is None
    assert out[0].gross_margin is None
    assert out[0].gross_margin_pct is None
    assert out[0].is_billed is False
    assert out[1].billable_revenue == 600.0
    assert out[1].invoiced_revenue == 600.0
    assert out[1].gross_margin == 300.0
    assert out[1].gross_margin_pct == 50.0
    assert out[1].is_billed is True


# ---------------------------------------------------------------------------
# 5. Dashboard Goal IDOR, per-user cache isolation, dynamic quarters & signals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_goals_progress_rejects_foreign_tenant_and_foreign_rmm():
    class _FakeRole:
        @property
        async def is_spark_admin(self):
            return False

        @property
        async def is_client(self):
            return True

    user = SimpleNamespace(
        id=10,
        is_staff=False,
        is_superuser=False,
        role=_FakeRole(),
    )
    info = MagicMock()
    info.context.request.user = user
    service = DashboardQueriesService()

    # 1. Foreign tenant_id (200 not in allowed {100}) -> rejected before get_goals
    foreign_tenant_filters = dash_inputs.EventDashboardFiltersInput(tenant_id="200")
    with patch("tenants.dashboard.queries.get_goals") as mock_get_goals:
        res = await dash_queries._resolve_goals_progress(
            info,
            service,
            foreign_tenant_filters,
            date(2026, 10, 1),
            date(2026, 12, 31),
            allowed_tenant_ids={100},
        )
    assert res is None
    mock_get_goals.assert_not_called()

    # 2. Foreign rmm_asigned_id (999 not a member/RMM of tenant 100) -> rejected
    foreign_rmm_filters = dash_inputs.EventDashboardFiltersInput(
        tenant_id="100",
        rmm_asigned_id="999",
    )
    with (
        patch("tenants.dashboard.queries.tenant_models.TenantedUser.objects") as mock_tu,
        patch("tenants.dashboard.queries.event_models.Event.objects") as mock_ev,
        patch("tenants.dashboard.queries.get_goals") as mock_get_goals,
    ):
        mock_tu.filter.return_value.exists.return_value = False
        mock_ev.filter.return_value.exists.return_value = False
        res2 = await dash_queries._resolve_goals_progress(
            info,
            service,
            foreign_rmm_filters,
            date(2026, 10, 1),
            date(2026, 12, 31),
            allowed_tenant_ids={100},
        )
    assert res2 is None
    mock_get_goals.assert_not_called()


@pytest.mark.asyncio
async def test_event_dashboard_goals_not_leaked_across_users_in_same_tenant():
    cache.clear()
    user_a = SimpleNamespace(id=101, is_authenticated=True, is_staff=False, is_superuser=False)
    user_b = SimpleNamespace(id=202, is_authenticated=True, is_staff=False, is_superuser=False)
    info_a = MagicMock()
    info_a.context.request.user = user_a
    info_b = MagicMock()
    info_b.context.request.user = user_b

    goals_by_user = {
        101: [
            dash_types.GoalProgress(
                name="Events Target", target=50.0, current=25.0, percentage_complete=50.0
            )
        ],
        202: [
            dash_types.GoalProgress(
                name="Events Target", target=10.0, current=9.0, percentage_complete=90.0
            )
        ],
    }

    async def _fake_resolve_goals(info, _svc, _flt, _s, _e, *, allowed_tenant_ids=None):
        assert allowed_tenant_ids == {7}
        return goals_by_user[info.context.request.user.id]

    async def _fake_accessible(_self, _info):
        return {7}

    async def _fake_scope_token(_self, _info):
        return "t_shared_tenant_7"

    async def _passthrough_dist(_info, filters, _cls, _allowed):
        return filters

    filters = dash_inputs.EventDashboardFiltersInput(
        tenant_id="7",
        sections=["goals"],
    )

    with (
        patch(
            "tenants.dashboard.dashboard_scope.DashboardScope.accessible_tenant_ids",
            new=_fake_accessible,
        ),
        patch(
            "tenants.dashboard.dashboard_scope.DashboardScope.cache_scope_token",
            new=_fake_scope_token,
        ),
        patch(
            "tenants.dashboard.queries._enforce_distributor_dashboard_scope",
            new=_passthrough_dist,
        ),
        patch(
            "tenants.dashboard.queries._resolve_goals_progress",
            side_effect=_fake_resolve_goals,
        ),
        patch("tenants.dashboard.queries.event_models.Event.objects") as mock_ev_mgr,
    ):
        mock_ev_mgr.exclude.return_value.filter.return_value.filter.return_value.filter.return_value = MagicMock()
        with patch(
            "tenants.dashboard.queries.exclude_non_aggregate_recaps",
            side_effect=lambda qs, _p: qs,
        ):
            res_a = await dash_queries.DashboardQueries().event_dashboard(info_a, filters=filters)
            res_b = await dash_queries.DashboardQueries().event_dashboard(info_b, filters=filters)

    assert res_a.goals_progress[0].target == 50.0
    assert res_b.goals_progress[0].target == 10.0


def test_get_available_quarters_is_dynamic_not_hardcoded_2026():
    service = DashboardQueriesService()
    with patch("tenants.dashboard.services.timezone.localdate", return_value=date(2028, 4, 10)):
        quarters = service._get_available_quarters(years_back=2)
    assert quarters[:4] == ["Q1 2028", "Q2 2028", "Q3 2028", "Q4 2028"]
    assert all("2026" not in q for q in quarters)


def test_dashboard_signals_invalidate_active_namespaces_for_tenant_and_global():
    cache.clear()
    tid = 314

    def _snapshot() -> dict[tuple[str, int], int]:
        return {
            (ns, t): int(cache.get(f"dashboard:version:{ns}:{t}", 0) or 0)
            for ns in dash_signals.ACTIVE_DASHBOARD_NAMESPACES
            for t in (0, tid)
        }

    # Event, Request, AmbassadorEvent, CustomRecap, Goal, Recap
    recap_inst = Recap(event=Event(tenant_id=tid))
    receivers_and_instances = [
        (dash_signals.invalidate_cache_on_event_change, Event(tenant_id=tid)),
        (dash_signals.invalidate_cache_on_request_change, Request(tenant_id=tid)),
        (dash_signals.invalidate_cache_on_ambassador_event_change, AmbassadorEvent(tenant_id=tid)),
        (dash_signals.invalidate_cache_on_recap_change, recap_inst),
        (dash_signals.invalidate_cache_on_custom_recap_change, CustomRecap(tenant_id=tid)),
        (dash_signals.invalidate_cache_on_goal_change, Goal(tenant_id=tid)),
    ]

    for fn, inst in receivers_and_instances:
        before = _snapshot()
        fn(sender=type(inst), instance=inst)
        after = _snapshot()
        for key, prev_v in before.items():
            assert after[key] == prev_v + 1, f"{fn.__name__} did not bump {key}"


# ---------------------------------------------------------------------------
# 6. POS inbound secret, public provider validation & webhook hardening
# ---------------------------------------------------------------------------


def test_pos_inbound_email_settings_and_fail_closed_503_and_hmac():
    assert hasattr(django_settings, "POS_INBOUND_EMAIL_SECRET")
    assert hasattr(django_settings, "POS_INBOUND_EMAIL_DOMAIN")
    assert django_settings.POS_INBOUND_EMAIL_DOMAIN

    rf = RequestFactory()
    # Production fail-closed when POS_INBOUND_EMAIL_SECRET is empty
    with (
        override_settings(DEBUG=False, POS_INBOUND_EMAIL_SECRET=""),
        patch.dict(sys.modules, {}, clear=False),
    ):
        # Verify helper logic explicitly without pytest in sys.modules
        with patch.object(sys, "modules", {k: v for k, v in sys.modules.items() if k != "pytest"}):
            assert _pos_inbound_secret_required(django_settings) is True
            req = rf.post(
                "/api/public/pos-feed/inbound-email",
                data="{}",
                content_type="application/json",
            )
            resp = asyncio.run(public_pos_feed_inbound_email_view(req))
            assert resp.status_code == 503
            assert json.loads(resp.content)["error"] == "service_unavailable"

    # Configured secret -> constant-time verification enforced even in DEBUG/pytest
    with override_settings(DEBUG=True, POS_INBOUND_EMAIL_SECRET="s3cr3t-pos-key"):
        bad_req = rf.post(
            "/api/public/pos-feed/inbound-email",
            data="{}",
            content_type="application/json",
            HTTP_X_POS_INBOUND_SECRET="wrong-key",
        )
        assert asyncio.run(public_pos_feed_inbound_email_view(bad_req)).status_code == 403

        good_req = rf.post(
            "/api/public/pos-feed/inbound-email",
            data="{}",
            content_type="application/json",
            HTTP_X_POS_INBOUND_SECRET="s3cr3t-pos-key",
        )
        with (
            patch(
                "pilot.pos_inbound_email.parse_inbound_pos_email_request",
                return_value=SimpleNamespace(),
            ),
            patch(
                "pilot.pos_inbound_email.ingest_parsed_pos_email",
                return_value={"ok": True, "drops": []},
            ),
        ):
            ok_resp = asyncio.run(public_pos_feed_inbound_email_view(good_req))
            assert ok_resp.status_code == 200
            assert json.loads(ok_resp.content)["ok"] is True


def test_public_provider_submission_validation_bounds_and_schemes():
    rf = RequestFactory()
    fake_assignment = SimpleNamespace(
        scope_type=ProviderAssignment.SCOPE_PROGRAM,
        canonical_visit=None,
        event_type=None,
        event_type_id=None,
        submission_code="sub-code-1",
        tenant=SimpleNamespace(id=1, name="Brand A"),
        provider=SimpleNamespace(id=2, name="Agency 1"),
    )

    bad_payloads = [
        # Non-object JSON
        ("not-an-object", ["array", "payload"]),
        # Bad eventTypeId
        ("bad-event-type", {"storeName": "Store #1", "eventTypeId": "abc"}),
        # Bad visitDate
        ("bad-date", {"storeName": "Store #1", "visitDate": "2026-99-99"}),
        # Bad integer metric
        ("bad-samples", {"storeName": "Store #1", "samplesDistributed": "twelve"}),
        ("bool-samples", {"storeName": "Store #1", "samplesDistributed": True}),
        ("neg-consumers", {"storeName": "Store #1", "consumersSampled": -5}),
        # Bad Decimal spend
        ("bad-decimal", {"storeName": "Store #1", "productSpend": "not-a-decimal"}),
        ("nan-decimal", {"storeName": "Store #1", "productSpend": "NaN"}),
        ("neg-decimal", {"storeName": "Store #1", "productSpend": "-12.00"}),
        # Too many expense_lines (> 50)
        (
            "too-many-expenses",
            {
                "storeName": "Store #1",
                "expense_lines": [{"amount": "1.00"} for _ in range(51)],
            },
        ),
        # Too many receipts (> 20)
        (
            "too-many-receipts",
            {
                "storeName": "Store #1",
                "receipts": [f"https://cdn.example/r{i}.jpg" for i in range(21)],
            },
        ),
        # Disallowed proof_url schemes
        (
            "js-receipt-url",
            {"storeName": "Store #1", "receipts": ["javascript:alert(1)"]},
        ),
        (
            "data-photo-url",
            {"storeName": "Store #1", "photos": ["data:text/html,<script>1</script>"]},
        ),
        (
            "file-expense-proof",
            {
                "storeName": "Store #1",
                "expense_lines": [{"amount": "5.00", "proof_url": "file:///etc/passwd"}],
            },
        ),
    ]

    with patch(
        "pilot.views.resolve_assignment_by_submission_code",
        return_value=fake_assignment,
    ):
        for label, body in bad_payloads:
            req = rf.post(
                "/api/public/provider-submit/sub-code-1",
                data=json.dumps(body),
                content_type="application/json",
            )
            resp = public_provider_submission_view(req, "sub-code-1")
            assert resp.status_code == 400, f"{label} expected 400 got {resp.status_code}"


def test_webhook_auto_pause_escapes_html_and_atomic_failure_update():
    captured_envelopes: list = []

    class _CaptureMailer:
        def __init__(self, *args, **kwargs):
            pass

        def send(self):
            captured_envelopes.append(self.envelope())

    evil_endpoint = SimpleNamespace(
        uuid="ep-xss-1",
        name='Bad <img src=x onerror=alert(1)>\r\nBcc: evil@attacker.tld',
        url="https://hooks.example/<script>alert(1)</script>",
        consecutive_failures=10,
        last_status_code=500,
        tenant=SimpleNamespace(name="<b>Evil Brand</b>"),
        created_by=SimpleNamespace(email="owner@brand.example"),
    )

    with (
        override_settings(CHECKIN_HOURS_NOTIFY_EMAILS=[]),
        patch("utils.mailer.Mailer.send", autospec=True, side_effect=lambda self: captured_envelopes.append(self.envelope())),
    ):
        _notify_webhook_auto_paused(evil_endpoint)

    assert len(captured_envelopes) == 1
    env = captured_envelopes[0]
    assert "\r" not in env.subject and "\n" not in env.subject
    assert "<script>" not in env.html
    assert "<img " not in env.html
    assert "<b>Evil Brand</b>" not in env.html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in env.html
    assert "&lt;b&gt;Evil Brand&lt;/b&gt;" in env.html

    # Verify _deliver_once uses atomic SQL update with Case/F("consecutive_failures") + 1
    fake_ep = MagicMock()
    fake_ep.pk = 77
    fake_ep.uuid = "ep-atomic-77"
    fake_ep.name = "Ops Hook"
    fake_ep.url = "https://hooks.example/spark"
    fake_ep.signing_secret = "whsec_test"
    fake_ep.is_active = True
    fake_ep.consecutive_failures = 10
    fake_ep.tenant = SimpleNamespace(uuid="t-uuid", name="Brand")

    fake_delivery = SimpleNamespace(status=WebhookDelivery.STATUS_FAILED, http_status=500)
    with (
        patch("pilot.webhooks.validate_webhook_url", side_effect=ValueError("blocked")),
        patch("pilot.webhooks.WebhookDelivery.objects.create", return_value=fake_delivery),
        patch("pilot.webhooks.WebhookEndpoint.objects") as mock_ep_mgr,
        patch("pilot.webhooks.log_workspace_audit") as mock_audit,
        patch("pilot.webhooks._notify_webhook_auto_paused") as mock_notify,
    ):
        mock_ep_mgr.filter.return_value.update.return_value = 1
        _deliver_once(
            fake_ep,
            event_type="recap.approved",
            data={"ok": True},
            schedule_retries=False,
        )

    assert mock_ep_mgr.filter.return_value.update.call_count == 2
    first_update_kwargs = mock_ep_mgr.filter.return_value.update.call_args_list[0].kwargs
    assert isinstance(first_update_kwargs["consecutive_failures"], Case)
    fake_ep.refresh_from_db.assert_called_once()
    mock_audit.assert_called_once()
    mock_notify.assert_called_once()


# ---------------------------------------------------------------------------
# 7. Full PostgreSQL CI integration tests
# ---------------------------------------------------------------------------


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_pg_buyer_inquiry_isolation_status_and_close_sync():
    staff = _mk_user("pg-inq-staff@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    tenant = Tenant.objects.create(name="PG Inquiry Brand", slug="pg-inq-brand", created_by=staff)
    other_tenant = Tenant.objects.create(name="PG Other Brand", slug="pg-other-brand", created_by=staff)

    brand_client = _mk_user("owner@pg-inq.co", Role.CLIENT_SLUG)
    other_client = _mk_user("other@pg-other.co", Role.CLIENT_SLUG)
    ba_user = _mk_user("ba@pg-inq.co", Role.AMBASSADOR_SLUG)
    provider_user = _mk_user("agency@pg-inq.co", Role.CLIENT_SLUG)

    TenantedUser.objects.create(tenant=tenant, user=brand_client, is_active=True)
    TenantedUser.objects.create(tenant=tenant, user=ba_user, is_active=True)
    TenantedUser.objects.create(tenant=tenant, user=provider_user, is_active=True)
    TenantedUser.objects.create(tenant=other_tenant, user=other_client, is_active=True)

    staff_access = resolve_workspace_access(staff, tenant=tenant)
    agency = create_or_update_provider(
        staff_access, name="External Agency", contact_email="ops@agency.example"
    )
    upsert_workspace_membership(
        staff_access,
        target_user=provider_user,
        workspace_role=WorkspaceMembership.ROLE_PROVIDER_MANAGER,
        provider=agency,
    )
    CloseLink.objects.create(tenant=tenant, close_lead_id="lead_pg_inq", active=True)

    fake_close = MagicMock()
    with (
        patch("pilot.webhooks.dispatch_webhook_event", return_value=0),
        patch("sales_assist.close_client.close_configured", return_value=True),
        patch("sales_assist.close_client.CloseClient", return_value=fake_close),
    ):
        audit_row = record_store_dossier_buyer_inquiry(
            tenant=tenant,
            token="pg-dossier-tok",
            name="Morgan Buyer",
            email="morgan@heb.example",
            store_key="heb:725",
            store_name="H-E-B #725",
            company="H-E-B",
            intent="expansion_doors",
            stores_count="30",
        )

    assert audit_row is not None
    pushed_users = set(
        PushNotification.objects.filter(kind="buyer_inquiry").values_list("user_id", flat=True)
    )
    assert brand_client.id in pushed_users
    assert staff.id in pushed_users
    assert ba_user.id not in pushed_users
    assert provider_user.id not in pushed_users
    fake_close.create_note.assert_called_once()

    # Status updates allowed for brand client & staff, blocked for BA / provider / other tenant
    updated = update_buyer_inquiry_status(
        brand_client, str(audit_row.uuid), "wave_booked", note="Booked Q1 wave"
    )
    assert updated["status"] == "wave_booked"
    assert updated["status_note"] == "Booked Q1 wave"
    for forbidden_actor in (ba_user, provider_user, other_client):
        with pytest.raises(PermissionError):
            update_buyer_inquiry_status(forbidden_actor, str(audit_row.uuid), "won")


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_pg_portfolio_isolation_and_bulk_query_efficiency():
    cache.clear()
    staff = _mk_user("pg-port-staff@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    t1 = Tenant.objects.create(name="Port Brand 1", slug="port-brand-1", created_by=staff)
    t2 = Tenant.objects.create(name="Port Brand 2", slug="port-brand-2", created_by=staff)

    client_user = _mk_user("exec@holding.co", Role.CLIENT_SLUG)
    ba_user = _mk_user("ba@holding.co", Role.AMBASSADOR_SLUG)
    provider_user = _mk_user("agency@holding.co", Role.CLIENT_SLUG)

    for t in (t1, t2):
        TenantedUser.objects.create(tenant=t, user=client_user, is_active=True)
        TenantedUser.objects.create(tenant=t, user=ba_user, is_active=True)
        TenantedUser.objects.create(tenant=t, user=provider_user, is_active=True)
        staff_access = resolve_workspace_access(staff, tenant=t)
        ag = create_or_update_provider(staff_access, name=f"Agency {t.slug}")
        upsert_workspace_membership(
            staff_access,
            target_user=provider_user,
            workspace_role=WorkspaceMembership.ROLE_PROVIDER_MANAGER,
            provider=ag,
        )

    assert accessible_portfolio_tenants(ba_user) == ([], False)
    assert accessible_portfolio_tenants(provider_user) == ([], False)
    allowed, is_staff = accessible_portfolio_tenants(client_user)
    assert is_staff is False
    assert {t.id for t in allowed} == {t1.id, t2.id}

    res = build_multi_brand_portfolio(client_user)
    assert res["can_access_portfolio"] is True
    assert res["brand_count"] == 2


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_pg_ba_catalog_isolation_and_booked_shift_access():
    import asyncio

    staff = _mk_user("pg-cat-staff@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    brand_a = Tenant.objects.create(name="Cat Brand A", slug="cat-brand-a", created_by=staff)
    brand_b = Tenant.objects.create(name="Cat Brand B", slug="cat-brand-b", created_by=staff)

    ba_user = _mk_user("cat-ba@test.example", Role.AMBASSADOR_SLUG)
    TenantedUser.objects.create(tenant=brand_a, user=ba_user, is_active=True)
    amb = Ambassador.objects.create(user=ba_user, created_by=staff)

    Distributor.objects.create(
        tenant=brand_b, name="Secret Dist B", email="secret@distb.example", created_by=staff
    )
    pt_b = ProductType.objects.create(tenant=brand_b, name="Bev B", created_by=staff)
    Product.objects.create(tenant=brand_b, name="SKU B", product_type=pt_b, created_by=staff)
    Retailer.objects.create(tenant=brand_b, name="Store B", created_by=staff)
    RequestType.objects.create(tenant=brand_b, name="Sampling B", created_by=staff)

    req_obj = SimpleNamespace(user=ba_user, META={})
    info = SimpleNamespace(context=SimpleNamespace(request=req_obj))

    # Without a booking on Brand B, BA cannot resolve Brand B on ANY of the 5 services
    for cls in (
        DistributorQueriesService,
        RetailerQueriesService,
        RequestTypeQueriesService,
        ProductTypeQueriesService,
        ProductQueriesService,
    ):
        with pytest.raises(Exception):
            asyncio.run(cls().resolve_tenant_id(info, tenant_id=str(brand_b.id)))

    # Once booked on a shift for Brand B, mobile-shared services (Product/Retailer/ProductType)
    # allow explicit Brand B lookup while Distributor/RequestType remain blocked!
    ev_b = Event.objects.create(
        name="Booked Shift B",
        tenant=brand_b,
        date=timezone.now() + timedelta(days=2),
        created_by=staff,
        updated_by=staff,
    )
    AmbassadorEvent.objects.create(
        ambassador=amb,
        event=ev_b,
        tenant=brand_b,
        is_approved=True,
        created_by=staff,
    )
    assert asyncio.run(
        ProductQueriesService().resolve_tenant_id(info, tenant_id=str(brand_b.id))
    ) == brand_b.id
    with pytest.raises(Exception):
        asyncio.run(
            DistributorQueriesService().resolve_tenant_id(info, tenant_id=str(brand_b.id))
        )


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_pg_provider_submission_atomic_rollback_and_webhook_atomic_increment():
    staff = _mk_user("pg-sub-staff@igniteproductions.co", Role.SPARK_ADMIN_SLUG, is_staff=True)
    tenant = Tenant.objects.create(name="Atomic Brand", slug="atomic-brand", created_by=staff)
    staff_access = resolve_workspace_access(staff, tenant=tenant)
    agency = create_or_update_provider(staff_access, name="Atomic Agency")
    et = EventType.objects.create(name="Sampling", slug="atomic-sampling", tenant=tenant, created_by=staff)
    assign = ProviderAssignment.objects.create(
        tenant=tenant,
        provider=agency,
        scope_type=ProviderAssignment.SCOPE_PROGRAM,
        event_type=et,
        submission_code="PA-ATOMIC1",
    )

    rf = RequestFactory()
    req = rf.post(
        f"/api/public/provider-submit/{assign.submission_code}",
        data=json.dumps(
            {
                "storeName": "Rollback Market #1",
                "city": "Austin",
                "stateCode": "TX",
                "samplesDistributed": 20,
                "productSpend": "15.00",
            }
        ),
        content_type="application/json",
    )
    with patch(
        "pilot.views.BrandCostLine.objects.create",
        side_effect=RuntimeError("simulated DB failure mid-submit"),
    ):
        with pytest.raises(RuntimeError):
            public_provider_submission_view(req, assign.submission_code)
    # Transaction rolled back cleanly -> zero orphaned CanonicalVisit rows!
    assert CanonicalVisit.objects.filter(tenant=tenant).count() == 0

    # Atomic failure increment & auto-pause on WebhookEndpoint
    ep = WebhookEndpoint.objects.create(
        tenant=tenant,
        name="Failing Hook",
        url="https://hooks.example/fail",
        events=["recap.approved"],
        signing_secret="whsec_atomic",
        is_active=True,
        consecutive_failures=AUTO_PAUSE_FAILURE_THRESHOLD - 1,
        created_by=staff,
    )
    with (
        patch("pilot.webhooks.validate_webhook_url", side_effect=ValueError("blocked")),
        patch("pilot.webhooks._notify_webhook_auto_paused") as mock_notify,
    ):
        _deliver_once(ep, event_type="recap.approved", data={"k": 1}, schedule_retries=False)
    ep.refresh_from_db()
    assert ep.consecutive_failures == AUTO_PAUSE_FAILURE_THRESHOLD
    assert ep.is_active is False
    mock_notify.assert_called_once()
