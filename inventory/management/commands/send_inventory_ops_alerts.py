"""Daily inventory ops watchdog: overdue demo kit return reminders +
proactive low-runway stock alerts (zero DB migrations)."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from inventory.service import (
    send_low_runway_stock_alerts,
    send_overdue_kit_return_reminders,
)


class Command(BaseCommand):
    help = "Send overdue Demo Kit return reminders and proactive low-runway sample stock alerts."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--days-ahead", type=int, default=0)
        parser.add_argument("--max-weeks", type=float, default=2.0)

    def handle(self, *args, **opts):
        dry = bool(opts["dry_run"])
        days_ahead = int(opts["days_ahead"])
        max_weeks = float(opts["max_weeks"])

        kit_res = send_overdue_kit_return_reminders(
            days_ahead=days_ahead, dry_run=dry
        )
        stock_res = send_low_runway_stock_alerts(
            max_weeks=max_weeks, dry_run=dry
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Inventory ops alerts done (dry_run={dry}): "
                f"kits checked={kit_res['checked']} notified={kit_res['notified']}; "
                f"stock checked={stock_res['checked']} alerted={stock_res['alerted']}."
            )
        )
