"""Wave 16 Track B1 verification tests:
1. Cross-tenant ops triage oldest outstanding item age & `oldestItem` target
   (`utils/ops_triage_views.py`)
2. Visible photo count parity (`Recap.recapPhotosCount` &
   `CustomRecap.customRecapPhotosCount`) with zero N+1 correlated scalar
   subqueries (`recaps/queries.py`, `recaps/types.py`)
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.conf import settings
from django.http import HttpRequest
from django.test import Client as DjangoClient
from django.utils import timezone
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent, FileType
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events.models import EventType, Request, RequestStatus, RequestType
from recaps import models as recap_models
from recaps import queries as recap_queries
from recaps import types as recap_types
from receipts.models import ConsumerReceipt
from utils import ops_triage_views

_IS_SQLITE = settings.DATABASES["default"]["ENGINE"].endswith("sqlite3")


def _make_info(user, request: HttpRequest | None = None):
    req = request if request is not None else HttpRequest()
    req.user = user
    return SimpleNamespace(context=SimpleNamespace(request=req), selected_fields=[])


# ---------------------------------------------------------------------------
# 1. Fast local unit & SQL-compilation tests (SQLite-safe, zero Postgres dep)
# ---------------------------------------------------------------------------


def test_ops_triage_queries_compile_cleanly_with_min_oldest():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=dt_timezone.utc)
    querysets = ops_triage_views._build_triage_querysets(
        cutoff72=now - timedelta(hours=72),
        cutoff24=now - timedelta(hours=24),
    )
    assert len(querysets) == 5

    compiled_sql: list[str] = []
    for qs in querysets:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert sql
        assert "MIN(" in sql.upper()
        compiled_sql.append(sql.upper())

    # Legacy & custom recaps coalesce submitted_at with created_at.
    assert "COALESCE(" in compiled_sql[1]
    assert "COALESCE(" in compiled_sql[2]


def test_format_age_label_buckets_and_clamping():
    assert ops_triage_views.format_age_label(None) == ""
    assert ops_triage_views.format_age_label(-3.5) == "<1m"
    assert ops_triage_views.format_age_label(0.0) == "<1m"
    assert ops_triage_views.format_age_label(0.01) == "<1m"
    assert ops_triage_views.format_age_label(1 / 60) == "1m"
    assert ops_triage_views.format_age_label(0.75) == "45m"
    assert ops_triage_views.format_age_label(1.0) == "1h"
    assert ops_triage_views.format_age_label(18.4) == "18h"
    assert ops_triage_views.format_age_label(24.0) == "1d"
    assert ops_triage_views.format_age_label(120.5) == "5d"


def test_pick_oldest_pending_tie_breaking_and_target_paths():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=dt_timezone.utc)

    # Empty queues -> nulls & empty label
    empty_fields, empty_dt, empty_overdue = ops_triage_views._pick_oldest_pending(
        {}, now=now
    )
    assert empty_fields == {
        "oldestPendingAt": None,
        "oldestPendingHours": None,
        "oldestPendingAgeLabel": "",
        "oldestPendingKind": None,
        "oldestPendingTargetPath": None,
    }
    assert empty_dt is None
    assert empty_overdue is False

    # Strictly older receipt (6d) beats newer approval (4d)
    receipt_ts = now - timedelta(days=6)
    approval_ts = now - timedelta(days=4)
    fields, dt_out, overdue = ops_triage_views._pick_oldest_pending(
        {"approval": approval_ts, "receipt": receipt_ts},
        now=now,
    )
    assert fields["oldestPendingKind"] == "receipt"
    assert fields["oldestPendingTargetPath"] == "/receipts"
    assert fields["oldestPendingHours"] == 144.0
    assert fields["oldestPendingAgeLabel"] == "6d"
    assert fields["oldestPendingAt"] == receipt_ts.isoformat()
    assert dt_out == receipt_ts
    assert overdue is False

    # Exact timestamp tie at 30h: recap is overdue (>24h), approval is not (>72h) -> recap wins
    tie_30h = now - timedelta(hours=30)
    fields_30h, _, overdue_30h = ops_triage_views._pick_oldest_pending(
        {"approval": tie_30h, "recap": tie_30h, "walkup": tie_30h, "receipt": tie_30h},
        now=now,
    )
    assert fields_30h["oldestPendingKind"] == "recap"
    assert fields_30h["oldestPendingTargetPath"] == "/recaps/list?status=pending"
    assert fields_30h["oldestPendingHours"] == 30.0
    assert fields_30h["oldestPendingAgeLabel"] == "1d"
    assert overdue_30h is True

    # Exact timestamp tie at 80h: both approval (>72h) and recap (>24h) are overdue -> approval wins
    tie_80h = now - timedelta(hours=80)
    fields_80h, _, overdue_80h = ops_triage_views._pick_oldest_pending(
        {"approval": tie_80h, "recap": tie_80h, "walkup": tie_80h},
        now=now,
    )
    assert fields_80h["oldestPendingKind"] == "approval"
    assert fields_80h["oldestPendingTargetPath"] == "/approvals"
    assert fields_80h["oldestPendingHours"] == 80.0
    assert fields_80h["oldestPendingAgeLabel"] == "3d"
    assert overdue_80h is True

    # Walkup at 45 minutes -> "45m" and "/walkups"
    walkup_ts = now - timedelta(minutes=45)
    fields_walkup, _, _ = ops_triage_views._pick_oldest_pending(
        {"walkup": walkup_ts, "receipt": now - timedelta(minutes=20)},
        now=now,
    )
    assert fields_walkup["oldestPendingKind"] == "walkup"
    assert fields_walkup["oldestPendingTargetPath"] == "/walkups"
    assert fields_walkup["oldestPendingAgeLabel"] == "45m"
    assert fields_walkup["oldestPendingHours"] == 0.8


def test_get_cross_tenant_ops_triage_emits_brand_oldest_and_global_oldest_item():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=dt_timezone.utc)
    alpha_uuid = uuid.uuid4()
    beta_uuid = uuid.uuid4()

    alpha_tenant = SimpleNamespace(
        pk=101,
        id=101,
        uuid=alpha_uuid,
        name="Alpha Beverage",
        slug="alpha-beverage",
        request_url_name="alpha",
        image=None,
        checkin_code="ALPHA1",
    )
    beta_tenant = SimpleNamespace(
        pk=202,
        id=202,
        uuid=beta_uuid,
        name="Beta Snacks",
        slug="beta-snacks",
        request_url_name="beta",
        image=None,
        checkin_code="BETA2",
    )

    approval_ts = now - timedelta(hours=80)  # 3d (Alpha — higher urgency)
    legacy_recap_ts = now - timedelta(hours=30)
    custom_recap_ts = now - timedelta(hours=50)
    walkup_ts = now - timedelta(hours=120)  # 5d (Beta — strictly oldest overall!)
    receipt_ts = now - timedelta(hours=10)

    fake_querysets = (
        [{"tenant_id": 101, "pending": 1, "overdue": 1, "oldest": approval_ts}],
        [{"event__tenant_id": 101, "pending": 1, "overdue": 1, "oldest": legacy_recap_ts}],
        [{"event__tenant_id": 101, "pending": 1, "overdue": 1, "oldest": custom_recap_ts}],
        [{"tenant_id": 202, "pending": 1, "oldest": walkup_ts}],
        [{"tenant_id": 202, "pending": 1, "awaiting_payout": 0, "oldest": receipt_ts}],
    )

    tenant_qs = MagicMock()
    tenant_qs.exclude.return_value.only.return_value = [alpha_tenant, beta_tenant]

    with (
        patch.object(ops_triage_views, "_build_triage_querysets", return_value=fake_querysets),
        patch.object(ops_triage_views.Tenant.objects, "filter", return_value=tenant_qs),
        patch.object(ops_triage_views, "_tenant_image_url", return_value="https://cdn.example/logo.png"),
    ):
        payload = ops_triage_views.get_cross_tenant_ops_triage(now=now, limit=25)

    assert payload["ok"] is True
    assert len(payload["brands"]) == 2
    # Alpha has higher urgencyScore (overdue approval + overdue recaps) so ranks first.
    alpha, beta = payload["brands"]
    assert alpha["name"] == "Alpha Beverage"
    assert alpha["oldestPendingAt"] == approval_ts.isoformat()
    assert alpha["oldestPendingHours"] == 80.0
    assert alpha["oldestPendingAgeLabel"] == "3d"
    assert alpha["oldestPendingKind"] == "approval"
    assert alpha["oldestPendingTargetPath"] == "/approvals"

    assert beta["name"] == "Beta Snacks"
    assert beta["oldestPendingAt"] == walkup_ts.isoformat()
    assert beta["oldestPendingHours"] == 120.0
    assert beta["oldestPendingAgeLabel"] == "5d"
    assert beta["oldestPendingKind"] == "walkup"
    assert beta["oldestPendingTargetPath"] == "/walkups"

    # Global oldestItem picks Beta's 5d-old walkup across all returned brands.
    oldest = payload["oldestItem"]
    assert oldest == {
        "tenantUuid": str(beta_uuid),
        "tenantId": to_base64("TenantType", 202),
        "tenantName": "Beta Snacks",
        "tenantSlug": "beta-snacks",
        "requestUrlName": "beta",
        "logo": "https://cdn.example/logo.png",
        "checkinCode": "BETA2",
        "oldestPendingAt": walkup_ts.isoformat(),
        "oldestPendingHours": 120.0,
        "oldestPendingAgeLabel": "5d",
        "oldestPendingKind": "walkup",
        "targetPath": "/walkups",
    }

    # Verify limit=1 scopes oldestItem to returned brands.
    with (
        patch.object(ops_triage_views, "_build_triage_querysets", return_value=fake_querysets),
        patch.object(ops_triage_views.Tenant.objects, "filter", return_value=tenant_qs),
        patch.object(ops_triage_views, "_tenant_image_url", return_value=None),
    ):
        limited = ops_triage_views.get_cross_tenant_ops_triage(now=now, limit=1)
    assert len(limited["brands"]) == 1
    assert limited["oldestItem"]["tenantName"] == "Alpha Beverage"
    assert limited["oldestItem"]["targetPath"] == "/approvals"

    # All clear -> oldestItem is None.
    with patch.object(
        ops_triage_views, "_build_triage_querysets", return_value=([], [], [], [], [])
    ):
        clear = ops_triage_views.get_cross_tenant_ops_triage(now=now, limit=25)
    assert clear["brands"] == []
    assert clear["oldestItem"] is None
    assert clear["totals"]["totalActionable"] == 0


def test_recap_photos_count_subqueries_compile_without_outer_group_by():
    """Verify correlated scalar Subquery annotations compile cleanly with zero outer GROUP BY."""
    for exclude_paperwork in (False, True):
        legacy_qs = recap_models.Recap.objects.annotate(
            _recap_photos_count=recap_queries._recap_photos_count_annotation(
                exclude_paperwork=exclude_paperwork
            )
        )
        legacy_sql, legacy_params = legacy_qs.query.get_compiler("default").as_sql()
        assert "COALESCE((SELECT COUNT(" in legacy_sql
        # Outer query must NOT have a trailing GROUP BY on recaps_recap.
        assert 'FROM "recaps_recap" GROUP BY' not in legacy_sql
        for ext in recap_types._VISIBLE_PHOTO_EXTENSIONS:
            assert any(isinstance(p, str) and p.endswith(ext) for p in legacy_params)
        if exclude_paperwork:
            assert "IS NULL" in legacy_sql
            assert "REGEXP" in legacy_sql or "~*" in legacy_sql
        else:
            assert "REGEXP" not in legacy_sql and "~*" not in legacy_sql

        custom_qs = recap_models.CustomRecap.objects.annotate(
            _custom_recap_photos_count=recap_queries._custom_recap_photos_count_annotation(
                exclude_paperwork=exclude_paperwork
            )
        )
        custom_sql, custom_params = custom_qs.query.get_compiler("default").as_sql()
        assert "COALESCE((SELECT COUNT(" in custom_sql
        assert 'FROM "recaps_customrecap" GROUP BY' not in custom_sql
        for ext in recap_types._VISIBLE_PHOTO_EXTENSIONS:
            assert any(isinstance(p, str) and p.endswith(ext) for p in custom_params)
        if exclude_paperwork:
            assert "IS NULL" in custom_sql
            assert "REGEXP" in custom_sql or "~*" in custom_sql
        else:
            assert "REGEXP" not in custom_sql and "~*" not in custom_sql


@pytest.mark.asyncio
async def test_recap_and_custom_recap_photos_count_resolvers_filter_images_and_categories():
    """Verify visible photo filtering for client vs admin and zero N+1 on prefetched/annotated rows."""

    class _ExplodingManager:
        def filter(self, *args, **kwargs):
            raise AssertionError("Must not query DB when annotated or prefetched")

    def _file_stub(path_attr: str, path: str, category_name: str | None):
        cat = SimpleNamespace(name=category_name) if category_name is not None else None
        return SimpleNamespace(
            **{
                path_attr: path,
                "file_recap_category": cat,
                "file_recap_category_id": 1 if cat is not None else None,
            }
        )

    sample_paths = [
        ("recaps/booth.jpg", "Sampling photos"),        # visible photo
        ("recaps/action.HEIC", None),                   # visible photo (uncategorized)
        ("recaps/table.webp", "Table Set Up"),          # visible photo
        ("recaps/receipt1.png", "Receipts"),            # excluded for client
        ("recaps/spend.jpeg", "Product Spend"),         # excluded for client
        ("recaps/expense.jpg", "Expense Receipts"),     # excluded for client
        ("recaps/internal.png", "Internal Notes"),      # excluded for client
        ("recaps/staff.gif", "Staff Only"),             # excluded for client
        ("recaps/summary.pdf", "Sampling photos"),      # non-image -> excluded for all
        ("recaps/export.csv", None),                    # non-image -> excluded for all
        ("recaps/clip.mp4", "Activation Photos"),       # video -> excluded for all
    ]

    legacy_recap = SimpleNamespace(
        pk=1,
        _prefetched_objects_cache={
            "recap_files": [_file_stub("file", p, c) for p, c in sample_paths]
        },
    )
    custom_recap = SimpleNamespace(
        pk=2,
        _prefetched_objects_cache={
            "custom_recap_files": [_file_stub("url", p, c) for p, c in sample_paths]
        },
    )

    client_info = _make_info(
        SimpleNamespace(pk=10, email="buyer@brand.co", is_authenticated=True)
    )
    admin_info = _make_info(
        SimpleNamespace(pk=11, email="ops@igniteproductions.co", is_authenticated=True)
    )

    legacy_resolver = recap_types.Recap.recap_photos_count
    custom_resolver = recap_types.CustomRecap.custom_recap_photos_count

    # 1. Client caller: excludes non-images AND receipt/expense/internal categories.
    with (
        patch(
            "recaps.types.resolve_request_user_access",
            AsyncMock(return_value=("client", False, False, "buyer@brand.co")),
        ),
        patch.object(recap_models.RecapFile, "objects", _ExplodingManager()),
        patch.object(recap_models.CustomRecapFile, "objects", _ExplodingManager()),
    ):
        assert await legacy_resolver(legacy_recap, client_info) == 3
        assert await custom_resolver(custom_recap, client_info) == 3

    # 2. Admin caller: includes all 8 image files, still excludes .pdf/.csv/.mp4.
    with (
        patch(
            "recaps.types.resolve_request_user_access",
            AsyncMock(return_value=("spark-admin", True, False, "ops@igniteproductions.co")),
        ),
        patch.object(recap_models.RecapFile, "objects", _ExplodingManager()),
        patch.object(recap_models.CustomRecapFile, "objects", _ExplodingManager()),
    ):
        assert await legacy_resolver(legacy_recap, admin_info) == 8
        assert await custom_resolver(custom_recap, admin_info) == 8

    # 3. Annotated fast path: uses _recap_photos_count / _custom_recap_photos_count with 0 lookups.
    annotated_legacy = SimpleNamespace(pk=3, _recap_photos_count=4)
    annotated_custom = SimpleNamespace(pk=4, _custom_recap_photos_count=7)
    access_spy = AsyncMock(side_effect=AssertionError("Should not re-check user access"))
    with (
        patch("recaps.types.resolve_request_user_access", access_spy),
        patch.object(recap_models.RecapFile, "objects", _ExplodingManager()),
        patch.object(recap_models.CustomRecapFile, "objects", _ExplodingManager()),
    ):
        assert await legacy_resolver(annotated_legacy, client_info) == 4
        assert await custom_resolver(annotated_custom, client_info) == 7

    # 4. Fallback path (no annotation, no prefetch cache): runs filtered COUNT query.
    bare_legacy = SimpleNamespace(pk=5)
    bare_custom = SimpleNamespace(pk=6)
    fake_count_qs = MagicMock()
    fake_count_qs.count.return_value = 2
    with (
        patch(
            "recaps.types.resolve_request_user_access",
            AsyncMock(return_value=("client", False, False, "buyer@brand.co")),
        ),
        patch.object(
            recap_models.RecapFile.objects, "filter", return_value=fake_count_qs
        ) as legacy_filter,
        patch.object(
            recap_models.CustomRecapFile.objects, "filter", return_value=fake_count_qs
        ) as custom_filter,
    ):
        assert await legacy_resolver(bare_legacy, client_info) == 2
        assert await custom_resolver(bare_custom, client_info) == 2
    assert legacy_filter.call_count == 1
    assert custom_filter.call_count == 1


@pytest.mark.asyncio
async def test_list_resolvers_annotate_photos_count_without_n1():
    """Guard against N+1 regressions: list resolvers MUST annotate _*_photos_count."""
    captured_legacy: list = []
    captured_custom: list = []

    async def _fake_legacy_conn(self, **kwargs):
        captured_legacy.append(kwargs["queryset"])
        return SimpleNamespace(edges=[], total_count=0)

    async def _fake_custom_conn(self, **kwargs):
        captured_custom.append(kwargs["queryset"])
        return SimpleNamespace(edges=[], total_count=0)

    async def _fake_connection(queryset, **kwargs):
        if queryset.model is recap_models.Recap:
            captured_legacy.append(queryset)
        else:
            captured_custom.append(queryset)
        return SimpleNamespace(edges=[], total_count=0)

    root = recap_queries.RecapQueries()
    recaps_fn = recap_queries.RecapQueries.recaps
    custom_recaps_fn = recap_queries.RecapQueries.custom_recaps

    for is_client_only in (False, True):
        info = _make_info(
            SimpleNamespace(
                pk=20 if is_client_only else 21,
                email="client@brand.co" if is_client_only else "ops@igniteproductions.co",
                is_authenticated=True,
            )
        )
        with (
            patch.object(
                recap_queries.RecapQueriesService,
                "get_user",
                AsyncMock(return_value=info.context.request.user),
            ),
            patch.object(
                recap_queries.CustomRecapQueriesService,
                "get_user",
                AsyncMock(return_value=info.context.request.user),
            ),
            patch.object(
                recap_queries,
                "_legacy_recaps_list_queryset",
                AsyncMock(return_value=recap_models.Recap.objects.all()),
            ),
            patch.object(
                recap_queries,
                "_custom_recaps_list_queryset",
                AsyncMock(return_value=recap_models.CustomRecap.objects.all()),
            ),
            patch.object(
                recap_queries,
                "_is_client_only_user",
                AsyncMock(return_value=is_client_only),
            ),
            patch.object(
                recap_queries.RecapQueriesService,
                "get_connection",
                _fake_legacy_conn,
            ),
            patch.object(
                recap_queries.CustomRecapQueriesService,
                "get_connection",
                _fake_custom_conn,
            ),
            patch.object(
                recap_queries, "connection_from_queryset_async", _fake_connection
            ),
        ):
            await recaps_fn(root, info, first=25)
            await custom_recaps_fn(root, info, first=25)

    assert len(captured_legacy) == 2
    assert len(captured_custom) == 2
    for qs in captured_legacy:
        assert "_recap_files_count" in qs.query.annotations
        assert "_recap_photos_count" in qs.query.annotations
        sql, _ = qs.query.get_compiler("default").as_sql()
        assert sql
    for qs in captured_custom:
        assert "_custom_recap_files_count" in qs.query.annotations
        assert "_custom_recap_photos_count" in qs.query.annotations
        sql, _ = qs.query.get_compiler("default").as_sql()
        assert sql


def test_graphql_schema_exposes_recap_and_custom_recap_photos_count():
    sdl = schema_clients.as_str()
    assert "recapPhotosCount: Int!" in sdl
    assert "customRecapPhotosCount: Int!" in sdl
    assert "recapFilesCount: Int!" in sdl
    assert "customRecapFilesCount: Int!" in sdl


# ---------------------------------------------------------------------------
# 2. PostgreSQL CI end-to-end integration tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    _IS_SQLITE,
    reason="Requires PostgreSQL migrations (SQLite cannot migrate ArrayField defaults)",
)
@pytest.mark.django_db(transaction=True)
class TestWave16PostgresIntegration(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.http = DjangoClient()
        self.admin_user = self.create_user(
            username="w16-admin",
            email="w16-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        self.client_user = self.create_user(
            username="w16-client",
            email="w16-client@brand.co",
            role=self.roles["client"],
        )
        self.tenant_a = self.create_tenant(name="Wave16 Alpha")
        self.tenant_b = self.create_tenant(name="Wave16 Beta")

    def test_ops_triage_endpoint_emits_oldest_fields_and_global_oldest_item(self):
        now = timezone.now()
        pending_status, _ = RequestStatus.objects.get_or_create(
            tenant=self.tenant_a,
            slug="pending",
            defaults={"name": "Pending", "created_by": self.admin_user},
        )
        req_type = RequestType.objects.create(
            name="Retail Demo",
            tenant=self.tenant_a,
            created_by=self.admin_user,
        )
        req = Request.objects.create(
            tenant=self.tenant_a,
            status=pending_status,
            request_type=req_type,
            name="W16 Overdue Approval",
            date=now,
            address="123 Main St",
            coordinates=[0.0, 0.0],
            created_by=self.admin_user,
        )
        Request.objects.filter(pk=req.pk).update(created_at=now - timedelta(hours=80))

        event_b = self.create_event(
            name="W16 Walkup Event",
            tenant=self.tenant_b,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        amb_user = self.create_user(
            username="w16-ba",
            email="w16-ba@test.co",
            role=self.roles["ambassador"],
        )
        amb = self.create_ambassador(user=amb_user)
        ae = AmbassadorEvent.objects.create(
            event=event_b,
            ambassador=amb,
            tenant=self.tenant_b,
            source=AmbassadorEvent.SOURCE_WALKUP,
            is_approved=False,
            created_by=self.admin_user,
        )
        AmbassadorEvent.objects.filter(pk=ae.pk).update(
            created_at=now - timedelta(hours=120)
        )
        ConsumerReceipt.objects.create(
            tenant=self.tenant_b,
            image="consumer-receipts/w16/1.jpg",
            status=ConsumerReceipt.STATUS_PENDING,
        )

        with patch(
            "utils.ops_triage_views._authenticated_user",
            return_value=self.admin_user,
        ):
            resp = self.http.get("/api/admin/ops-triage")

        assert resp.status_code == 200
        body = resp.json()
        by_name = {b["name"]: b for b in body["brands"]}
        alpha = by_name["Wave16 Alpha"]
        beta = by_name["Wave16 Beta"]

        assert alpha["oldestPendingKind"] == "approval"
        assert alpha["oldestPendingTargetPath"] == "/approvals"
        assert alpha["oldestPendingAgeLabel"] == "3d"

        assert beta["oldestPendingKind"] == "walkup"
        assert beta["oldestPendingTargetPath"] == "/walkups"
        assert beta["oldestPendingAgeLabel"] == "5d"

        oldest = body["oldestItem"]
        assert oldest is not None
        assert oldest["tenantName"] == "Wave16 Beta"
        assert oldest["tenantUuid"] == str(self.tenant_b.uuid)
        assert oldest["oldestPendingKind"] == "walkup"
        assert oldest["targetPath"] == "/walkups"
        assert oldest["oldestPendingAgeLabel"] == "5d"

    def test_recap_and_custom_recap_photos_count_annotations_in_postgres(self):
        now = timezone.now()
        event = self.create_event(
            name="W16 Photo Event",
            tenant=self.tenant_a,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        ft_img, _ = FileType.objects.get_or_create(
            name="image",
            defaults={"extension": "jpg", "created_by": self.admin_user},
        )
        ft_pdf, _ = FileType.objects.get_or_create(
            name="pdf",
            defaults={"extension": "pdf", "created_by": self.admin_user},
        )
        cat_photos = recap_models.FileRecapCategory.objects.create(
            name="Sampling photos", tenant=self.tenant_a, created_by=self.admin_user
        )
        cat_receipts = recap_models.FileRecapCategory.objects.create(
            name="Receipts", tenant=self.tenant_a, created_by=self.admin_user
        )
        cat_internal = recap_models.FileRecapCategory.objects.create(
            name="Internal Only", tenant=self.tenant_a, created_by=self.admin_user
        )

        # Legacy Recap
        legacy = recap_models.Recap.objects.create(
            name="W16 Legacy Recap",
            event=event,
            approved=True,
            created_by=self.admin_user,
        )
        recap_models.RecapFile.objects.create(
            recap=legacy,
            file="recaps/l1.jpg",
            file_type=ft_img,
            file_recap_category=cat_photos,
            created_by=self.admin_user,
        )
        recap_models.RecapFile.objects.create(
            recap=legacy,
            file="recaps/l2.heic",
            file_type=ft_img,
            file_recap_category=None,
            created_by=self.admin_user,
        )
        recap_models.RecapFile.objects.create(
            recap=legacy,
            file="recaps/l3.png",
            file_type=ft_img,
            file_recap_category=cat_receipts,
            created_by=self.admin_user,
        )
        recap_models.RecapFile.objects.create(
            recap=legacy,
            file="recaps/l4.jpg",
            file_type=ft_img,
            file_recap_category=cat_internal,
            created_by=self.admin_user,
        )
        recap_models.RecapFile.objects.create(
            recap=legacy,
            file="recaps/l5.pdf",
            file_type=ft_pdf,
            file_recap_category=cat_photos,
            created_by=self.admin_user,
        )

        legacy_admin = recap_models.Recap.objects.filter(pk=legacy.pk).annotate(
            _recap_photos_count=recap_queries._recap_photos_count_annotation(
                exclude_paperwork=False
            )
        ).get()
        legacy_client = recap_models.Recap.objects.filter(pk=legacy.pk).annotate(
            _recap_photos_count=recap_queries._recap_photos_count_annotation(
                exclude_paperwork=True
            )
        ).get()
        assert legacy_admin._recap_photos_count == 4
        assert legacy_client._recap_photos_count == 2

        # Custom Recap
        event_type = EventType.objects.create(
            name="W16 Demo Type",
            tenant=self.tenant_a,
            created_by=self.admin_user,
        )
        template = recap_models.CustomRecapTemplate.objects.create(
            name="W16 Template",
            event_type=event_type,
            tenant=self.tenant_a,
            created_by=self.admin_user,
        )
        custom = recap_models.CustomRecap.objects.create(
            name="W16 Custom Recap",
            event=event,
            tenant=self.tenant_a,
            custom_recap_template=template,
            approved=True,
            created_by=self.admin_user,
        )
        recap_models.CustomRecapFile.objects.create(
            custom_recap=custom,
            url="recap_files/c1.jpg",
            file_type=ft_img,
            file_recap_category=cat_photos,
            created_by=self.admin_user,
        )
        recap_models.CustomRecapFile.objects.create(
            custom_recap=custom,
            url="recap_files/c2.webp",
            file_type=ft_img,
            file_recap_category=None,
            created_by=self.admin_user,
        )
        recap_models.CustomRecapFile.objects.create(
            custom_recap=custom,
            url="recap_files/c3.jpeg",
            file_type=ft_img,
            file_recap_category=cat_receipts,
            created_by=self.admin_user,
        )
        recap_models.CustomRecapFile.objects.create(
            custom_recap=custom,
            url="recap_files/c4.pdf",
            file_type=ft_pdf,
            file_recap_category=cat_photos,
            created_by=self.admin_user,
        )
        recap_models.CustomRecapFile.objects.create(
            custom_recap=custom,
            url="recap_files/c5.csv",
            file_type=ft_pdf,
            file_recap_category=None,
            created_by=self.admin_user,
        )

        custom_admin = recap_models.CustomRecap.objects.filter(pk=custom.pk).annotate(
            _custom_recap_photos_count=recap_queries._custom_recap_photos_count_annotation(
                exclude_paperwork=False
            )
        ).get()
        custom_client = recap_models.CustomRecap.objects.filter(pk=custom.pk).annotate(
            _custom_recap_photos_count=recap_queries._custom_recap_photos_count_annotation(
                exclude_paperwork=True
            )
        ).get()
        assert custom_admin._custom_recap_photos_count == 3
        assert custom_client._custom_recap_photos_count == 2
