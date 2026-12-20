"""Unit & SQL-compilation tests for Wave 46 Backend Track A fixes.

Runs locally without Postgres:
    DATABASE_URL=sqlite:///:memory: SECRET_KEY=test-secret DEBUG=True \
    ALLOWED_HOSTS=localhost uv run pytest --noconftest \
    utils/tests/test_wave46_p0_backend_fixes.py
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import strawberry
from django.test import RequestFactory

from ambassadors.models import Skill
from ambassadors.mutations import (
    AmbassadorMutations,
    BulkAssignAmbassadorInput,
    BulkAssignAmbassadorResponse,
)
from chats import models as chat_models
from chats import queries as chat_queries
from chats import types as chat_types
from events import account_map_intel, case_drop_proof, routing
from inventory import service as inventory_service
from jobboard import services as jobboard_services
from pilot.schema import PilotMutations
from recaps import ops_clean_queue
from recaps.queries import RecapQueries
from tenants.models import Tenant
from utils import admin_ops_views, outbound
from utils.abuse.limiter import RateLimitResult


def _make_info(user=None, request=None) -> Any:
    req: Any = request if request is not None else RequestFactory().post("/graphql")
    req.user = user if user is not None else SimpleNamespace(id=1, is_authenticated=True)
    return SimpleNamespace(context=SimpleNamespace(request=req), selected_fields=[])


# ---------------------------------------------------------------------------
# 1. utils.outbound.block_if_suppressed accepts optional context kwarg
# ---------------------------------------------------------------------------


def test_block_if_suppressed_accepts_context_kwarg():
    assert outbound.block_if_suppressed("email", "a@b.com") is False
    assert (
        outbound.block_if_suppressed(
            "email", "a@b.com", context="recap_decline_retake"
        )
        is False
    )

    with outbound.suppress_outbound() as blocked:
        assert outbound.block_if_suppressed("email", "ba@example.com") is True
        assert (
            outbound.block_if_suppressed(
                "email", "ba@example.com", context="recap_decline_retake"
            )
            is True
        )
        assert (
            outbound.block_if_suppressed(
                "sms", "+15125550100", context="recap_decline_retake"
            )
            is True
        )
        assert (
            outbound.block_if_suppressed(
                "email", "user@example.com", context="support_ticket_reply"
            )
            is True
        )

    assert blocked == [
        "email: ba@example.com",
        "email: ba@example.com (recap_decline_retake)",
        "sms: +15125550100 (recap_decline_retake)",
        "email: user@example.com (support_ticket_reply)",
    ]


# ---------------------------------------------------------------------------
# 2. ambassadors.mutations.bulk_assign_ambassador denied branch fields
# ---------------------------------------------------------------------------


def test_bulk_assign_ambassador_permission_denied_uses_count_fields():
    fake_amb = SimpleNamespace(id=7, user_id=9, user=SimpleNamespace(first_name="Alex"))
    fake_event = SimpleNamespace(id=11, tenant_id=3)

    amb_qs = MagicMock()
    amb_qs.aget = AsyncMock(return_value=fake_amb)
    ev_qs = MagicMock()
    ev_qs.aget = AsyncMock(return_value=fake_event)

    mutations = AmbassadorMutations()
    inp = BulkAssignAmbassadorInput(
        ambassador_id=strawberry.ID("7"),
        event_ids=[strawberry.ID("11")],
        client_mutation_id=strawberry.ID("mut-1"),
    )

    with patch(
        "ambassadors.mutations.Ambassador.objects.select_related",
        return_value=amb_qs,
    ), patch(
        "ambassadors.mutations.Event.objects.select_related",
        return_value=ev_qs,
    ), patch(
        "ambassadors.mutations._caller_can_manage_tenant",
        new=AsyncMock(return_value=False),
    ):
        resp = asyncio.run(
            mutations.bulk_assign_ambassador_to_events(_make_info(), inp)
        )

    assert isinstance(resp, BulkAssignAmbassadorResponse)
    assert resp.success is False
    assert resp.assigned_count == 0
    assert resp.failed_count == 1
    assert resp.client_mutation_id == strawberry.ID("mut-1")


# ---------------------------------------------------------------------------
# 3. utils.admin_ops_views._serialize_ops_queue_totals handles event__tenant_id
# ---------------------------------------------------------------------------


def test_admin_ops_queue_totals_reads_event_tenant_id():
    approval_qs = [{"tenant_id": 1, "pending": 2, "overdue": 1}]
    legacy_recap_qs = [{"event__tenant_id": 2, "pending": 3, "overdue": 2}]
    custom_recap_qs = [
        {"event__tenant_id": 3, "pending": 5, "overdue": 4},
        {"tenant_id": 4, "pending": 1, "overdue": 0},
        {"event__tenant_id": None, "pending": 9, "overdue": 9},
    ]
    walkup_qs = [{"tenant_id": 1, "pending": 1}]
    receipt_qs = [{"tenant_id": 5, "pending": 2, "awaiting_payout": 1}]

    with patch(
        "utils.admin_ops_views._build_triage_querysets",
        return_value=(
            approval_qs,
            legacy_recap_qs,
            custom_recap_qs,
            walkup_qs,
            receipt_qs,
        ),
    ):
        totals = admin_ops_views._serialize_ops_queue_totals()

    assert totals == {
        "brandsWithPending": 5,
        "approvals": 2,
        "overdueApprovals72h": 1,
        "recaps": 9,
        "overdueRecaps24h": 6,
        "walkups": 1,
        "receipts": 2,
        "awaitingPayoutReceipts": 1,
    }


# ---------------------------------------------------------------------------
# 4. events.account_map_intel._build_first_party_store_brief kwargs + dict rows
# ---------------------------------------------------------------------------


def test_account_map_store_brief_passes_lookback_days_and_reads_dict_rows():
    captured_kwargs: list[dict] = []

    def _fake_signals(**kwargs):
        captured_kwargs.append(dict(kwargs))
        return [
            {
                "store_key": "place:abc123",
                "stockout_risk": "Low on core SKU",
                "reorder_opportunity": "Buyer wants 4 cases",
                "competitor_promo": "",
            },
            {
                "store_key": "place:other",
                "stockout_risk": "Should be ignored",
            },
        ]

    fake_idx = SimpleNamespace(visits={})
    with patch(
        "events.account_stores.build_store_index",
        return_value=fake_idx,
    ), patch(
        "recaps.store_signals.list_account_map_store_signals",
        side_effect=_fake_signals,
    ), patch(
        "events.account_map_intel.generate_summary",
        side_effect=RuntimeError("skip llm"),
    ):
        brief = account_map_intel._build_first_party_store_brief(
            tenant_id=42,
            store_key="place:abc123",
            store_name="Total Wine #101",
        )

    assert captured_kwargs == [{"tenant_id": 42, "lookback_days": 90, "limit": 60}]
    assert "Low on core SKU" in brief


# ---------------------------------------------------------------------------
# 5. events.case_drop_proof theme primary & inventory.service carrier tracking
# ---------------------------------------------------------------------------


def test_case_drop_brand_theme_primary_and_inventory_carrier_tracking():
    assert case_drop_proof._brand_theme_primary(None) is None

    fake_tenant = SimpleNamespace(
        themes=SimpleNamespace(
            all=lambda: [SimpleNamespace(css_variables={"--color-primary": "#FF5500"})]
        )
    )
    assert case_drop_proof._brand_theme_primary(fake_tenant) == "#FF5500"

    carrier, url = inventory_service._carrier_tracking_url("1Z999AA10123456784")
    assert carrier == "UPS"
    assert "ups.com/track" in url
    assert "1Z999AA10123456784" in url

    carrier_fx, url_fx = inventory_service._carrier_tracking_url("123456789012")
    assert carrier_fx == "FedEx"
    assert "fedex.com" in url_fx


# ---------------------------------------------------------------------------
# 6. recaps.queries.missing_recap_events hours_overdue falls back to ev.date
# ---------------------------------------------------------------------------


def test_missing_recap_events_hours_overdue_date_fallback():
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    ev_dt = SimpleNamespace(
        id=1,
        uuid=uuid.uuid4(),
        name="Shift with midnight datetime date",
        date=dt.datetime(2026, 12, 11, 0, 0, tzinfo=dt.timezone.utc),
        start_time=None,
        end_time=None,
        last_punch=None,
        address="123 Main St",
        retailer=None,
        state=None,
        tenant=SimpleNamespace(name="Brand", id=1),
        tenant_id=1,
        request=None,
        request_id=None,
        ambassadors_events=SimpleNamespace(all=lambda: []),
    )
    ev_plain_date = SimpleNamespace(
        id=2,
        uuid=uuid.uuid4(),
        name="Shift with plain date",
        date=dt.date(2026, 11, 27),
        start_time=None,
        end_time=None,
        last_punch=None,
        address="456 Oak Ave",
        retailer=None,
        state=None,
        tenant=SimpleNamespace(name="Brand", id=1),
        tenant_id=1,
        request=None,
        request_id=None,
        ambassadors_events=SimpleNamespace(all=lambda: []),
    )

    class _FakeQS:
        def __init__(self, items):
            self._items = items

        def select_related(self, *_args):
            return self

        def annotate(self, **_kwargs):
            return self

        def order_by(self, *_args):
            return self

        def filter(self, **_kwargs):
            return self

        def prefetch_related(self, *_args):
            return self

        def __getitem__(self, item):
            return self._items[item]

    fake_dismissed = MagicMock()
    fake_dismissed.covers.return_value = False

    with patch(
        "django.utils.timezone.now",
        return_value=now,
    ), patch(
        "events.staffing_board._accessible_tenants",
        new=AsyncMock(return_value=(True, None)),
    ), patch(
        "events.missing_recaps_gate.missing_recaps_disabled_for_tenant_id",
        return_value=False,
    ), patch(
        "recaps.filed.missing_recap_events_queryset",
        return_value=_FakeQS([ev_dt, ev_plain_date]),
    ), patch(
        "recaps.dismissals.DismissedLookup",
        return_value=fake_dismissed,
    ), patch(
        "events.walkin_link.safe_attach_suggestions_for_tenant",
        return_value=[],
    ):
        rows = asyncio.run(
            RecapQueries().missing_recap_events(
                _make_info(), tenant_id=strawberry.ID("1"), lookback_days=60
            )
        )

    assert len(rows) == 2
    assert rows[0].hours_overdue is not None and rows[0].hours_overdue == 204
    assert rows[1].hours_overdue is not None and rows[1].hours_overdue == 540


# ---------------------------------------------------------------------------
# 7. recaps.ops_clean_queue filters out archived tenants
# ---------------------------------------------------------------------------


def test_ops_clean_queue_sql_and_active_tenant_filtering():
    custom_sql, custom_params = (
        ops_clean_queue.pending_custom_tenant_rollup_qs()
        .query.get_compiler("default")
        .as_sql()
    )
    legacy_sql, legacy_params = (
        ops_clean_queue.pending_legacy_tenant_rollup_qs()
        .query.get_compiler("default")
        .as_sql()
    )
    assert "LIKE" in custom_sql.upper()
    assert any("[ARCHIVED]" in str(p).upper() for p in custom_params)
    assert "LIKE" in legacy_sql.upper()
    assert any("[ARCHIVED]" in str(p).upper() for p in legacy_params)

    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    u_active = uuid.uuid4()

    class _SliceableRows:
        def __init__(self, rows):
            self._rows = rows

        def values_list(self, *_args):
            return self._rows

    fake_active_qs = MagicMock()
    fake_active_filtered = MagicMock()
    fake_active_filtered.values_list.return_value = [(10, "Active Brand")]
    fake_active_qs.filter.return_value = fake_active_filtered

    with patch(
        "recaps.ops_clean_queue.pending_custom_tenant_rollup_qs",
        return_value=[
            {"tenant_id": 10, "total": 1, "oldest": now - dt.timedelta(days=1)},
            {"tenant_id": 99, "total": 4, "oldest": now - dt.timedelta(days=5)},
        ],
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_tenant_rollup_qs",
        return_value=[],
    ), patch.object(
        Tenant,
        "active",
        return_value=fake_active_qs,
    ) as active_spy, patch(
        "recaps.ops_clean_queue.pending_custom_recaps_for_tenant_qs",
        return_value=_SliceableRows([(101, u_active)]),
    ), patch(
        "recaps.ops_clean_queue.pending_legacy_recaps_for_tenant_qs",
        return_value=_SliceableRows([]),
    ), patch(
        "recaps.ops_clean_queue.recap_review_triage_for_ids",
        return_value={101: {"label": "clean", "reasons": []}},
    ):
        groups = ops_clean_queue.build_ops_clean_recap_queue(now=now)

    active_spy.assert_called_once()
    assert [g.tenant_id for g in groups] == [strawberry.ID("10")]
    assert [g.tenant_name for g in groups] == ["Active Brand"]


# ---------------------------------------------------------------------------
# 8. pilot.schema.start_self_serve_onboarding rate-limiting
# ---------------------------------------------------------------------------


def test_start_self_serve_onboarding_is_rate_limited():
    req: Any = RequestFactory().post("/graphql", REMOTE_ADDR="203.0.113.7")
    req.user = SimpleNamespace(is_authenticated=False)
    info = _make_info(user=req.user, request=req)

    captured_rules: list[list[tuple[str, int, int]]] = []

    def _fake_hit_many(rules):
        captured_rules.append(list(rules))
        return RateLimitResult(
            allowed=False,
            count=11,
            limit=10,
            window_seconds=60,
            retry_after=30,
            key=rules[0][0],
        )

    with patch(
        "utils.abuse.limiter.hit_many",
        side_effect=_fake_hit_many,
    ), patch(
        "pilot.schema.start_or_resume_self_serve_onboarding"
    ) as onboarding_spy:
        payload = asyncio.run(
            PilotMutations().start_self_serve_onboarding(
                info,
                email="  Founder@Brand.com ",
                password="secret-password-123",
                brand_name="Brand Co",
            )
        )

    assert payload.ok is False
    assert "Too many signup attempts" in (payload.error or "")
    onboarding_spy.assert_not_called()
    keys = [k for k, _lim, _win in captured_rules[0]]
    assert any("ip:m:203.0.113.7" in k for k in keys)
    assert any("ip:h:203.0.113.7" in k for k in keys)
    assert any("email:h:founder@brand.com" in k for k in keys)


# ---------------------------------------------------------------------------
# 9. chats.queries & chats.types N+1 annotations & prefetched attachments
# ---------------------------------------------------------------------------


def test_chat_thread_unread_annotation_sql_and_cache_reuse():
    qs = chat_queries._annotate_thread_unreads(chat_models.ChatThread.objects.all())
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "_unread_for_admin_count" in sql
    assert "_unread_for_ambassador_count" in sql

    thread = chat_models.ChatThread(id=1, archived_at=None)
    thread.__dict__["_unread_for_admin_count"] = 3
    thread.__dict__["_unread_for_ambassador_count"] = 2

    unread_admin_fn: Any = chat_types.ChatThread.unread_for_admin
    unread_ba_fn: Any = chat_types.ChatThread.unread_for_ambassador
    if hasattr(unread_admin_fn, "base_resolver"):
        unread_admin_fn = unread_admin_fn.base_resolver.wrapped_func
    if hasattr(unread_ba_fn, "base_resolver"):
        unread_ba_fn = unread_ba_fn.base_resolver.wrapped_func

    with patch("chats.types.models.ChatMessage.objects.filter") as query_spy:
        assert asyncio.run(unread_admin_fn(thread)) == 3
        assert asyncio.run(unread_ba_fn(thread)) == 2
        query_spy.assert_not_called()

    archived = chat_models.ChatThread(
        id=2, archived_at=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    )
    archived.__dict__["_unread_for_admin_count"] = 5
    assert asyncio.run(unread_admin_fn(archived)) == 0

    msg = chat_models.ChatMessage(id=5)
    fake_att = SimpleNamespace(id=99)
    setattr(msg, "_prefetched_objects_cache", {"attachments": [fake_att]})
    attachments_fn: Any = chat_types.ChatMessage.attachments
    if hasattr(attachments_fn, "base_resolver"):
        attachments_fn = attachments_fn.base_resolver.wrapped_func
    with patch("chats.types.models.ChatMessageAttachment.objects.filter") as att_spy:
        assert asyncio.run(attachments_fn(msg)) == [fake_att]
        att_spy.assert_not_called()


# ---------------------------------------------------------------------------
# 10. P3 sanity checks
# ---------------------------------------------------------------------------


def test_p3_annotations_and_constraints():
    ret_ann = inspect.signature(routing.route_request_sync).return_annotation
    assert "bool" in str(ret_ann)
    assert len(getattr(ret_ann, "__args__", ())) == 3 or str(ret_ann).count(",") == 2

    constraint_names = {c.name for c in Skill._meta.constraints}
    assert "ambassadors_skill_name_ci_unique" in constraint_names

    url = jobboard_services.event_ics_download_url(123)
    assert ".ics" in url
