"""Suggest a retailer for events whose recaps would report as "Unknown".

Looks at events that have a filed recap, no retailer, and no suggestion yet,
and stores a pending suggestion for staff to accept while they review the
recap. Changes no event, recap or retailer. Safe to re-run: an event is looked
at once (a "nothing found" result is remembered too). While the AI model or
Google Maps does not answer, the event waits for a later run.

    python manage.py propose_recap_retailers --dry-run
    python manage.py propose_recap_retailers --tenant 17 --days 365 --limit 500
"""

import time
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from events.models import Event
from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import CustomRecap, Recap
from recaps.retailer_proposals import (
    SOURCE_LABELS,
    LookupUnavailable,
    give_up_on_event,
    places_status,
    propose_for_event,
)

# One event can be slow or odd on its own; this many in a row is an outage.
MAX_UNANSWERED_IN_A_ROW = 3


def events_needing_a_proposal(*, tenant_id=None, days=120):
    no_request_retailer = Q(request__isnull=True) | (
        Q(request__retailer__isnull=True)
        & (Q(request__retailer_name__isnull=True) | Q(request__retailer_name=""))
    )
    qs = (
        Event.objects.filter(retailer__isnull=True, retailer_proposal__isnull=True)
        .filter(no_request_retailer)
        .filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
        .filter(
            Exists(CustomRecap.objects.filter(custom_filed_q(), event_id=OuterRef("pk")))
            | Exists(Recap.objects.filter(legacy_filed_q(), event_id=OuterRef("pk")))
        )
        .select_related("request")
    )
    if tenant_id:
        qs = qs.filter(tenant_id=tenant_id)
    if days:
        since = timezone.now() - timedelta(days=days)
        qs = qs.filter(Q(date__gte=since) | Q(date__isnull=True, created_at__gte=since))
    return qs.order_by("-date", "-id")


class Command(BaseCommand):
    help = "Suggest retailers for recapped events that have none."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", type=int, default=None)
        parser.add_argument("--days", type=int, default=120)
        parser.add_argument("--limit", type=int, default=25)
        parser.add_argument(
            "--max-seconds",
            type=int,
            default=200,
            help="Stop starting new events after this long, so a web-triggered "
            "run answers before the request times out. 0 = no limit.",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--no-network",
            action="store_true",
            help="Only match against text Spark already holds (no Maps, no AI).",
        )

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        events = list(
            events_needing_a_proposal(tenant_id=opts["tenant"], days=opts["days"])[: opts["limit"]]
        )
        if events and not opts["no_network"]:  # the check is itself a paid lookup
            self.stdout.write(places_status())
        found = 0
        by_source: dict[str, int] = {}
        started = time.monotonic()
        budget = opts.get("max_seconds") or 0
        looked = errors = waiting = in_a_row = 0
        paused = False
        for event in events:
            if budget and time.monotonic() - started > budget:
                self.stdout.write(
                    f"Stopped after {budget}s with {len(events) - looked} events left "
                    "for the next run."
                )
                break
            looked += 1
            try:
                result = propose_for_event(
                    event, use_network=not opts["no_network"], dry_run=dry
                )
            except LookupUnavailable as exc:
                self.stdout.write(f"event {event.id}: waits for a later run ({exc})")
                waiting += 1
                in_a_row += 1
                paused = exc.paused
                if paused or in_a_row >= MAX_UNANSWERED_IN_A_ROW:
                    break
                continue
            except Exception as exc:  # noqa: BLE001 — one bad event must not stop the run
                self.stderr.write(f"event {event.id}: {exc}")
                errors += 1
                if not dry:
                    give_up_on_event(event, exc)
                continue
            in_a_row = 0
            if result is None:
                continue
            found += 1
            name = getattr(result, "name", None) or result.proposed_name
            by_source[result.source] = by_source.get(result.source, 0) + 1
            self.stdout.write(
                f"event {event.id} (tenant {event.tenant_id}): {name} "
                f"[{result.confidence}, from {SOURCE_LABELS.get(result.source, result.source)}]"
            )
        verb = "would suggest" if dry else "suggested"
        self.stdout.write(
            f"{looked} events looked at, {verb} {found}, nothing found for "
            f"{looked - found - errors - waiting}. By source: {by_source or '-'}"
        )
        if errors or (waiting and not paused):
            raise CommandError(f"{errors} events failed, {waiting} wait for a later run")
