"""Read-only inventory of the private media bucket and of the saved links to it.

    python manage.py private_media_audit                 # GCS counts per prefix
    python manage.py private_media_audit --db            # + DB totals (see below)
    python manage.py private_media_audit --db-only       # DB totals, no bucket listing
    python manage.py private_media_audit --runbook       # print the runbook only
    python manage.py private_media_audit --prefix recaps/ --max-objects 50000

Never writes: no GCS mutation, no DB write, no IAM change. It lists object
names (metadata only, never bytes). The runbook says what has to be set in
production and what to look at when a file does not open.

Report columns:
  * class      — "public" (catalog: products/, tenants/images/,
                 receipt-campaign-images/ and their thumbs) or "private".
  * objects / bytes per top-level prefix (two levels for recaps/ + thumbs/).
  * guessable  — private objects whose file name is NOT a uuid4 hex. #1424
                 made new uploads uuid4-named; older keys are timestamps or
                 original filenames.

DB totals (counts only: never a value, a file name or an address):
  * stored keys per known folder, for the file columns.
  * saved addresses of our own files, for every text, JSON and file column:
      direct     — plain address in the bucket. Does not open by itself.
      expiring   — protected link that runs out, or already did.
      lasting    — protected link that does not run out. Fine.
      unreadable — protected link that no current key signed.
      bare       — no address where only an address opens, e.g. a file key.
      needs look — direct or expiring ones that are NOT turned into a fresh
                   link on read (utils/saved_link_count.py lists where they
                   are). Those files do not open, so this should be 0.
"""

from __future__ import annotations

import re
from collections import defaultdict

from django.conf import settings
from django.core.management.base import BaseCommand

from utils.graphql.gcs_schema import UPLOAD_PREFIXES
from utils.private_media import PUBLIC_PREFIXES, is_public_blob

_UUID_NAME = re.compile(r"(^|[^0-9a-f])[0-9a-f]{32}(\.[A-Za-z0-9]{1,10})?$")


def _group(key: str) -> str:
    parts = key.split("/")
    if parts[0] in ("recaps", "thumbs", "exports", "custom-recaps") and len(parts) > 2:
        return "/".join(parts[:2]) + "/"
    return parts[0] + "/" if len(parts) > 1 else "(root)"


# A stored value can be anything somebody typed, so only these are printed.
_KNOWN_FOLDERS = {
    *(prefix.split("/")[0] for prefix in (*UPLOAD_PREFIXES, *PUBLIC_PREFIXES)),
    "brand-kit",
    "briefings",
    "campaign-reports",
    "case-drops",
    "consumer-receipts",
    "custom-recaps",
    "exports",
    "provider-submissions",
    "receipt-campaigns",
    "recap_files",
    "uploads",
    "users",
}


def _known_folder(key: str) -> str:
    folder, slash, _ = key.partition("/")
    return f"{folder}/" if slash and folder in _KNOWN_FOLDERS else "(other)"


RUNBOOK = r"""
PRIVATE MEDIA RUNBOOK  (bucket = $BUCKET, Cloud Run service = spark-api-new)
The bucket is private and stays private. Do not grant public access to it, not
even for a moment: when a file does not open, its link is what needs fixing.
Every command below only reads, except step 4.

1. What has to be set in production
   PRIVATE_MEDIA_ENABLED=true                   files get an app link
   PRIVATE_MEDIA_DIRECT_PUBLIC_PREFIXES=false   catalog pictures too
   gcloud run services describe spark-api-new --region us-central1 \
     --format='value(spec.template.spec.containers[0].env)' | tr ';' '\n' \
     | grep -E "PRIVATE_MEDIA_(ENABLED|DIRECT)|GS_BUCKET_NAME"         # the last one is $BUCKET
   SA=$(gcloud run services describe spark-api-new --region us-central1 \
     --format='value(spec.template.spec.serviceAccountName)')

2. Is the bucket still closed?
   gcloud storage buckets get-iam-policy gs://$BUCKET --format=json   # no allUsers, no allAuthenticatedUsers
   gcloud storage buckets describe gs://$BUCKET --format="yaml(uniform_bucket_level_access,cors_config,public_access_prevention)"
   curl -sI https://storage.googleapis.com/$BUCKET/<a recaps/ key>    # 403

3. A file does not open
   * Its address starts with storage.googleapis.com: it is a plain address.
     The page has to ask utils.stored_links for a link instead of showing the
     saved value. This command with --db-only counts the saved ones.
   * .../api/public/media/o/... answers 410: the link ended. Links on a page last
     12-24 hours. Anything that is read later needs durable=True.
   * It answers 404: the file is gone, or the link was signed with a key that is
     no longer in PRIVATE_MEDIA_TOKEN_KEYS.
   * It answers 503: signing failed. The service account needs
     roles/iam.serviceAccountTokenCreator on itself (signBlob):
     gcloud iam service-accounts get-iam-policy $SA --format=json
   * There is no link at all: the saved key is not in a folder that this kind of
     record uses, so no link is made. See the folder lists in utils.stored_links.
   * An old client sheet or email still has plain addresses: export it again.

4. Bucket CORS for fetch() after a redirect (zip downloads): the browser sends
   Origin: null on the cross-origin hop, so GET must allow origin "*". This does
   not open any file; the signed address is still needed.
   cat > /tmp/cors.json <<'JSON'
   [{"origin": ["*"], "method": ["GET", "HEAD"], "responseHeader": ["Content-Type"], "maxAgeSeconds": 3600}]
   JSON
   gcloud storage buckets update gs://$BUCKET --cors-file=/tmp/cors.json
   (keep any existing PUT entry for browser uploads: merge with step 2's output)

STOP ONE LINK THAT SHOULD NOT BE OUT THERE: move or delete its file in the
   bucket. Links signed with the SECRET_KEY-derived key (kid s0) are always
   accepted, because lasting ones sit in client sheets and sent emails.
   Links signed with a dedicated key stop when that key leaves
   PRIVATE_MEDIA_TOKEN_KEYS (lasting ones must then be exported again).
   Do not change SECRET_KEY without a plan for the s0 links: they stop too.
"""


class Command(BaseCommand):
    help = "Read-only: object counts per prefix, saved links, and the runbook."

    def add_arguments(self, parser):
        parser.add_argument("--prefix", default="", help="Only list keys under this prefix.")
        parser.add_argument(
            "--max-objects",
            type=int,
            default=0,
            help="Stop listing after N objects (0 = all).",
        )
        parser.add_argument(
            "--db",
            action="store_true",
            help="Also count stored keys and saved addresses in the database.",
        )
        parser.add_argument(
            "--db-only", action="store_true", help="The database counts, without the bucket."
        )
        parser.add_argument("--runbook", action="store_true", help="Print the runbook only.")

    def handle(self, *args, **opts):
        if opts["runbook"]:
            self.stdout.write(RUNBOOK)
            return

        self.stdout.write(
            f"private_media_enabled={getattr(settings, 'PRIVATE_MEDIA_ENABLED', False)} "
            f"direct_public_prefixes={getattr(settings, 'PRIVATE_MEDIA_DIRECT_PUBLIC_PREFIXES', True)} "
            f"public_prefixes={','.join(PUBLIC_PREFIXES)}"
        )
        if not opts["db_only"]:
            self._gcs(opts["prefix"], opts["max_objects"])
        if opts["db"] or opts["db_only"]:
            self._db()
            self._saved_links()
        self.stdout.write("\nRunbook: python manage.py private_media_audit --runbook")

    def _gcs(self, prefix: str, max_objects: int) -> None:
        bucket_name = getattr(settings, "GS_BUCKET_NAME", "")
        if not bucket_name:
            self.stdout.write(self.style.WARNING("GS_BUCKET_NAME unset — skipping GCS listing."))
            return
        from utils.gcs import get_gcs_client

        client = get_gcs_client()
        stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # objects, bytes, guessable
        seen = 0
        # fields= keeps the listing to names+sizes (metadata only).
        for blob in client.list_blobs(
            bucket_name, prefix=prefix or None, fields="items(name,size),nextPageToken"
        ):
            key = blob.name
            row = stats[_group(key)]
            row[0] += 1
            row[1] += int(blob.size or 0)
            if not is_public_blob(key) and not _UUID_NAME.search(key.rsplit("/", 1)[-1]):
                row[2] += 1
            seen += 1
            if max_objects and seen >= max_objects:
                self.stdout.write(self.style.WARNING(f"Stopped at --max-objects={max_objects}."))
                break

        self.stdout.write(f"\nBucket gs://{bucket_name} ({seen} objects listed)")
        self.stdout.write(
            f"{'prefix':38} {'class':8} {'objects':>9} {'MB':>10} {'guessable':>10}"
        )
        tot = [0, 0, 0]
        for group in sorted(stats, key=lambda g: -stats[g][1]):
            n, b, g = stats[group]
            klass = "public" if is_public_blob(group + "x") else "private"
            self.stdout.write(f"{group:38} {klass:8} {n:>9} {b / 1e6:>10.1f} {g:>10}")
            tot = [tot[0] + n, tot[1] + b, tot[2] + g]
        self.stdout.write(f"{'TOTAL':38} {'':8} {tot[0]:>9} {tot[1] / 1e6:>10.1f} {tot[2]:>10}")

    def _db(self) -> None:
        """Count stored keys per known folder across the file-bearing columns."""
        from ambassadors.models import Ambassador, AmbassadorPhoto
        from chats.models import ChatMessageAttachment
        from documents.models import AmbassadorDocument
        from events.models import Product
        from recaps.models import CustomRecapFile, RecapFile
        from tenants.models import Tenant, User

        from utils.gcs import extract_blob_name_from_url

        sources = [
            (RecapFile, "file"),
            (CustomRecapFile, "url"),
            (AmbassadorDocument, "file"),
            (ChatMessageAttachment, "file"),
            (AmbassadorPhoto, "image"),
            (Ambassador, "headshot"),
            (Ambassador, "resume"),
            (Product, "image"),
            (Tenant, "image"),
            (User, "image"),
        ]
        self.stdout.write("\nDB references (rows with a stored key)")
        for model, col in sources:
            counts: dict[str, int] = defaultdict(int)
            try:
                qs = model.objects.exclude(**{f"{col}__isnull": True}).exclude(**{col: ""})
                for raw in qs.values_list(col, flat=True).iterator(chunk_size=2000):
                    key = extract_blob_name_from_url(str(raw)) or ""
                    counts[_known_folder(key) if key else "(unparseable)"] += 1
            except Exception as exc:  # noqa: BLE001 — model/column drift
                self.stdout.write(
                    f"  {model.__name__}.{col}: skipped ({type(exc).__name__})"
                )
                continue
            summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
            self.stdout.write(f"  {model.__name__}.{col}: {summary or '(none)'}")

    def _saved_links(self) -> None:
        """Totals of saved addresses of our own files, for every column."""
        from utils.saved_link_count import count_saved_links

        names = ("direct", "expiring", "lasting", "unreadable", "bare", "needs_look")
        self.stdout.write("\nSaved addresses of our own files (totals only)")
        self.stdout.write(
            f"{'column':50} " + " ".join(f"{n.replace('_', ' '):>10}" for n in names)
        )
        totals = dict.fromkeys(names, 0)
        columns = failed = 0
        for count in count_saved_links():
            columns += 1
            if count.error:
                failed += 1
                self.stdout.write(f"{count.column:50} not counted ({count.error})")
                continue
            if not count.found:
                continue
            for name in names:
                totals[name] += getattr(count, name)
            self.stdout.write(
                f"{count.column:50} "
                + " ".join(f"{getattr(count, name):>10}" for name in names)
            )
        self.stdout.write(
            f"{'TOTAL':50} " + " ".join(f"{totals[name]:>10}" for name in names)
        )
        self.stdout.write(
            f"{columns} columns searched, {failed} could not be counted. "
            "A column that is not listed holds none."
        )
