"""Submit, inspect, or collect overnight OpenAI Batch API photo-tagging jobs.

Dry run by default — pass ``--apply`` to upload/submit or persist tags.
Uses the 24h ``/v1/batches`` endpoint (50% token discount vs standard tier).
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Run photo library tagging via OpenAI Batch API (50% off, dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            choices=("submit", "status", "collect"),
            default="submit",
            help="submit a new batch, check status, or collect completed results.",
        )
        parser.add_argument("--batch-id", default="", help="Batch ID for status/collect.")
        parser.add_argument("--tenant", type=int, default=None)
        parser.add_argument("--max-calls", type=int, default=200)
        parser.add_argument("--max-files", type=int, default=400)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Upload/submit the batch or write completed tags to the database.",
        )

    def handle(self, *args, **opts):
        from photo_library.batch_tag import (
            collect_photo_tag_batch,
            photo_tag_batch_status,
            submit_photo_tag_batch,
        )

        mode = opts["mode"]
        if mode == "submit":
            result = submit_photo_tag_batch(
                tenant_id=opts["tenant"],
                max_calls=opts["max_calls"],
                max_files=opts["max_files"],
                apply=bool(opts["apply"]),
            )
        elif mode == "status":
            if not opts["batch_id"]:
                raise CommandError("--batch-id is required for --mode status")
            result = photo_tag_batch_status(opts["batch_id"])
        else:
            if not opts["batch_id"]:
                raise CommandError("--batch-id is required for --mode collect")
            result = collect_photo_tag_batch(
                opts["batch_id"],
                apply=bool(opts["apply"]),
            )
        self.stdout.write(json.dumps(result, default=str))
