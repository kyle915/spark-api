"""Count, or read, older shelf photos that were filed in another photo section.

The photo library tags what each photo shows. Some photos it tagged as a shelf
display sit outside the shelf section, so the shelf reader never opened them.
New ones are read by the regular job. This covers the ones from before
the ``TAGGED_SHELF_FROM`` setting.

By default it only counts them, by brand and month. It calls nothing and
stores nothing. ``--apply --limit N`` reads at most N, newest first, with one
AI call each. Photos read here never send an alert. It pauses at the daily AI
spending warning, like other catch-up jobs.

    uv run python manage.py read_tagged_shelf_photos
    uv run python manage.py read_tagged_shelf_photos --tenant 12 --apply --limit 50
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q
from django.db.models.functions import TruncMonth

from recaps import shelf_check


class Command(BaseCommand):
    help = "Count older shelf photos filed in another section (--apply --limit N reads them)."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", type=int, default=None)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help=f"Required with --apply: photos to read, up to {shelf_check.MAX_RUN_LIMIT}.",
        )

    def handle(self, *args, **opts):
        limit = opts["limit"]
        if opts["apply"] and not (limit and 1 <= limit <= shelf_check.MAX_RUN_LIMIT):
            raise CommandError(
                f"--apply needs --limit between 1 and {shelf_check.MAX_RUN_LIMIT}."
            )
        self._count(opts["tenant"])
        if not opts["apply"]:
            self.stdout.write("Counted only. Nothing was read or stored.")
            return
        report = shelf_check.read_old_tagged_shelf_photos(
            limit=limit, tenant_id=opts["tenant"]
        )
        if report.get("locked"):
            self.stdout.write("The regular shelf job is running. Nothing was read; try again later.")
            return
        self.stdout.write(
            f"Read {report['read']}, not a shelf photo {report['unreadable']}, "
            f"failed {report['failed'] + report['errors']}, skipped {report['skipped']}. "
            "No alerts were sent."
        )
        if report.get("ai_unavailable"):
            self.stdout.write(
                "Stopped: the AI service is not answering, or AI spending reached "
                "the daily warning."
            )
        elif report.get("stopped"):
            self.stdout.write(f"Stopped early: {report['stopped']}.")

    def _count(self, tenant_id: int | None) -> None:
        rows = (
            shelf_check.old_tagged_shelf_files(tenant_id=tenant_id)
            .annotate(month=TruncMonth("created_at"))
            .values("custom_recap__tenant_id", "custom_recap__tenant__name", "month")
            .annotate(
                photos=Count("id"),
                approved=Count("id", filter=Q(custom_recap__approved=True)),
            )
            .order_by("custom_recap__tenant__name", "custom_recap__tenant_id", "month")
        )
        total = 0
        self.stdout.write("brand | month added | unread photos | on approved recaps")
        for row in rows:
            total += row["photos"]
            self.stdout.write(
                f"{row['custom_recap__tenant__name']} (#{row['custom_recap__tenant_id']}) | "
                f"{row['month']:%Y-%m} | {row['photos']} | {row['approved']}"
            )
        self.stdout.write(f"Total: {total}")
