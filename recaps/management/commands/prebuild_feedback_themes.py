"""Build "What consumers said" ahead of time, so nobody waits on the page.

The page groups consumer comments with a model call the first time a date
range is opened (and again whenever newly approved recaps change the
comments). This command does that work in advance for the ranges the
dashboard and the report offer, for every brand with recent approved recaps.
A range whose comments have not changed since the last build costs nothing:
``get_feedback_themes`` finds the stored row and returns.

Before that it makes the feedback tags of recaps whose comments were corrected
after they were filed (``recaps.saved_text``).

Cron (a few times a day) → ``/internal/cron/prebuild-feedback-themes``.
Sends nothing to anyone.
"""

from __future__ import annotations

import time
from datetime import date, timedelta

from django.core.management.base import BaseCommand, CommandError

# Days back from today for the 7d / 30d / 90d / 6-month ranges, plus the
# year to date. The page sends inclusive dates ending today.
RANGE_DAYS = (7, 30, 90, 182)

# One range can make up to three model calls (themes, other brands, what
# sells where). The run is called over HTTP, and Google Cloud Scheduler gives
# up on it after 600 s, so a range is only started with at least this long
# left; checking only "past the deadline" let the last range start with
# seconds to spare and run the request into a 504.
RANGE_HEADROOM_SECONDS = 60
# Every new summary costs a few cents, so a busy day is spread over its runs.
MAX_BUILDS = 5
JOB = "prebuild-feedback-themes"
# The tags of corrected recaps come first and may take this much of the budget.
TAGS_SECONDS = 45


def ranges_for(today: date) -> list[tuple[date, date]]:
    out = [(today - timedelta(days=days), today) for days in RANGE_DAYS]
    out.append((date(today.year, 1, 1), today))
    return out


class Command(BaseCommand):
    help = "Build consumer feedback themes ahead of time for recent brands."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", type=int, default=None)
        parser.add_argument("--days", type=int, default=120,
                            help="Only brands with an approved recap this recently.")
        parser.add_argument(
            "--max-seconds", type=int, default=400,
            help="Stop starting new ranges once fewer than "
                 f"{RANGE_HEADROOM_SECONDS}s of this budget are left.",
        )
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        from digest.models import from_next_brand, remember_next_brand
        from events.live_board import _ops_today
        from recaps.comment_insights import get_competitor_mentions, get_product_regions
        from recaps.feedback_themes import (
            MIN_COMMENTS,
            STATUS_READY,
            gather_comments,
            get_feedback_themes,
            source_hash,
        )
        from recaps.models import CustomRecap, Recap
        from recaps.saved_text import make_waiting_tags, waiting_tags
        from tenants.models import TenantFeedbackThemes

        today = _ops_today()
        since = today - timedelta(days=opts["days"])
        budget = max(10, opts["max_seconds"])
        started = time.monotonic()
        deadline = started + budget

        waiting = waiting_tags(opts["tenant"]).count()
        if waiting:
            made = 0
            if not opts["dry_run"]:
                made = make_waiting_tags(
                    tenant_id=opts["tenant"],
                    until=started + min(TAGS_SECONDS, budget - RANGE_HEADROOM_SECONDS),
                )
            self.stdout.write(f"feedback tags: {waiting} waiting, {made} made")

        if opts["tenant"]:
            tenant_ids = [opts["tenant"]]
        else:
            ids = set(
                Recap.objects.filter(approved=True, created_at__date__gte=since)
                .values_list("event__tenant_id", flat=True)
            ) | set(
                CustomRecap.objects.filter(approved=True, created_at__date__gte=since)
                .values_list("event__tenant_id", flat=True)
            )
            tenant_ids = from_next_brand(JOB, [i for i in ids if i])

        built = fresh = thin = failed = broken = 0
        for tenant_id in tenant_ids:
            for start, end in ranges_for(today):
                out_of_time = deadline - time.monotonic() < RANGE_HEADROOM_SECONDS
                if out_of_time or (built + failed >= MAX_BUILDS and not opts["dry_run"]):
                    limit = "time limit" if out_of_time else "limit of new summaries"
                    self.stdout.write(f"{limit} reached; the rest waits for the next run")
                    if not opts["tenant"] and not opts["dry_run"]:
                        # Never the same start twice: one slow brand would hold up the rest.
                        at = tenant_ids.index(tenant_id) or 1
                        remember_next_brand(JOB, tenant_ids[at % len(tenant_ids)])
                    self._summary(built, fresh, thin, failed, broken)
                    return
                comments, _cut = gather_comments(tenant_id, start, end)
                if len(comments) < MIN_COMMENTS:
                    thin += 1
                    continue
                if not opts["dry_run"]:
                    # The two cards under the themes read the same comments.
                    # Each stores its own result and asks the model only when
                    # the comments have changed, so this is cheap when fresh.
                    for build in (get_competitor_mentions, get_product_regions):
                        try:
                            build(tenant_id, start, end)
                        except Exception:  # noqa: BLE001 — one card must not stop the run
                            broken += 1
                            self.stderr.write(
                                f"{build.__name__} failed for tenant {tenant_id} {start} → {end}"
                            )
                if TenantFeedbackThemes.objects.filter(
                    tenant_id=tenant_id, source_hash=source_hash(comments)
                ).exists():
                    fresh += 1
                    continue
                if opts["dry_run"]:
                    built += 1
                    self.stdout.write(f"would build tenant {tenant_id} {start} → {end}")
                    continue
                result = get_feedback_themes(tenant_id, start, end)
                if result["status"] == STATUS_READY:
                    built += 1
                    self.stdout.write(f"built tenant {tenant_id} {start} → {end}")
                else:
                    failed += 1
                    self.stdout.write(
                        f"not built tenant {tenant_id} {start} → {end}: {result['status']}"
                    )
        self._summary(built, fresh, thin, failed, broken)

    def _summary(self, built, fresh, thin, failed, broken):
        from utils.ai_telemetry import ai_failed_the_run

        self.stdout.write(
            f"feedback themes: built {built}, already up to date {fresh}, "
            f"too few comments {thin}, not built {failed}"
        )
        if broken or (failed and ai_failed_the_run("unavailable")):
            raise CommandError(f"{failed} summaries and {broken} cards were not built")
