"""Wave 10 backend verification tests:
- Fast local unit & SQL-compilation tests (runs locally without Postgres)
- Full PostgreSQL `@pytest.mark.django_db(transaction=True)` integration tests for CI
"""

from __future__ import annotations

import io
import threading
from datetime import date, datetime, time, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from PIL import Image

from ambassadors.staffing_suggestions import _event_when
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from brand_chat import tools as chat_tools
from events import models as event_models
from events.account_stores import StoreIndex
from inventory.models import StorageStockItem
from inventory.service import decrement_stock_for_case_drop
from pilot.models import BrandCostLine, CanonicalVisit
from pilot.portfolio import _bulk_spend_by_tenant
from recaps import models as recap_models
from recaps.report_views import _report_pdf_cache_key
from recaps.tenant_sentiment import gather_consumer_feedback
from spark_mcp import tools as mcp_tools
from utils import ai_text


# ---------------------------------------------------------------------------
# Fast local unit tests (SQLite / pure Python — zero Postgres dependency)
# ---------------------------------------------------------------------------


def test_event_when_converts_utc_to_venue_local_and_clamps_midnight_wrap():
    tz_pst = SimpleNamespace(offset=-480, name="America/Los_Angeles")
    # 4:00 PM - 8:00 PM PST on 2026-12-11 is 00:00 - 04:00 UTC on 2026-12-12!
    ev_pst = SimpleNamespace(
        start_time=datetime(2026, 12, 12, 0, 0, tzinfo=dt_timezone.utc),
        end_time=datetime(2026, 12, 12, 4, 0, tzinfo=dt_timezone.utc),
        timezone=tz_pst,
        state=None,
        location=None,
        request=None,
        date=None,
    )
    on_date, start_t, end_t = _event_when(ev_pst)
    assert on_date == date(2026, 12, 11)
    assert start_t == time(16, 0)
    assert end_t == time(20, 0)

    # Overnight wrap past local midnight clamps end_t to 23:59:59 instead of inverted < start_t.
    ev_late = SimpleNamespace(
        start_time=datetime(2026, 12, 12, 6, 0, tzinfo=dt_timezone.utc),  # 10:00 PM PST
        end_time=datetime(2026, 12, 12, 10, 0, tzinfo=dt_timezone.utc),  # 2:00 AM next day PST
        timezone=tz_pst,
        state=None,
        location=None,
        request=None,
        date=None,
    )
    late_date, late_start, late_end = _event_when(ev_late)
    assert late_date == date(2026, 12, 11)
    assert late_start == time(22, 0)
    assert late_end == time(23, 59, 59)

    # Bare UTC event with no timezone or state remains unshifted for unit-test compatibility.
    ev_bare = SimpleNamespace(
        start_time=datetime(2026, 12, 11, 14, 0, tzinfo=dt_timezone.utc),
        end_time=datetime(2026, 12, 11, 18, 0, tzinfo=dt_timezone.utc),
        timezone=None,
        state=None,
        location=None,
        request=None,
        date=None,
    )
    b_date, b_start, b_end = _event_when(ev_bare)
    assert b_date == date(2026, 12, 11)
    assert b_start == time(14, 0)
    assert b_end == time(18, 0)


def test_store_index_clone_identity_isolates_tally_mutations():
    base = StoreIndex(
        by_request={1: "s1"},
        by_event={10: "e10"},
        by_place={"1|a|123 main": "s1"},
        by_retailer={7: {"s1"}},
    )
    clone = base.clone_identity()
    clone.visits["s1"] = {101}
    clone.last_visits["s1"] = date(2026, 12, 10)
    clone.planned.add("s1")
    clone.by_retailer[7].add("s2")

    assert base.visits == {}
    assert base.last_visits == {}
    assert base.planned == set()
    assert base.by_retailer[7] == {"s1"}


def test_report_pdf_cache_key_changes_with_db_stamp():
    meta = {"uuid": "u-1", "updated_at": "2026-12-10T00:00:00", "tenant_id": 7}
    with patch(
        "recaps.report_cache._tenant_db_stamp",
        side_effect=["2026-12-11T01:00:00", "2026-12-11T02:00:00"],
    ):
        k1 = _report_pdf_cache_key(42, meta)
        k2 = _report_pdf_cache_key(42, meta)
    assert k1 != k2


def test_sse_cancel_event_stops_stream_without_running_tools(settings):
    settings.OPENAI_API_KEY = "sk-test-wave10"
    cancel = threading.Event()
    tool_calls = 0

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        cancel.set()
        yield (
            "response.completed",
            {
                "response": {
                    "id": "resp_c1",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "get_program_kpis",
                            "arguments": "{}",
                        }
                    ],
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                }
            },
        )

    def run_tool(_name, _args):
        nonlocal tool_calls
        tool_calls += 1
        return ("{}", True)

    tools = [ai_text.strict_function_tool("get_program_kpis", "KPIs", {"properties": {}})]
    final_result = None
    with patch("utils.ai_text._post_sse_events", side_effect=fake_sse):
        for kind, val in ai_text.iter_responses_chat_with_tools(
            "Instructions",
            [{"role": "user", "content": "KPIs?"}],
            tools,
            run_tool,
            cancel_event=cancel,
        ):
            if kind == "result":
                final_result = val

    assert tool_calls == 0
    assert final_result is not None
    assert final_result.stopped == "cancelled"


def test_responses_single_round_sets_store_false_and_zdr_stateless_fallback(settings):
    settings.OPENAI_API_KEY = "sk-test-wave10"
    # 1. Tool-free single round sets store=False
    sent_single: list[dict] = []

    def fake_single(url, payload, headers, *, timeout):
        sent_single.append(dict(payload))
        yield (
            "response.completed",
            {
                "response": {
                    "id": "resp_single",
                    "output_text": "All good.",
                    "usage": {"input_tokens": 50, "output_tokens": 5},
                }
            },
        )

    with patch("utils.ai_text._post_sse_events", side_effect=fake_single):
        res = ai_text.stream_responses_chat_with_tools(
            "System",
            [{"role": "user", "content": "Hello"}],
            [],
            lambda _n, _a: ("{}", True),
        )
    assert res.text == "All good."
    assert sent_single[0].get("store") is False

    # 2. HTTP 400 rejecting previous_response_id on ZDR org retries statelessly with store=False
    sent_zdr: list[dict] = []

    def fake_zdr(url, payload, headers, *, timeout):
        sent_zdr.append(dict(payload))
        if len(sent_zdr) == 1:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_r1",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_z1",
                                "name": "get_program_kpis",
                                "arguments": "{}",
                            }
                        ],
                        "usage": {"input_tokens": 100, "output_tokens": 10},
                    }
                },
            )
            return
        if "previous_response_id" in payload:
            err = ai_text.AiUnavailable("previous_response_id not found (ZDR)")
            err.status_code = 400
            raise err
        yield (
            "response.completed",
            {
                "response": {
                    "id": "resp_r2_stateless",
                    "output_text": "Stateless fallback succeeded.",
                    "usage": {"input_tokens": 150, "output_tokens": 12},
                }
            },
        )

    tools = [ai_text.strict_function_tool("get_program_kpis", "KPIs", {"properties": {}})]
    with patch("utils.ai_text._post_sse_events", side_effect=fake_zdr):
        zdr_res = ai_text.stream_responses_chat_with_tools(
            "System",
            [{"role": "user", "content": "How many sampled?"}],
            tools,
            lambda _n, _a: ('{"consumers_sampled": 10}', True),
        )
    assert zdr_res.text == "Stateless fallback succeeded."
    assert len(sent_zdr) == 3
    assert "previous_response_id" not in sent_zdr[2]
    assert sent_zdr[2].get("store") is False


def test_normalize_vision_image_downscales_large_jpegs():
    # Generate a noisy 2600x2000 JPEG exceeding 600 KB
    import random

    rng = random.Random(42)
    img = Image.new("RGB", (2600, 2000))
    px = bytes(rng.getrandbits(8) for _ in range(2600 * 2000 * 3))
    img.frombytes(px)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    raw = buf.getvalue()
    assert len(raw) > 600_000

    out_bytes, out_mime = ai_text._normalize_vision_image(raw, "image/jpeg")
    assert out_mime == "image/jpeg"
    assert len(out_bytes) < len(raw)
    resized = Image.open(io.BytesIO(out_bytes))
    assert max(resized.size) <= 1600


def test_mcp_and_ask_spark_wave10_tools_and_deep_links():
    for expected in (
        "get_store_performance",
        "get_consumer_mention_trends",
        "search_consumer_comments",
        "get_period_change_drivers",
    ):
        assert expected in mcp_tools.TOOLS
        assert expected in chat_tools.CHAT_TOOLS

    assert "chain" in mcp_tools.BREAKDOWN_DIMENSIONS
    assert "distributor" in mcp_tools.BREAKDOWN_DIMENSIONS
    assert chat_tools.CHAT_TOOLS["list_pending_approvals"].link == "/my-approvals"
    assert chat_tools.CHAT_TOOLS["get_shelf_compliance_summary"].link == "/shelf-voice"
    assert chat_tools.CHAT_TOOLS["get_voice_intelligence"].link == "/shelf-voice"


# ---------------------------------------------------------------------------
# PostgreSQL CI integration tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestWave10BackendIntegration(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Wave 10 Brand")
        self.tx_state, _ = event_models.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.system_user}
        )

    def test_case_drop_stock_decrement_targets_only_matching_product_id(self):
        ptype = event_models.ProductType.objects.create(
            name="Beverage", tenant=self.tenant, created_by=self.system_user
        )
        sku_a = event_models.Product.objects.create(
            name="Yuzu Ginger", tenant=self.tenant, product_type=ptype, created_by=self.system_user
        )
        sku_b = event_models.Product.objects.create(
            name="Blood Orange", tenant=self.tenant, product_type=ptype, created_by=self.system_user
        )
        req_type = self.create_request_type(name="Case Drop", tenant=self.tenant)
        req = event_models.Request.objects.create(
            name="H-E-B Mueller Case Drop",
            address="1801 E 51st St, Austin, TX 78723",
            state=self.tx_state,
            request_type=req_type,
            tenant=self.tenant,
            cases_to_be_shipped="2",
            created_by=self.system_user,
        )
        event_models.RequestProduct.objects.create(request=req, product=sku_a)

        stock_a = StorageStockItem.objects.create(
            tenant=self.tenant,
            market="TX",
            product=sku_a,
            sku_label="Yuzu Ginger",
            unit_type=StorageStockItem.UNIT_CASES,
            quantity_on_hand=10,
            created_by=self.system_user,
        )
        stock_b = StorageStockItem.objects.create(
            tenant=self.tenant,
            market="TX",
            product=sku_b,
            sku_label="Blood Orange",
            unit_type=StorageStockItem.UNIT_CASES,
            quantity_on_hand=10,
            created_by=self.system_user,
        )

        decremented = decrement_stock_for_case_drop(req, cases_qty=2)
        assert decremented == 1
        stock_a.refresh_from_db()
        stock_b.refresh_from_db()
        assert stock_a.quantity_on_hand == 8
        assert stock_b.quantity_on_hand == 10

    def test_portfolio_bulk_spend_subtracts_credits_and_excludes_cancelled_visits(self):
        v_ok = CanonicalVisit.objects.create(
            tenant=self.tenant,
            store_key="heb-1",
            store_label="H-E-B #1",
            state_code="TX",
            visit_date=date(2026, 12, 5),
            status=CanonicalVisit.STATUS_COMPLETED,
        )
        v_cancelled = CanonicalVisit.objects.create(
            tenant=self.tenant,
            store_key="heb-2",
            store_label="H-E-B #2",
            state_code="TX",
            visit_date=date(2026, 12, 6),
            status=CanonicalVisit.STATUS_CANCELLED,
        )
        BrandCostLine.objects.create(
            tenant=self.tenant,
            canonical_visit=v_ok,
            category=BrandCostLine.CAT_DEMO_FEE,
            amount=Decimal("300.00"),
        )
        BrandCostLine.objects.create(
            tenant=self.tenant,
            canonical_visit=v_ok,
            category=BrandCostLine.CAT_CREDIT,
            amount=Decimal("50.00"),
        )
        BrandCostLine.objects.create(
            tenant=self.tenant,
            canonical_visit=v_cancelled,
            category=BrandCostLine.CAT_DEMO_FEE,
            amount=Decimal("400.00"),
        )

        totals = _bulk_spend_by_tenant(
            [self.tenant.id], date(2026, 12, 1), date(2026, 12, 31)
        )
        assert totals[self.tenant.id] == Decimal("250.00")

    def test_tenant_sentiment_excludes_unapproved_recaps(self):
        ev = self.create_event(name="Austin Demo", tenant=self.tenant, state=self.tx_state)
        r_approved = recap_models.Recap.objects.create(
            name="Approved recap",
            event=ev,
            approved=True,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        r_draft = recap_models.Recap.objects.create(
            name="Unapproved draft",
            event=ev,
            approved=False,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        recap_models.ConsumerFeedback.objects.create(
            recap=r_approved,
            quotes="Loved the crisp yuzu finish",
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        recap_models.ConsumerFeedback.objects.create(
            recap=r_draft,
            quotes="INTERNAL DRAFT NOTE DO NOT EXPOSE",
            created_by=self.system_user,
            updated_by=self.system_user,
        )

        snippets = gather_consumer_feedback(self.tenant.id)
        joined = "\n".join(snippets)
        assert "Loved the crisp yuzu finish" in joined
        assert "INTERNAL DRAFT NOTE DO NOT EXPOSE" not in joined
