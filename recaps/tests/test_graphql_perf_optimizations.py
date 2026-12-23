"""Regression tests for GraphQL backend performance optimizations.

Fast unit + SQL-compilation tests run locally on SQLite via ``--noconftest``;
``@pytest.mark.django_db(transaction=True)`` tests run on the PostgreSQL CI shards.
"""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from events.distributor_scope import user_distributor_ids
from events.missing_recaps_gate import missing_recaps_disabled_for_tenant_id
from events.models import (
    Event,
    EventStatus,
    EventType,
    Request,
    RequestStatus,
    RequestType,
)
from events.queries import RequestQueriesService
from events.types import Event as EventGql
from events.types import Request as RequestGql
from events.types import _market_sync_ready
from pilot.workspaces import list_user_workspace_contexts
from recaps.filed import events_missing_filed_recap, missing_recap_events_queryset
from recaps.models import CustomRecap, CustomRecapTemplate, Recap
from recaps.queries import (
    CustomRecapQueriesService,
    _selection_might_request_node_field,
)
from recaps.recap_types import with_recap_type
from recaps.types import (
    CustomRecap as CustomRecapGql,
    _batch_load_co_activations,
    _fk_chain_loaded,
)
from tenants.models import Role, Tenant, TenantedUser
from tenants.tests.base import ensure_role
from tenants.schema import _scoped_tenants_queryset, _selection_requests_any_field
from utils.graphql.mixins import SparkGraphQLMixin
from utils.graphql.relay import connection_from_queryset_async


def _compile(qs) -> str:
    sql, _params = qs.query.get_compiler("default").as_sql()
    return sql


# ---------------------------------------------------------------------------
# Fast unit & SQL-compilation tests (no DB tables required)
# ---------------------------------------------------------------------------


def test_selection_requests_any_field_is_failsafe():
    sel_id = SimpleNamespace(name="id", selections=[])
    sel_programs = SimpleNamespace(name="checkinPrograms", selections=[])
    info_without = SimpleNamespace(
        selected_fields=[
            SimpleNamespace(name="edges", selections=[SimpleNamespace(name="node", selections=[sel_id])])
        ]
    )
    info_with = SimpleNamespace(
        selected_fields=[
            SimpleNamespace(name="edges", selections=[SimpleNamespace(name="node", selections=[sel_programs])])
        ]
    )

    class FragmentSpread:
        pass

    info_fragment = SimpleNamespace(selected_fields=[FragmentSpread()])
    target = frozenset({"checkinPrograms", "checkinEventTypeNames"})

    assert _selection_requests_any_field(cast(Any, info_without), target) is False
    assert _selection_requests_any_field(cast(Any, info_with), target) is True
    assert _selection_requests_any_field(cast(Any, info_fragment), target) is True
    assert _selection_requests_any_field(None, target) is True


def test_selection_might_request_node_field_is_failsafe():
    info_without = SimpleNamespace(
        selected_fields=[SimpleNamespace(name="name", selections=[])]
    )
    info_with = SimpleNamespace(
        selected_fields=[SimpleNamespace(name="recapType", selections=[])]
    )

    class FragmentSpread:
        pass

    info_fragment = SimpleNamespace(selected_fields=[FragmentSpread()])

    assert _selection_might_request_node_field(cast(Any, info_without), "recapType") is False
    assert _selection_might_request_node_field(cast(Any, info_with), "recapType") is True
    assert _selection_might_request_node_field(cast(Any, info_fragment), "recapType") is True
    assert _selection_might_request_node_field(None, "recapType") is True


def test_scoped_tenants_queryset_sql_distinct_and_joins():
    User = get_user_model()
    req = SimpleNamespace()
    user = User(pk=1, uuid="00000000-0000-0000-0000-000000000001")
    info_no_programs = SimpleNamespace(
        selected_fields=[SimpleNamespace(name="name", selections=[])]
    )
    info_with_programs = SimpleNamespace(
        selected_fields=[SimpleNamespace(name="checkinPrograms", selections=[])]
    )

    with patch(
        "tenants.schema.resolve_request_user_access",
        new=AsyncMock(return_value=("spark-admin", True, False, "ops@igniteproductions.co")),
    ) as mock_access:
        qs = asyncio.run(
            _scoped_tenants_queryset(user, request=req, info=cast(Any, info_no_programs))
        )
        assert mock_access.call_args.kwargs["request"] is req
        assert qs.query.distinct is False
        assert "checkin_event_types" not in cast(Any, qs)._prefetch_related_lookups
        sql = _compile(qs)
        assert "default_external_rmm_id" in sql
        assert "DISTINCT" not in sql

        qs_programs = asyncio.run(
            _scoped_tenants_queryset(user, request=req, info=cast(Any, info_with_programs))
        )
        assert "checkin_event_types" in cast(Any, qs_programs)._prefetch_related_lookups

        qs_other_user = asyncio.run(
            _scoped_tenants_queryset(
                user,
                user_uuid=cast(Any, "00000000-0000-0000-0000-000000000002"),
                request=req,
                info=cast(Any, info_no_programs),
            )
        )
        assert qs_other_user.query.distinct is True

    with patch(
        "tenants.schema.resolve_request_user_access",
        new=AsyncMock(return_value=("client", False, False, "client@brand.com")),
    ):
        qs_client = asyncio.run(
            _scoped_tenants_queryset(user, request=req, info=cast(Any, info_no_programs))
        )
        assert qs_client.query.distinct is True
        assert "DISTINCT" in _compile(qs_client)


def test_request_list_queryset_folds_timezone_and_openshift_prefetches():
    svc = RequestQueriesService()
    svc.list_mode = True
    qs = svc.get_filtered_queryset(tenant_id=1).order_by("-date")
    sql = _compile(qs)
    assert "events_request" in sql
    lookups = [
        p if isinstance(p, str) else p.prefetch_to
        for p in cast(Any, qs)._prefetch_related_lookups
    ]
    assert "event_set" in lookups
    assert "event_set__timezone" not in lookups
    assert "event_set__open_shifts" in lookups
    assert "event_set__open_shifts__released_by" not in lookups
    assert "event_set__open_shifts__claimed_by" not in lookups


def test_missing_recap_events_queryset_compiles_without_group_by_or_select_exists():
    base_ev = Event.objects.filter(tenant_id=1)
    missing_qs = events_missing_filed_recap(base_ev)
    missing_sql = _compile(missing_qs)
    select_clause = missing_sql.split(" FROM ", 1)[0]
    assert "_has_filed_legacy" not in select_clause
    assert "_has_filed_custom" not in select_clause
    assert "_sibling_has_filed" not in select_clause
    assert "NOT (EXISTS" in missing_sql or "NOT EXISTS" in missing_sql

    due_qs = missing_recap_events_queryset(tenant_id=1)
    due_sql = _compile(due_qs)
    # Outer query must not LEFT OUTER JOIN attendance or GROUP BY events_event.id;
    # only the scalar correlated Subquery aggregates attendance for one event.
    assert 'LEFT OUTER JOIN "ambassadors_attendance"' not in due_sql
    assert 'GROUP BY "events_event"."id"' not in due_sql
    assert "last_punch" in due_qs.query.annotation_select


def test_custom_recap_count_queryset_drops_recap_type_joins():
    svc = CustomRecapQueriesService()
    base_qs = svc.get_ordered_queryset(tenant_id=1)
    full_qs = with_recap_type(base_qs)
    count_qs = base_qs.select_related(None).prefetch_related(None)

    full_sql = _compile(full_qs)
    count_sql = _compile(count_qs)
    assert "CASE WHEN" in full_sql
    assert "CASE WHEN" not in count_sql
    assert "LEFT OUTER JOIN" not in count_sql


def test_user_distributor_ids_honors_is_admin_hint():
    user = SimpleNamespace(pk=42, is_authenticated=True)
    with patch("events.distributor_scope._is_ignite_admin") as mock_admin:
        assert user_distributor_ids(user, 1, is_admin=True) is None
        mock_admin.assert_not_called()

    fake_qs = MagicMock()
    fake_qs.filter.return_value = fake_qs
    fake_qs.values_list.return_value = [7, 3, 7]
    with (
        patch("events.distributor_scope._is_ignite_admin") as mock_admin,
        patch("events.models.UserDistributor.objects.filter", return_value=fake_qs),
    ):
        assert user_distributor_ids(user, 1, is_admin=False) == [3, 7]
        mock_admin.assert_not_called()


def test_missing_recaps_gate_short_circuits_when_empty():
    with (
        patch("events.missing_recaps_gate.MISSING_RECAPS_DISABLED_SLUGS", frozenset()),
        patch("tenants.models.Tenant.objects.filter") as mock_filter,
    ):
        assert missing_recaps_disabled_for_tenant_id(99) is False
        mock_filter.assert_not_called()


def test_market_sync_ready_and_request_fast_paths():
    state_obj = SimpleNamespace(code="CA")
    loc_obj = SimpleNamespace(
        name="San Diego",
        _state=SimpleNamespace(fields_cache={"state": state_obj}),
    )
    req_loaded = SimpleNamespace(
        address="123 Main St, San Diego, CA 92101",
        location=loc_obj,
        state=state_obj,
        _state=SimpleNamespace(fields_cache={"location": loc_obj, "state": state_obj}),
    )
    req_unloaded = SimpleNamespace(
        address="123 Main St, San Diego, CA 92101",
        _state=SimpleNamespace(fields_cache={}),
    )
    assert _market_sync_ready(req_loaded) is True
    assert _market_sync_ready(req_unloaded) is False

    with patch("events.types.sync_to_async") as mock_sta:
        assert asyncio.run(cast(Any, RequestGql.market)(req_loaded)) == "San Diego, CA"
        assert asyncio.run(cast(Any, RequestGql.market_state_code)(req_loaded)) == "CA"
        mock_sta.assert_not_called()


def test_open_shifts_memoized_and_skip_thread_hop_when_prefetched():
    rel_user = SimpleNamespace(first_name="Alex", last_name="R", email="alex@ex.com")
    os_row = SimpleNamespace(
        uuid=uuid4(),
        released_by_id=1,
        released_by=rel_user,
        claimed_by_id=None,
        claimed_by=None,
        claimed_at=None,
        created_at=datetime.datetime(2026, 5, 1, 12, 0, tzinfo=datetime.timezone.utc),
        _state=SimpleNamespace(fields_cache={"released_by": rel_user}),
    )
    ev = SimpleNamespace(
        uuid=uuid4(),
        name="Demo",
        _prefetched_objects_cache={"open_shifts": [os_row]},
    )
    req_obj = SimpleNamespace(_prefetched_objects_cache={"event_set": [ev]})

    assert RequestGql._open_shifts_prefetched(req_obj) is True
    with patch("events.types.sync_to_async") as mock_sta:
        open_cnt = asyncio.run(cast(Any, RequestGql.open_shifts_open)(req_obj))
        total_cnt = asyncio.run(cast(Any, RequestGql.open_shifts_total)(req_obj))
        tooltip = asyncio.run(cast(Any, RequestGql.open_shifts_tooltip)(req_obj, None))
        rows = asyncio.run(cast(Any, RequestGql.open_shifts)(req_obj, None))
        mock_sta.assert_not_called()

    assert open_cnt == 1
    assert total_cnt == 1
    # No request behind the call, so not staff: the short name.
    assert "Alex R. dropped" in tooltip
    assert len(rows) == 1
    assert hasattr(req_obj, "_cached_open_shift_rows")


def test_event_recaps_filed_count_skips_thread_hop_when_prefetched():
    ev = SimpleNamespace(
        _prefetched_objects_cache={"recaps": [], "custom_recap": []},
    )
    with patch("events.types.sync_to_async") as mock_sta:
        assert asyncio.run(cast(Any, EventGql.recaps_filed_count)(ev)) == 0
        mock_sta.assert_not_called()


def test_custom_recap_fk_chain_loaded_and_sync_fast_path():
    req_row = SimpleNamespace(
        retailer_address="1 Req St",
        address="2 Req St",
        retailer_name="Req Store",
        retailer=None,
        date=datetime.datetime(2026, 5, 2, tzinfo=datetime.timezone.utc),
        start_time=None,
        _state=SimpleNamespace(fields_cache={"retailer": None}),
    )
    st_row = SimpleNamespace(name="California")
    loc_row = SimpleNamespace(
        name="San Diego",
        state=st_row,
        _state=SimpleNamespace(fields_cache={"state": st_row}),
    )
    ev_row = SimpleNamespace(
        date=datetime.datetime(2026, 5, 3, tzinfo=datetime.timezone.utc),
        start_time=None,
        address="99 Venue Blvd",
        retailer=None,
        location=loc_row,
        state=st_row,
        request=req_row,
        _state=SimpleNamespace(
            fields_cache={
                "retailer": None,
                "location": loc_row,
                "state": st_row,
                "request": req_row,
            }
        ),
    )
    cr = SimpleNamespace(
        event_id=10,
        event=ev_row,
        _state=SimpleNamespace(fields_cache={"event": ev_row}),
    )
    assert _fk_chain_loaded(cr, "event", "retailer") is True
    assert _fk_chain_loaded(cr, "event", "request", "retailer") is True
    assert _fk_chain_loaded(cr, "event", "location", "state") is True

    # The brand's store names are read once per request, before the rows.
    info = SimpleNamespace(context=SimpleNamespace(request=SimpleNamespace()))
    cr.tenant_id = 7
    with (
        patch("recaps.types.sync_to_async") as mock_sta,
        patch("recaps.types._load_store_names", AsyncMock(return_value=[{}])),
    ):
        assert asyncio.run(cast(Any, CustomRecapGql.event_date)(cr)) == ev_row.date.isoformat()
        assert asyncio.run(cast(Any, CustomRecapGql.event_address)(cr)) == "99 Venue Blvd"
        assert asyncio.run(cast(Any, CustomRecapGql.event_retailer)(cr, info)) == "Req Store"
        assert asyncio.run(cast(Any, CustomRecapGql.event_state)(cr)) == "California"
        mock_sta.assert_not_called()


def test_get_tenant_without_membership_caches_per_request():
    mixin = SparkGraphQLMixin()
    req = SimpleNamespace()
    fake_tenant = SimpleNamespace(id=7, uuid="00000000-0000-0000-0000-000000000007")
    with patch("utils.graphql.mixins.Tenant.objects.get", return_value=fake_tenant) as mock_get:
        t1 = asyncio.run(mixin._get_tenant_without_membership(tenant_id=7, request=req))
        t2 = asyncio.run(mixin._get_tenant_without_membership(tenant_id=7, request=req))
        assert t1 is fake_tenant and t2 is fake_tenant
        assert mock_get.call_count == 1


def test_connection_from_queryset_async_uses_count_queryset():
    main_qs = MagicMock()
    main_qs.__getitem__.return_value = ["row-1", "row-2"]
    count_qs = MagicMock()
    count_qs.count.return_value = 2

    conn = asyncio.run(
        connection_from_queryset_async(main_qs, first=10, count_queryset=count_qs)
    )
    assert conn.total_count == 2
    assert len(conn.edges) == 2
    count_qs.count.assert_called_once()
    main_qs.count.assert_not_called()


# ---------------------------------------------------------------------------
# PostgreSQL-compatible Django DB tests (run on 10-shard CI)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_tenants_default_external_rmm_no_n_plus_one():
    User = get_user_model()
    admin_role = ensure_role("Spark Admin", slug=Role.SPARK_ADMIN_SLUG)
    client_role = ensure_role("Client", slug=Role.CLIENT_SLUG)
    admin = cast(Any, User.objects).create_user(
        email="ops@igniteproductions.co",
        username="ops_perf",
        password="pw",
        role=admin_role,
        is_staff=True,
    )
    client = cast(Any, User.objects).create_user(
        email="brand@example.com",
        username="brand_perf",
        password="pw",
        role=client_role,
    )
    rmms = [
        cast(Any, User.objects).create_user(
            email=f"rmm{i}@example.com",
            username=f"rmm_perf_{i}",
            password="pw",
            role=admin_role,
        )
        for i in range(4)
    ]
    tenants = [
        Tenant.objects.create(
            name=f"Perf Brand {i}",
            slug=f"perf-brand-{i}",
            default_external_rmm=rmms[i],
            created_by=admin,
        )
        for i in range(4)
    ]
    TenantedUser.objects.create(user=client, tenant=tenants[0], is_active=True)

    info_no_programs = SimpleNamespace(
        selected_fields=[SimpleNamespace(name="defaultExternalRmm", selections=[])]
    )
    req = SimpleNamespace()
    with CaptureQueriesContext(connection) as ctx:
        qs = asyncio.run(
            _scoped_tenants_queryset(admin, request=req, info=cast(Any, info_no_programs))
        )
        rows = list(qs)
        rmm_emails = [t.default_external_rmm.email for t in rows if cast(Any, t).default_external_rmm_id]
    assert len(rmm_emails) >= 4
    # Bounded: User access (+ optional UserStatus) + 1 SELECT tenants (with default_external_rmm JOIN)
    assert len(ctx) <= 3

    client_qs = asyncio.run(
        _scoped_tenants_queryset(client, request=SimpleNamespace(), info=cast(Any, info_no_programs))
    )
    assert [t.id for t in client_qs] == [tenants[0].id]


@pytest.mark.django_db(transaction=True)
def test_my_workspace_contexts_query_bounds_and_semantics():
    from pilot.models import UserActiveWorkspaceContext, WorkspaceMembership

    User = get_user_model()
    client_role = ensure_role("Client", slug=Role.CLIENT_SLUG)
    admin_role = ensure_role("Spark Admin", slug=Role.SPARK_ADMIN_SLUG)
    member = cast(Any, User.objects).create_user(
        email="member@brand.test",
        username="member_ws_perf",
        password="pw",
        role=client_role,
    )
    staff = cast(Any, User.objects).create_user(
        email="staff@igniteproductions.co",
        username="staff_ws_perf",
        password="pw",
        role=admin_role,
        is_staff=True,
    )
    t_active = Tenant.objects.create(name="Active Co", slug="active-co-ws", created_by=staff)
    t_revoked = Tenant.objects.create(name="Revoked Co", slug="revoked-co-ws", created_by=staff)
    t_legacy = Tenant.objects.create(name="Legacy Co", slug="legacy-co-ws", created_by=staff)
    t_arch = Tenant.objects.create(name="[ARCHIVED] Old Co", slug="old-co-ws", created_by=staff)

    WorkspaceMembership.objects.create(
        tenant=t_active,
        user=member,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        status=WorkspaceMembership.STATUS_ACTIVE,
        membership_scope="brand",
    )
    WorkspaceMembership.objects.create(
        tenant=t_revoked,
        user=member,
        workspace_role=WorkspaceMembership.ROLE_BRAND_REVIEWER,
        status=WorkspaceMembership.STATUS_REVOKED,
        membership_scope="brand",
    )
    TenantedUser.objects.create(user=member, tenant=t_revoked, is_active=True)
    TenantedUser.objects.create(user=member, tenant=t_legacy, is_active=True)
    UserActiveWorkspaceContext.objects.create(user=staff, tenant=t_active)

    with CaptureQueriesContext(connection) as member_ctx:
        member_items = list_user_workspace_contexts(member, is_staff=False)
    assert {i["tenant_slug"] for i in member_items} == {"active-co-ws", "legacy-co-ws"}
    # 1 active context + 1 combined membership query + 1 legacy TenantedUser query
    assert len(member_ctx) == 3

    with CaptureQueriesContext(connection) as staff_ctx:
        staff_items = list_user_workspace_contexts(staff, is_staff=True)
    staff_slugs = {i["tenant_slug"] for i in staff_items}
    assert "active-co-ws" in staff_slugs
    assert "old-co-ws" not in staff_slugs
    # 1 active context + 1 active memberships + 1 Tenant.active() (no fallback query!)
    assert len(staff_ctx) == 3

    UserActiveWorkspaceContext.objects.filter(user=staff).update(tenant=t_arch)
    staff_arch_items = list_user_workspace_contexts(staff, is_staff=True)
    assert "old-co-ws" in {i["tenant_slug"] for i in staff_arch_items}


@pytest.mark.django_db(transaction=True)
def test_missing_recap_events_queryset_semantics_and_last_punch():
    from ambassadors.models import Ambassador, Attendance, Source

    User = get_user_model()
    ba_role = ensure_role("Ambassador", slug=Role.AMBASSADOR_SLUG)
    user = cast(Any, User.objects).create_user(
        email="ba@miss.test", username="ba_miss_perf", password="pw", role=ba_role
    )
    tenant = Tenant.objects.create(
        name="Miss Brand", slug="miss-brand-perf", created_by=user
    )
    ev_type = EventType.objects.create(
        tenant=tenant, name="Retail Demo", created_by=user
    )
    ev_status = EventStatus.objects.create(
        tenant=tenant, name="Scheduled", slug="scheduled", created_by=user
    )
    req_type = RequestType.objects.create(
        tenant=tenant, name="Demo", created_by=user
    )
    req_status = RequestStatus.objects.create(
        tenant=tenant, name="Approved", slug="approved", created_by=user
    )
    amb = Ambassador.objects.create(user=user, created_by=user)
    clock_in, _ = Source.objects.get_or_create(name="clock_in")
    now = timezone.now()

    req_shared = Request.objects.create(
        tenant=tenant,
        request_type=req_type,
        name="Shared Req",
        status=req_status,
        address="1 St, CA",
        created_by=user,
    )
    ev_due = Event.objects.create(
        tenant=tenant,
        event_type=ev_type,
        status=ev_status,
        name="Due Event",
        address="1 St",
        start_time=now - datetime.timedelta(days=2, hours=4),
        end_time=now - datetime.timedelta(days=2),
        created_by=user,
    )
    ev_twin_empty = Event.objects.create(
        tenant=tenant,
        request=req_shared,
        event_type=ev_type,
        status=ev_status,
        name="Empty Twin",
        address="1 St",
        start_time=now - datetime.timedelta(days=2, hours=4),
        end_time=now - datetime.timedelta(days=2),
        created_by=user,
    )
    ev_twin_filed = Event.objects.create(
        tenant=tenant,
        request=req_shared,
        event_type=ev_type,
        status=ev_status,
        name="Filed Twin",
        address="1 St",
        start_time=now - datetime.timedelta(days=2, hours=4),
        end_time=now - datetime.timedelta(days=2),
        created_by=user,
    )
    Recap.objects.create(
        name="Filed Recap",
        event=ev_twin_filed,
        ambassador=amb,
        submited_at=now - datetime.timedelta(days=1),
        created_by=user,
    )
    punch_old = now - datetime.timedelta(hours=8)
    ev_walkin_due = Event.objects.create(
        tenant=tenant,
        event_type=ev_type,
        status=ev_status,
        name="Walkin Due",
        address="2 St",
        start_time=now - datetime.timedelta(hours=10),
        end_time=None,
        created_by=user,
    )
    Attendance.objects.create(
        event=ev_walkin_due, ambassador=amb, source=clock_in, clock_time=punch_old
    )
    ev_walkin_active = Event.objects.create(
        tenant=tenant,
        event_type=ev_type,
        status=ev_status,
        name="Walkin Active",
        address="3 St",
        start_time=now - datetime.timedelta(hours=2),
        end_time=None,
        created_by=user,
    )
    Attendance.objects.create(
        event=ev_walkin_active,
        ambassador=amb,
        source=clock_in,
        clock_time=now - datetime.timedelta(hours=1),
    )

    due_rows = {
        row.id: row
        for row in missing_recap_events_queryset(now=now, tenant_id=tenant.id)
    }
    assert ev_due.id in due_rows
    assert ev_walkin_due.id in due_rows
    assert ev_twin_empty.id not in due_rows
    assert ev_twin_filed.id not in due_rows
    assert ev_walkin_active.id not in due_rows
    assert due_rows[ev_walkin_due.id].last_punch == punch_old


@pytest.mark.django_db(transaction=True)
def test_co_activation_batch_loader_single_query():
    User = get_user_model()
    admin_role = ensure_role("Spark Admin", slug=Role.SPARK_ADMIN_SLUG)
    user = cast(Any, User.objects).create_user(
        email="co@test.co", username="co_perf_user", password="pw", role=admin_role
    )
    t_host = Tenant.objects.create(
        name="Host Brand", slug="host-brand-co", created_by=user
    )
    t_sib_a = Tenant.objects.create(
        name="Sib A", slug="sib-a-co", created_by=user
    )
    t_sib_b = Tenant.objects.create(
        name="Sib B", slug="sib-b-co", created_by=user
    )

    et_host = EventType.objects.create(tenant=t_host, name="Retail", created_by=user)
    et_a = EventType.objects.create(tenant=t_sib_a, name="Retail", created_by=user)
    et_b = EventType.objects.create(tenant=t_sib_b, name="Retail", created_by=user)
    tpl_host = CustomRecapTemplate.objects.create(
        tenant=t_host, name="T Host", event_type=et_host, created_by=user
    )
    tpl_a = CustomRecapTemplate.objects.create(
        tenant=t_sib_a, name="T A", event_type=et_a, created_by=user
    )
    tpl_b = CustomRecapTemplate.objects.create(
        tenant=t_sib_b, name="T B", event_type=et_b, created_by=user
    )
    ev_h = Event.objects.create(tenant=t_host, name="EH", address="1 St", created_by=user)
    ev_a = Event.objects.create(tenant=t_sib_a, name="EA", address="1 St", created_by=user)
    ev_b = Event.objects.create(tenant=t_sib_b, name="EB", address="1 St", created_by=user)

    k1, k2 = uuid4(), uuid4()
    r_h1 = CustomRecap.objects.create(
        name="H1", tenant=t_host, event=ev_h, custom_recap_template=tpl_host,
        co_activation_key=k1, created_by=user,
    )
    CustomRecap.objects.create(
        name="A1", tenant=t_sib_a, event=ev_a, custom_recap_template=tpl_a,
        co_activation_key=k1, co_activation_parent=r_h1, created_by=user,
    )
    r_h2 = CustomRecap.objects.create(
        name="H2", tenant=t_host, event=ev_h, custom_recap_template=tpl_host,
        co_activation_key=k2, created_by=user,
    )
    CustomRecap.objects.create(
        name="B2", tenant=t_sib_b, event=ev_b, custom_recap_template=tpl_b,
        co_activation_key=k2, co_activation_parent=r_h2, created_by=user,
    )

    with CaptureQueriesContext(connection) as ctx:
        # async_to_sync keeps thread-sensitive work on this thread, so the query
        # runs on the connection being captured (asyncio.run uses another one).
        results = async_to_sync(_batch_load_co_activations)(
            [(str(k1), r_h1.id, True), (str(k2), r_h2.id, True)]
        )
    assert len(ctx) == 1
    assert cast(Any, results[0]).brand_names == ["Sib A"]
    assert cast(Any, results[1]).brand_names == ["Sib B"]
