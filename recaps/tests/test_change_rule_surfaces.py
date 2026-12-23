"""The shared change rule (recaps/period_change.py) on the surfaces that used
to have their own: the AI brief, the SKU scorecard and the shelf hub."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import ai_report_briefs, program_share, tenant_overview, voice_intelligence
from recaps import models as recap_models
from recaps.program_dashboard_insights import (
    _hydrate_result,
    compute_program_dashboard_insights,
)
from recaps.shelf_voice_hub import build_shelf_voice_hub
from recaps.sku_scorecard import _compute_scorecard_sync

START, END = date(2026, 11, 1), date(2026, 11, 30)


# ─── The AI brief ───────────────────────────────────────────────────


def _brief(monkeypatch, current, previous, window=(START, END)):
    """(facts sent to the model, the no-AI fallback) for two made-up windows,
    each ``(recaps, sampled, sold, conversion base)``."""
    windows = iter((current, previous) * 3)
    by_start = {}

    def of(window_start):
        if window_start not in by_start:
            by_start[window_start] = next(windows)
        return by_start[window_start]

    monkeypatch.setattr(
        tenant_overview,
        "_tenant_kpi_totals_window",
        lambda _tid, window, **kw: SimpleNamespace(
            consumers_reached=of(window[0].date())[1],
            products_sold=of(window[0].date())[2],
        ),
    )
    monkeypatch.setattr(
        tenant_overview,
        "_tenant_event_recap_counts_window",
        lambda _tid, window, **kw: (of(window[0].date())[0], of(window[0].date())[0]),
    )
    monkeypatch.setattr(
        tenant_overview,
        "conversion_window_totals",
        lambda _tid, start, _end, **kw: {"sold": of(start)[2], "base": of(start)[3]},
    )
    monkeypatch.setattr(tenant_overview, "tenant_sku_pulse", lambda *a, **kw: {})
    monkeypatch.setattr(
        voice_intelligence, "build_voice_intelligence", lambda *a, **kw: {}
    )
    monkeypatch.setattr(
        ai_report_briefs,
        "cached_tenant_report",
        lambda _n, _t, _p, compute, **kw: compute(),
    )
    sent = []

    def offline(_system, user, **_kw):
        sent.append(user)
        raise ai_report_briefs.AiUnavailable("offline")

    monkeypatch.setattr(ai_report_briefs, "generate_json", offline)
    out = ai_report_briefs.generate_program_executive_brief(1, *window)
    return sent[0], out["summary"]


def test_brief_states_a_change_only_when_both_periods_are_big_enough(monkeypatch):
    facts, summary = _brief(monkeypatch, (20, 1200, 300, 1000), (12, 1000, 200, 800))
    assert "Consumers sampled change vs prior period: +20%" in facts
    assert "Units sold change vs prior period: +50%" in facts
    assert "Prior conversion rate: 25.0% (change: +5.0 pts)" in facts
    assert "Do not state" not in facts
    # November is compared with October.
    assert "Units sold moved +50% versus the month before." in summary


@pytest.mark.parametrize(
    "window,name",
    [
        ((date(2026, 7, 1), date(2026, 9, 30)), "the quarter before"),
        ((date(2025, 1, 1), date(2025, 12, 31)), "the year before"),
    ],
)
def test_brief_names_the_quarter_or_the_year_before(monkeypatch, window, name):
    _facts, summary = _brief(
        monkeypatch, (20, 1200, 300, 1000), (12, 1000, 200, 800), window=window
    )
    assert f"Units sold moved +50% versus {name}." in summary


def test_brief_names_the_days_when_the_dates_are_not_a_whole_month(monkeypatch):
    _facts, summary = _brief(
        monkeypatch,
        (20, 1200, 300, 1000),
        (12, 1000, 200, 800),
        window=(date(2026, 11, 2), date(2026, 12, 1)),
    )
    assert "Units sold moved +50% versus the prior 30-day window." in summary


def test_brief_tells_the_model_not_to_work_out_a_hidden_change(monkeypatch):
    facts, summary = _brief(monkeypatch, (20, 1200, 300, 1000), (4, 87, 21, 80))
    reason = (
        "No change shown: the prior period had 4 approved recaps. "
        "A comparison needs at least 10."
    )
    assert (
        f"Do not state a percent change in consumers sampled for this period: {reason}"
        in facts
    )
    assert (
        f"Do not state a percent change in units sold for this period: {reason}"
        in facts
    )
    assert (
        "change vs prior period" not in facts and "Prior conversion rate" not in facts
    )
    assert "moved" not in summary


def test_brief_names_the_earlier_number_past_500_percent(monkeypatch):
    facts, summary = _brief(monkeypatch, (20, 1200, 900, 1000), (12, 1000, 80, 90))
    assert (
        'percent change in units sold for this period: say "Up from 80" instead.'
        in facts
    )
    # 90 people is too few for a change in points.
    assert "Prior conversion rate" not in facts
    assert "moved" not in summary


# ─── The public program page ────────────────────────────────────────


def test_public_page_orders_markets_by_events(monkeypatch):
    for name, value in (
        (
            "tenant_kpi_totals",
            SimpleNamespace(
                consumers_reached=5, samples_distributed=4, products_sold=1
            ),
        ),
        ("tenant_event_recap_counts", (9, 14)),
        (
            "tenant_market_performance",
            [
                {"state": "TX", "recap_count": 8, "event_count": 3},
                {"state": "CA", "recap_count": 6, "event_count": 6},
                # Booked only: no approved recap, so not on a public page.
                {"state": "NV", "recap_count": 0, "event_count": 0},
            ],
        ),
        ("_brand_header", {}),
        ("_program_period_bounds", (None, None)),
        ("program_photos", []),
    ):
        monkeypatch.setattr(program_share, name, lambda *a, _v=value, **kw: _v)
    payload = program_share.build_program_share(SimpleNamespace(id=1, name="Brand"))
    assert payload["markets"] == [
        {"state": "CA", "activations": 6, "events": 6},
        {"state": "TX", "activations": 8, "events": 3},
    ]
    assert payload["totals"]["states"] == 2


# ─── The SKU scorecard and the shelf hub, on real rows ──────────────


@pytest.mark.django_db(transaction=True)
class TestChangeNeedsTenOnBothSides(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Change Brand")
        self.et = event_models.EventType.objects.create(
            name="Retail Sampling",
            slug="change-retail",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Retail", event_type=self.et, tenant=self.tenant, created_by=self.sys
        )
        number = recap_models.CustomRecapFieldType.objects.create(
            name="Number", created_by=self.sys
        )
        section = recap_models.RecapSection.objects.create(
            name="Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.sampled, self.sold = (
            recap_models.CustomField.objects.create(
                name=name,
                custom_recap_template=self.template,
                custom_field_type=number,
                recap_section=section,
                created_by=self.sys,
            )
            for name in (
                "Total number of consumers sampled",
                "How many single cans did consumers purchase?",
            )
        )
        self.product = event_models.Product.objects.create(
            name="Tropical",
            tenant=self.tenant,
            created_by=self.sys,
            product_type=event_models.ProductType.objects.create(
                name="Can", tenant=self.tenant, created_by=self.sys
            ),
        )
        self.jpeg, _ = recap_models.FileType.objects.get_or_create(
            name="image/jpeg", defaults={"created_by": self.sys}
        )
        self.shelf = recap_models.FileRecapCategory.objects.create(
            name="Shelf Photo", tenant=self.tenant, created_by=self.sys
        )

    def _demo(self, month, day, *, sold, on_shelf="yes", gap="no", store=None):
        event = event_models.Event.objects.create(
            name=f"Demo {month}-{day}",
            tenant=self.tenant,
            address="1 Main St",
            event_type=self.et,
            retailer=store,
            date=timezone.make_aware(datetime(2026, month, day, 18)),
            created_by=self.sys,
            updated_by=self.sys,
        )
        recap = recap_models.CustomRecap.objects.create(
            name="r",
            approved=True,
            event=event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.sys,
        )
        for field, value in ((self.sampled, 20), (self.sold, sold)):
            recap_models.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=field,
                value=str(value),
                created_by=self.sys,
            )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=recap, product=self.product, quantity=20, created_by=self.sys
        )
        photo = recap_models.CustomRecapFile.objects.create(
            name=f"{month}-{day}.jpg",
            url=f"recap_files/{month}-{day}.jpg",
            approved=True,
            custom_recap=recap,
            file_type=self.jpeg,
            file_recap_category=self.shelf,
            created_by=self.sys,
        )
        recap_models.ShelfReading.objects.create(
            custom_recap_file=photo,
            status=recap_models.ShelfReading.STATUS_READ,
            product_on_shelf=on_shelf,
            price_tag_visible="yes",
            out_of_stock_gap=gap,
            facings=3,
        )
        return recap

    def _scorecard_item(self):
        cache.clear()
        card = _compute_scorecard_sync(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            start_d=START,
            end_d=END,
            states=None,
            chains=None,
            product_ids=None,
            limit=10,
            skip_ai_themes=True,
        )
        return card.items[0]

    def _hub(self):
        cache.clear()
        return build_shelf_voice_hub(self.tenant.id, START, END)

    def test_ten_shows_a_change_and_nine_hides_it(self):
        for day in range(2, 12):
            self._demo(11, day, sold=6)
        october = [
            self._demo(10, day, sold=5, on_shelf="yes" if day % 2 else "no")
            for day in range(5, 15)
        ]

        item, hub = self._scorecard_item(), self._hub()
        assert (item.demos_count, item.prior_demos_count) == (10, 10)
        assert (item.units_delta_pct, item.conversion_delta_pp) == (20.0, 5.0)
        assert (hub["osa_delta_pp"], hub["price_tag_delta_pp"]) == (50.0, 0.0)

        october[0].approved = False
        october[0].save()
        item, hub = self._scorecard_item(), self._hub()
        assert item.prior_demos_count == 9
        assert (item.units_delta_pct, item.conversion_delta_pp) == (None, None)
        assert (hub["osa_delta_pp"], hub["price_tag_delta_pp"]) == (None, None)
        # The rates themselves stay.
        assert item.conversion_pct == 30.0 and hub["osa_rate_pct"] == 100.0

    def test_shelf_progress_and_store_actions_judge_a_visit_the_same(self):
        """A visit with an empty spot is not "in stock" in one section and
        short in the other."""
        store, typed = (
            event_models.Retailer.objects.create(
                name=name, tenant=self.tenant, created_by=self.sys
            )
            for name in ("Harlow Market #112", "Harlow Market 112")
        )
        for day, shelf in (
            (3, {"gap": "yes", "store": typed}),
            (10, {}),
            (17, {"on_shelf": "no"}),
            (24, {"on_shelf": "unclear"}),
        ):
            self._demo(11, day, sold=6, **{"store": store, **shelf})

        report = compute_program_dashboard_insights(self.tenant.id, START, END)
        (progress,) = report["shelf_before_after"]
        (row,) = report["store_action_matrix"]["rows"]
        assert [
            (v["visit_date"][-2:], v["in_stock"], v["empty_spot"])
            for v in progress["timeline"]
        ] == [
            ("03", False, True), ("10", True, False),
            ("17", False, False), ("24", None, False),
        ]
        assert progress["store_name"] == row["store_name"] == "Harlow Market #112"
        assert row["oos_count"] == 2 == sum(
            v["in_stock"] is False for v in progress["timeline"]
        )
        shown = _hydrate_result(report).shelf_before_after[0].timeline
        assert [v.empty_spot for v in shown] == [True, False, False, False]
