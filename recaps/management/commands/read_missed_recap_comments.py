"""Read shopper comments on approved recaps that Spark never read.

Web check-in recaps were not read when they were filed, so objections and
buying interest left them out. New ones are read by the finishing job; this
catches up the older ones, and any recap whose comments changed since.

Counts only by default: no model call, nothing written. ``--apply`` reads
them, one call per recap with enough text. Recaps already read are skipped.
It pauses at the daily AI spending warning, like other catch-up jobs.
Prints counts only, never the comments.
"""

from __future__ import annotations

import time

from django.core.management.base import BaseCommand

# The AI service is down or out of credit: stop instead of trying every recap.
MAX_FAILURES_IN_A_ROW = 3


class Command(BaseCommand):
    help = "Count (or with --apply, read) shopper comments on approved recaps not read yet."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Read and save. Off: count only.")
        parser.add_argument("--tenant", type=int, default=None, help="One brand's id.")
        parser.add_argument("--limit", type=int, default=200, help="Most recaps to read in one run.")
        parser.add_argument(
            "--max-seconds",
            type=int,
            default=0,
            help="Start no more recaps after this long. 0: no time limit.",
        )
        parser.add_argument(
            "--retry-empty",
            action="store_true",
            help="Also read comments again that were read before and gave nothing. "
            "A failed call used to be saved that way.",
        )

    def handle(self, *args, **opts):
        from recaps.models import CustomRecap, Recap
        from recaps.recap_ai import (
            drop_outdated_read,
            extract_recap_feedback,
            feedback_state,
        )
        from recaps.scoped_ai import _client_visible
        from utils.ai_telemetry import ai_telemetry_context

        started = time.monotonic()
        wanted = {"waiting", "empty"} if opts["retry_empty"] else {"waiting"}
        counts = {"waiting": 0, "empty": 0, "unchanged": 0, "thin": 0}
        todo: list[tuple[int, bool]] = []
        for model, is_custom in ((CustomRecap, True), (Recap, False)):
            rows = _client_visible(model.objects.all())
            if opts["tenant"]:
                rows = rows.filter(event__tenant_id=opts["tenant"])
            for recap_id in rows.order_by("-id").values_list("id", flat=True):
                state, _notes, _digest = feedback_state(recap_id, is_custom)
                counts[state] += 1
                if state == "thin" and opts["apply"]:
                    drop_outdated_read(recap_id, is_custom, "")
                if state in wanted:
                    todo.append((recap_id, is_custom))

        self.stdout.write(
            f"approved recaps: not read yet {counts['waiting']}, "
            f"read before with nothing found {counts['empty']}, "
            f"already read {counts['unchanged']}, too little text {counts['thin']}"
        )
        if not opts["apply"]:
            self.stdout.write(
                f"count only: --apply would read {min(len(todo), max(0, opts['limit']))} "
                f"of {len(todo)}"
            )
            return

        saved = skipped = in_a_row = 0
        for recap_id, is_custom in todo[: max(0, opts["limit"])]:
            if 0 < opts["max_seconds"] <= time.monotonic() - started:
                self.stdout.write("stopped: out of time for this run")
                break
            with ai_telemetry_context(catch_up=True):
                result = extract_recap_feedback(
                    recap_id, is_custom, retry_empty=opts["retry_empty"]
                )
            if result == "saved":
                saved += 1
                in_a_row = 0
                continue
            skipped += 1
            if result == "off":
                self.stdout.write("stopped: no AI key is set")
                break
            in_a_row = in_a_row + 1 if result == "unavailable" else 0
            if in_a_row >= MAX_FAILURES_IN_A_ROW:
                self.stdout.write(
                    "stopped: the AI service is not answering, or AI spending "
                    "reached the daily warning"
                )
                break
        self.stdout.write(f"read {saved}, not read {skipped}, left {len(todo) - saved}")
