"""Regression tests for uncached voice intelligence, Scrubber PII redaction, and lazy imports.

Why this exists:
- ``recaps.voice_intelligence._build_voice_intelligence_uncached`` previously
  imported ``_client_visible``, ``recap_chains_q``, and ``recap_states_q`` from
  ``recaps.tenant_overview`` instead of ``recaps.feedback_themes`` and
  ``utils.graphql.territory`` — causing ``ImportError`` in production when MCP
  tool ``get_voice_intelligence`` ran on a cache miss.
- Right behind that import, ``_scrub_extract`` called ``scrubber.scrub(...)``
  when ``spark_mcp.privacy.Scrubber`` only exposed ``.text(...)`` and ``.deep(...)``.
- Earlier tests mocked ``build_voice_intelligence`` or only called pure
  ``aggregate_voice_intelligence_rows``, so neither bug surfaced in CI.
"""

from __future__ import annotations

import ast
import importlib
from datetime import date, timedelta
from pathlib import Path

import pytest


_API_ROOT = Path(__file__).resolve().parents[2]


def _is_type_checking_guard(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _iter_runtime_imports(tree: ast.AST):
    """Yield all runtime ``ast.Import`` / ``ast.ImportFrom`` nodes, skipping ``if TYPE_CHECKING:``."""
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _is_type_checking_guard(node):
            stack.extend(node.orelse)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue
        stack.extend(ast.iter_child_nodes(node))


def test_all_lazy_imports_in_recaps_mcp_and_brand_chat_resolve():
    """Every runtime import inside recaps/, spark_mcp/, and brand_chat/ must resolve."""
    failures: list[str] = []
    for pkg_dir in ("recaps", "spark_mcp", "brand_chat"):
        base = _API_ROOT / pkg_dir
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(_API_ROOT)
            if any(
                part.startswith(".") or part in ("__pycache__", "migrations")
                for part in rel.parts
            ):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
            for node in _iter_runtime_imports(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "weasyprint":
                            continue
                        try:
                            importlib.import_module(alias.name)
                        except Exception as exc:  # noqa: BLE001
                            failures.append(
                                f"{rel}:{node.lineno} import {alias.name} -> {type(exc).__name__}: {exc}"
                            )
                else:
                    mod_name = node.module or ""
                    if node.level > 0:
                        parts = list(rel.parts[:-1])
                        up = node.level - 1
                        if up > 0:
                            parts = parts[:-up]
                        full_mod = ".".join(parts + ([mod_name] if mod_name else []))
                    else:
                        full_mod = mod_name
                    if full_mod == "weasyprint" or full_mod.startswith("weasyprint."):
                        continue
                    try:
                        mod = importlib.import_module(full_mod)
                    except Exception as exc:  # noqa: BLE001
                        failures.append(
                            f"{rel}:{node.lineno} from {full_mod} import ... -> {type(exc).__name__}: {exc}"
                        )
                        continue
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        if not hasattr(mod, alias.name):
                            try:
                                importlib.import_module(f"{full_mod}.{alias.name}")
                            except Exception:  # noqa: BLE001
                                failures.append(
                                    f"{rel}:{node.lineno} cannot import name {alias.name!r} from {full_mod!r}"
                                )

    assert failures == [], "Broken runtime imports found:\n" + "\n".join(failures)


def test_scrubber_text_and_scrub_alias_and_voice_queries_compile():
    """Scrubber supports both .text and .scrub, and voice intelligence querysets compile."""
    from django.db.models import Q

    from recaps.feedback_themes import _client_visible
    from recaps.models import (
        CustomRecap,
        CustomRecapProductSample,
        ProductSamples,
        Recap,
        RecapAiReview,
    )
    from recaps.tenant_overview import _inclusive_dates_to_window
    from spark_mcp.privacy import Scrubber, _name_pattern
    from utils.graphql.territory import recap_chains_q, recap_states_q

    assert Scrubber.scrub is Scrubber.text
    scrubber = Scrubber.__new__(Scrubber)
    scrubber._names = _name_pattern(["Jamie Chandler"])
    sample = "Jamie Chandler spoke with shopper@example.com at 480-555-0199"
    cleaned = scrubber.scrub(sample)
    assert cleaned == scrubber.text(sample)
    assert "Jamie Chandler" not in cleaned
    assert "shopper@example.com" not in cleaned
    assert "480-555-0199" not in cleaned
    assert "a brand ambassador" in cleaned

    window = _inclusive_dates_to_window(date(2026, 9, 1), date(2026, 12, 16))
    st_q = recap_states_q(["AZ"])
    ch_custom_q = recap_chains_q(["Circle K"], is_custom=True)
    ch_legacy_q = recap_chains_q(["Circle K"], is_custom=False)
    dist_q = Q(event__distributor_id__in=[1]) | Q(event__request__distributor_id__in=[1])

    custom_qs = (
        _client_visible(CustomRecap.objects.filter(tenant_id=39), "event__", "", window)
        .filter(st_q)
        .filter(ch_custom_q)
        .filter(dist_q)
        .values(
            "id",
            "event__date",
            "event__retailer__name",
            "event__name",
            "event__state__code",
            "event__request__state__code",
            "typed_store_name",
        )
    )
    legacy_qs = (
        _client_visible(Recap.objects.filter(event__tenant_id=39), "event__", "", window)
        .filter(st_q)
        .filter(ch_legacy_q)
        .filter(dist_q)
        .values(
            "id",
            "event__date",
            "event__retailer__name",
            "event__name",
            "event__state__code",
            "event__request__state__code",
        )
    )
    assert "SELECT" in str(custom_qs.query)
    assert "SELECT" in str(legacy_qs.query)
    assert "SELECT" in str(
        RecapAiReview.objects.filter(
            is_custom=True, recap_id__in=[1], feedback_extract__isnull=False
        )
        .values_list("recap_id", "feedback_extract")
        .query
    )
    assert "SELECT" in str(
        CustomRecapProductSample.objects.filter(custom_recap_id__in=[1])
        .values_list("custom_recap_id", "product__name")
        .query
    )
    assert "SELECT" in str(
        ProductSamples.objects.filter(recap_id__in=[1])
        .values_list("recap_id", "product__name")
        .query
    )


@pytest.mark.django_db
class TestVoiceIntelligenceUncachedDb:
    def setup_method(self):
        from django.core.cache import cache
        from tenants.tests.base import BaseGraphQLTestCase

        cache.clear()
        self.h = BaseGraphQLTestCase()
        self.roles = self.h.setup_default_roles()
        self.owner = self.h.get_system_user()
        self.tenant = self.h.create_tenant("American Ice Test")

    def test_get_voice_intelligence_runs_uncached_end_to_end_and_scrubs_ba_pii(self):
        from django.core.cache import cache
        from django.utils import timezone

        from ambassadors.models import Ambassador
        from events.models import (
            Event,
            EventStatus,
            EventType,
            Product,
            ProductType,
            Retailer,
            State,
            TimeZone,
        )
        from recaps.models import (
            CustomRecap,
            CustomRecapProductSample,
            CustomRecapTemplate,
            RecapAiReview,
        )
        from recaps.recap_ai import comment_hashes
        from recaps.voice_intelligence import build_voice_intelligence
        from spark_mcp.tools import ToolContext, get_voice_intelligence
        from utils.tests.recap_answers import add_answer

        tz, _ = TimeZone.objects.get_or_create(
            code="MST",
            defaults={"name": "Mountain Standard Time", "offset": -7},
        )
        state_az, _ = State.objects.get_or_create(
            code="AZ",
            defaults={"name": "Arizona", "created_by": self.owner},
        )
        retailer = Retailer.objects.create(
            name="Circle K #118",
            tenant=self.tenant,
            created_by=self.owner,
        )
        ptype = ProductType.objects.create(
            name="Ice",
            tenant=self.tenant,
            created_by=self.owner,
        )
        product = Product.objects.create(
            name="Party Ice 10lb",
            product_type=ptype,
            tenant=self.tenant,
            created_by=self.owner,
        )
        ev_type = EventType.objects.create(
            name="Sampling",
            tenant=self.tenant,
            created_by=self.owner,
        )
        ev_status = EventStatus.objects.create(
            name="Approved",
            tenant=self.tenant,
            created_by=self.owner,
        )
        tpl = CustomRecapTemplate.objects.create(
            name="Standard Recap",
            event_type=ev_type,
            tenant=self.tenant,
            created_by=self.owner,
        )

        ba_user = self.h.create_user(
            username="jamie-chandler@test.com",
            email="jamie-chandler@test.com",
            role=self.roles["ambassador"],
            first_name="Jamie",
            last_name="Chandler",
        )
        ambassador = Ambassador.objects.create(user=ba_user, created_by=self.owner)

        ev_dt = timezone.now() - timedelta(days=2)
        event = Event.objects.create(
            tenant=self.tenant,
            event_type=ev_type,
            status=ev_status,
            timezone=tz,
            retailer=retailer,
            state=state_az,
            name="American Ice - Circle K Tempe",
            date=ev_dt,
            address="1350 W. University Dr., Tempe, AZ",
            created_by=self.owner,
        )
        recap = CustomRecap.objects.create(
            tenant=self.tenant,
            event=event,
            ambassador=ambassador,
            retailer=retailer,
            state=state_az,
            custom_recap_template=tpl,
            name="Circle K Tempe Recap",
            approved=True,
            created_by=self.owner,
        )
        CustomRecapProductSample.objects.create(
            custom_recap=recap,
            product=product,
            quantity=24,
            created_by=self.owner,
        )
        add_answer(
            recap,
            "Clean bags, would buy again. Jamie Chandler helped quickly. Freezer full of "
            "Reddy Ice. Jamie Chandler gave great samples; email shopper@example.com for cases",
            question="Consumer comments",
        )
        RecapAiReview.objects.create(
            is_custom=True,
            recap_id=recap.id,
            feedback_source_hash=comment_hashes([recap.id], True)[recap.id],
            feedback_extract={
                "purchase_intent": "likely",
                "themes": ["Clean bags", "Jamie Chandler helped quickly"],
                "objections": ["Freezer full"],
                "competitor_products": ["Reddy Ice"],
                "quotes": [
                    "Jamie Chandler gave great samples; email shopper@example.com for cases"
                ],
            },
        )

        cache.clear()
        ctx = ToolContext(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            user_id=self.owner.id,
            connection=None,
        )
        payload, count = get_voice_intelligence(
            ctx, {"state": "AZ", "chain": "Circle K"}
        )

        assert count >= 3
        assert payload["recaps_analyzed"] == 1
        assert payload["purchase_intent"]["likely"] == 1
        assert "likely_pct" not in payload["purchase_intent"]
        assert payload["by_retailer"][0]["likely_recaps"] == 1
        assert payload["by_retailer"][0]["intent_recaps"] == 1
        assert payload["top_objections"][0]["label"] == "Freezer full"
        assert payload["top_competitors"][0]["label"] == "Reddy Ice"
        assert payload["by_sku"][0]["label"] == "Party Ice 10lb"
        assert payload["by_retailer"][0]["label"] == "Circle K #118"
        # Printed after "Chains:", so the chain and not the store.
        for signal in ("top_objections", "top_competitors", "top_themes"):
            assert payload[signal][0]["top_retailers"] == ["Circle K"]
        assert payload["by_market"][0]["label"] == "AZ"

        quotes = [q["quote"] for q in payload["verbatim_quotes"]]
        assert len(quotes) == 1
        assert "Jamie Chandler" not in quotes[0]
        assert "shopper@example.com" not in quotes[0]
        assert "a brand ambassador" in quotes[0]
        assert "[email removed]" in quotes[0]

        # Calling build_voice_intelligence directly on cache miss also succeeds.
        cache.clear()
        direct = build_voice_intelligence(
            self.tenant.id,
            start=ev_dt.date() - timedelta(days=5),
            end=ev_dt.date() + timedelta(days=5),
            states=["AZ"],
            chains=["Circle K"],
        )
        assert direct["recaps_analyzed"] == 1
