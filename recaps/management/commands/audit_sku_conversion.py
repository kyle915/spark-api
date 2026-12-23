"""Product conversion rates before and after the main dashboard's rule. READ-ONLY.

The product scorecard splits the main dashboard's conversion rate by product:
the same retail and on-premise demos, units and base. This lists the products
whose rate that changes: brand, product, the rate with every demo's units in,
the rate now, and how many demos are left out. Then, for each brand, the rate of
all its products together next to the main dashboard's. Units sold and samples
are the same either way.

Prints brand and product names only, never people. Runs in a read-only database
transaction and asks no AI service for anything.

    python manage.py audit_sku_conversion
    python manage.py audit_sku_conversion --tenant brand-slug
    python manage.py audit_sku_conversion --start 2026-10-01 --end 2026-12-31
"""

from __future__ import annotations

from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from recaps.management.commands.audit_tenant_consumers import _resolve_tenant
from recaps.sku_scorecard import _compute_scorecard_uncached
from recaps.tenant_overview import _conversion_pct, conversion_window_totals
from tenants.models import Tenant

# Every product, not only the first page of the scorecard.
ALL_PRODUCTS = 100_000


def _day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError as exc:
        raise CommandError(f"{value!r} is not a date. Use YYYY-MM-DD.") from exc


def _pct(value: float | None) -> str:
    return "no rate" if value is None else f"{value:.1f}%"


class Command(BaseCommand):
    help = "Read-only: product conversion rates next to the main dashboard's."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", help="id, slug, or name (default: every active brand)")
        parser.add_argument("--start", help="first event day, YYYY-MM-DD (default: all dates)")
        parser.add_argument("--end", help="last event day, YYYY-MM-DD (default: all dates)")

    def handle(self, *args, **opts):
        start, end = _day(opts["start"]), _day(opts["end"])
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
            self._report(opts["tenant"], start, end)

    def _report(self, tenant: str | None, start: date | None, end: date | None):
        brands = (
            [_resolve_tenant(tenant)]
            if tenant
            else list(Tenant.active().order_by("name", "id"))
        )
        w = self.stdout.write
        w("Product conversion rates, before and after (read-only)")
        w(f"Dates: {start or 'first'} to {end or 'latest'}")
        w("brand | product | old rate | new rate | demos left out")
        products = affected = 0
        for brand in brands:
            card = _compute_scorecard_uncached(
                tenant_id=brand.id,
                tenant_name=brand.name,
                start_d=start,
                end_d=end,
                states=None,
                chains=None,
                product_ids=None,
                limit=ALL_PRODUCTS,
                cache_state={"ai_failed": False},
                skip_ai_themes=True,
            )
            moved = [
                item
                for item in card.items
                if item.conversion_pct_all_demos != item.conversion_pct
            ]
            affected += bool(moved)
            products += len(moved)
            for item in moved:
                w(
                    f"{brand.name} | {item.product_name} | "
                    f"{_pct(item.conversion_pct_all_demos)} | "
                    f"{_pct(item.conversion_pct)} | {item.unrated_demos}"
                )
            main = conversion_window_totals(brand.id, start, end)
            if card.items or main["base"]:
                units = sum(item.rated_units for item in card.items)
                base = sum(item.rated_base for item in card.items)
                w(
                    f"{brand.name} | all products together: {units:.0f} of {base:.0f}, "
                    f"{_pct(_conversion_pct(units, base))} | main dashboard: "
                    f"{main['sold']} of {main['base']}, "
                    f"{_pct(_conversion_pct(main['sold'], main['base']))}"
                )
        w(f"{len(brands)} brands checked, {affected} affected, {products} products")
