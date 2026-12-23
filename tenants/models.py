import re
from urllib.parse import urlsplit

from uuid6 import uuid7
from asgiref.sync import sync_to_async

from django.utils.text import slugify
from django.db import models
from django.contrib.auth.models import AbstractUser
from django.conf import settings

from .managers import UserManager, TenantedUserManager, TenantManager
from utils.models import Asyncable
from utils.utils import default_tenant_theme


# Ops retires a client by renaming its tenant with an "[ARCHIVED]" prefix —
# there is no boolean flag on the model, the rename IS the convention.
# Tenant.active() applies it everywhere (tenant pickers, client lists, digest
# crons) so a dead client stops appearing in the UI and stops getting email.
# Reversible: rename the tenant back to un-archive it.
ARCHIVED_NAME_PREFIX = "[ARCHIVED]"


def parse_recipient_emails(raw: str | None) -> list[str]:
    """Parse a free-text recipient field into a deduped list of emails.

    Splits ``raw`` on commas / newlines / semicolons (the format
    ``Tenant.recap_recipient_emails`` documents), keeps only tokens that look
    like an email (contain ``@`` and ``.`` — the SAME loose check
    ``recaps.mutations._notify_recap_approved_to_rmm_or_clients`` uses), and
    de-dupes case-insensitively while preserving first-seen order. Returns
    ``[]`` for empty/None input. Shared so the scheduled-report cron and the
    recap-approval path agree on what a "recipient list" means.
    """
    seen: set[str] = set()
    out: list[str] = []
    for token in re.split(r"[,\n;]+", raw or ""):
        candidate = token.strip()
        if "@" in candidate and "." in candidate:
            key = candidate.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(candidate)
    return out


# The kinds of BA-facing resource a check-in page knows how to render. `kind` is
# a RENDERING instruction, not a file type: `image` is the one that matters, and
# it means "show this inline, big" rather than "open it". Feel Free's photo
# release is a QR the CONSUMER scans off the BA's screen — a hyperlink is
# useless there, because you can't scan a code with the phone displaying it.
# `link` and `pdf` both open in a new tab; they differ only in the affordance
# the button shows.
CHECKIN_RESOURCE_KINDS = ("link", "pdf", "image")
# Enough for a deck, a QR, a video and a couple of one-pagers. The list renders
# as full-width buttons above the check-in form, so an unbounded list would push
# the actual clock-in button off the screen.
MAX_CHECKIN_RESOURCES = 6


def normalize_checkin_resources(value) -> list[dict]:
    """Coerce ``Tenant.checkin_resources`` into a safe, renderable list.

    This is the ONLY gate between a JSON blob written by a management command
    and an ``href``/``src`` on a page that needs no authentication, so it is
    deliberately strict rather than forgiving:

    * ``label`` and ``url`` are required — a button with no caption or no
      destination is worse than no button.
    * ``kind`` falls back to ``link`` when unrecognised, so a typo degrades to
      "opens in a new tab" instead of dropping the resource entirely.
    * URLs must be absolute ``http(s)`` or root-relative (``/training/...``).
      Everything else is dropped, which is what blocks ``javascript:`` and
      ``data:`` payloads. Protocol-relative ``//host`` is rejected too — it
      reads as a path but resolves off-origin.

    Bad entries are skipped, never raised on: a malformed row in one tenant's
    list must not 500 the check-in page for a BA mid-shift.
    """
    if not isinstance(value, (list, tuple)):
        return []

    out: list[dict] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        label = str(entry.get("label") or "").strip()[:80]
        url = str(entry.get("url") or "").strip()
        if not label or not url or len(url) > 500:
            continue
        if (
            any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url)
            or "\\" in url
        ):
            continue

        low = url.lower()
        if low.startswith(("http://", "https://")):
            try:
                parsed = urlsplit(url)
                hostname = parsed.hostname
                port = parsed.port
            except ValueError:
                continue
            if not parsed.netloc or not hostname or (port is not None and port < 1):
                continue
        elif not (url.startswith("/") and not url.startswith(("//", "/\\"))):
            continue

        kind = str(entry.get("kind") or "").strip().lower()
        if kind not in CHECKIN_RESOURCE_KINDS:
            kind = "link"

        resource = {"label": label, "kind": kind, "url": url}
        note = str(entry.get("note") or "").strip()[:120]
        if note:
            resource["note"] = note
        # Optional: hide this button on the 3rd-party / agency recap-only
        # twin (e.g. Torch TH-AGENCY) while keeping it on the BA clock link
        # and in event-confirmation emails. Truthy only — missing/false omit.
        if entry.get("hideOnRecapOnly") is True:
            resource["hideOnRecapOnly"] = True
        out.append(resource)
        if len(out) >= MAX_CHECKIN_RESOURCES:
            break
    return out


MAX_SHOPPER_FAQS = 25
SHOPPER_FAQ_QUESTION_MAX_CHARS = 240
SHOPPER_FAQ_ANSWER_MAX_CHARS = 600


def normalize_shopper_faqs(value) -> list[dict]:
    """Normalize Brand Kit shopper FAQs into ``[{"question", "answer"}, ...]``."""
    if not isinstance(value, (list, tuple)):
        return []
    out: list[dict] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        question = " ".join(str(entry.get("question") or "").split())[:SHOPPER_FAQ_QUESTION_MAX_CHARS]
        answer = " ".join(str(entry.get("answer") or "").split())[:SHOPPER_FAQ_ANSWER_MAX_CHARS]
        if not question or not answer:
            continue
        out.append({"question": question, "answer": answer})
        if len(out) >= MAX_SHOPPER_FAQS:
            break
    return out


class Tenant(Asyncable, models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100)
    image = models.ImageField(upload_to="tenants/images", null=True)
    request_url_name = models.CharField(max_length=100, unique=True, null=True)
    slug = models.SlugField(max_length=50, null=True)
    # STANDING web check-in code for this tenant. The existing check-in link
    # (``/checkin/<code>``) carries an EVENT's walkup_code, so it only works
    # for one pre-created activation. This is the tenant-wide twin: one durable
    # link an admin pins on the client's page and shares with every BA. The BA
    # supplies the store + date themselves and Spark finds-or-creates the
    # event, so activations don't have to exist up front.
    #
    # Find-or-create is keyed on (tenant, normalized address, date), which is
    # what lets SEVERAL BAs working the same store on the same day land on ONE
    # event — each with their own booking, hours and recap — instead of
    # spawning a duplicate event per person.
    #
    # NULL = tenant-wide check-in is off (the default for every tenant).
    # See ambassadors/checkin_web.py + events/checkin_views.py.
    checkin_code = models.CharField(
        max_length=32, null=True, blank=True, unique=True, db_index=True
    )
    # Optional Google Sheet id for brand-group / retail schedule sync.
    # When set, sheet confirmation routing prefers this over code constants.
    retail_sheet_id = models.CharField(
        max_length=128, null=True, blank=True, db_index=True
    )
    # Recap-only twin of `checkin_code` for 3rd-party / agency filers who are
    # NOT on Spark's time clock. Same `/checkin/<code>` page, but the payload
    # sets `recapOnly` and the clock / sampling-stop / ping endpoints refuse
    # it. Identity + store + date + the same recap questions as the BA link.
    #
    # A SEPARATE column on purpose: `checkin_code` is one durable BA clock
    # URL, and overwriting it would silently repoint every ambassador already
    # holding TH-2HRV3D (and every other brand's standing link). NULL = off.
    checkin_recap_code = models.CharField(
        max_length=32, null=True, blank=True, unique=True, db_index=True
    )
    # Recaps filed through `checkin_recap_code` stay visible in Recaps but
    # are stamped CustomRecap.exclude_from_aggregates, so their numbers never
    # roll into Insights, dashboards, list totals, or summary exports.
    checkin_recap_excludes_aggregates = models.BooleanField(default=False)
    # Client-team twin of `checkin_recap_code`: the brand's own staff file
    # recaps with no clock (name → event type → recap), but unlike the agency
    # link they keep the program picker, keep Email Data Collection, and COUNT
    # in totals. Each recap is stamped CustomRecap.source_label with
    # `checkin_team_label` ("Submitted by Torch team"); `checkin_team_title`
    # is the admin Walk-ups name. Own column for the same reason as above —
    # never repoint a code already in circulation. NULL = off.
    checkin_team_code = models.CharField(
        max_length=32, null=True, blank=True, unique=True, db_index=True
    )
    checkin_team_label = models.CharField(max_length=80, blank=True, default="")
    checkin_team_title = models.CharField(max_length=120, blank=True, default="")
    # Bars on the Insights / client "Monthly trend" chart. "activity" =
    # Engagements + structured Samples; "sales" = Consumers sampled + Units
    # sold on the Conversion tile's basis (Retail + On-Premise, paired per
    # recap), for retail programs that track units sold.
    TREND_SERIES_ACTIVITY = "activity"
    TREND_SERIES_SALES = "sales"
    insights_trend_series = models.CharField(
        max_length=16,
        default=TREND_SERIES_ACTIVITY,
        choices=[
            (TREND_SERIES_ACTIVITY, "Engagements + Samples"),
            (TREND_SERIES_SALES, "Consumers sampled + Units sold"),
        ],
    )
    # Walk-up-only programs (no scheduled Requests) count their approved
    # request-less events in the activation mix; otherwise it reads 0.
    activation_mix_includes_walkups = models.BooleanField(default=False)
    # Mileage defaults stamped onto events the STANDING CHECK-IN LINK creates.
    #
    # Mileage is a per-gig toggle (Event.track_mileage / mileage_rate), which
    # works fine when an admin schedules the event and ticks the box. A walk-in
    # event is born from a BA typing a store into the standing link — nobody is
    # there to tick anything — so it defaulted to False and the drive control
    # could never appear on the one flow that most needs it.
    #
    # These carry the brand's answer to "do we reimburse driving?" onto each
    # walk-in event as it's created. The per-gig fields stay the source of
    # truth once an event exists, so an admin can still override a single gig.
    # Set with `set_tenant_mileage_tracking`.
    default_track_mileage = models.BooleanField(default=False)
    default_mileage_rate = models.DecimalField(
        max_digits=6, decimal_places=3, null=True, blank=True
    )
    # How the standing check-in link asks "where are you working?".
    #
    #   address — a STATIC activation. The BA types the store address and the
    #     event is keyed on it (Total Wireless: one BA, one store, all day).
    #   market  — a ROAMING crew. The BA picks a market and the event is keyed
    #     on that, so everyone in Austin today shares one event. Feel Free BAs
    #     move between spots all shift; keying on a typed address forked a new
    #     event per BA per spelling, which for a roaming crew multiplies into
    #     junk events daily. Individual spots are captured as SamplingStops
    #     instead, which is finer-grained AND real GPS rather than typed text.
    CHECKIN_LOCATION_ADDRESS = "address"
    CHECKIN_LOCATION_MARKET = "market"
    CHECKIN_LOCATION_CHOICES = (
        (CHECKIN_LOCATION_ADDRESS, "Store address"),
        (CHECKIN_LOCATION_MARKET, "Market picker"),
    )
    checkin_location_mode = models.CharField(
        max_length=12,
        choices=CHECKIN_LOCATION_CHOICES,
        default=CHECKIN_LOCATION_ADDRESS,
    )
    # Optional explicit market list. Left empty, the markets are read from the
    # brand's own recap template (its "Event Location"-style choice field), so
    # there is ONE list rather than two that drift apart. This is the override
    # for brands whose template doesn't carry one.
    checkin_markets = models.JSONField(null=True, blank=True)
    # Feel Free (and similar roaming brands): market → storage unit addresses
    # used for payable mileage. When non-empty, the standing check-in asks
    # "Did you start at storage?" + sampling stops (Places), computes driving
    # miles, and writes them into the recap Mileage field on submit.
    #
    #   [{"market": "Austin, TX",
    #     "address": "6330 Harold Ct Austin, Texas TX 78721",
    #     "lat": 30.27, "lng": -97.68}, ...]
    #
    # lat/lng are optional (geocoded on first use). Empty / null = feature off.
    checkin_storage_units = models.JSONField(null=True, blank=True)
    # Which event type the standing link stamps on the events it opens — and
    # therefore WHICH RECAP FORM a BA gets. Without this the walk-in path falls
    # back to the tenant's lowest-id EventType, which is arbitrary: Liquid Death
    # has both "Event Activation" and "Retail Sampling" templates, and a BA
    # doing a retail demo would silently be handed the activation form. String
    # reference because events.models imports from here.
    #
    # This is the DEFAULT — what the link stamps when the BA wasn't asked which
    # program they're working, or answered with something we can't trust.
    # `checkin_event_types` below is what they actually get to choose from.
    checkin_event_type = models.ForeignKey(
        "events.EventType",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checkin_default_for_tenants",
    )
    # The programs a BA may pick between on this brand's standing link.
    #
    # Pinning ONE event type (above) is right for a brand running one program
    # and wrong for Liquid Death: they run Retail Sampling AND Event Activation
    # off the same crew, each with its own recap form and its own photo
    # requirements. The obvious fix — a second check-in link per program — is a
    # trap, because `checkin_code` is a single column: minting the second link
    # silently repoints the first, and every BA already carrying the old URL
    # lands on the wrong program.
    #
    # So the program becomes a QUESTION on the link instead of a property of
    # the link. Two or more entries here and the BA is asked "what event are you
    # working?"; their answer is stamped on the event, and
    # `resolve_template_for_event` picks the matching template by
    # `event_type_id` — machinery that already worked, now fed the right input.
    # It also joins the walk-in event key, so a retail demo and an activation at
    # one address on one day stay two events instead of collapsing into one
    # (see checkin_web.find_or_create_walkin_event).
    #
    # Fewer than two entries means nothing to choose, so the page asks nothing
    # and behaves exactly as it did before (Total Wireless, Feel Free).
    checkin_event_types = models.ManyToManyField(
        "events.EventType",
        blank=True,
        related_name="checkin_selectable_for_tenants",
    )
    # BA-facing copy + order for the program picker above, keyed by the real
    # event type name (which still drives templates, photo buckets and
    # Insights buckets, so it is never renamed for display):
    #
    #   {"title": "What's your execution type?",
    #    "options": [{"eventType": "Event Activation", "label": "Event",
    #                 "description": "Festivals, concerts ..."}, ...]}
    #
    # Listed programs render first, in this order; unlisted offered programs
    # follow in id order under their own names. NULL = names in id order.
    checkin_program_picker = models.JSONField(null=True, blank=True)
    # Optional BA-facing reference link surfaced on the check-in page (the
    # brand's /training/<code> hub). Shown before identify and again once
    # clocked in, because "what do I do again?" is a mid-shift question.
    #
    # SUPERSEDED for the check-in page by `checkin_resources` below, which is a
    # list rather than one URL. Kept — not dropped — for two reasons: the
    # event-confirmation flow reads it as the brand's "Training site" line, and
    # migration 0040 seeds it forward so a tenant that only ever had this field
    # keeps its card without anyone re-running a command.
    checkin_training_url = models.CharField(max_length=500, blank=True, default="")
    # Labelled photo BUCKETS on the check-in recap, in render order.
    #
    # The recap step ships ONE generic "Photos" grid, so everything a BA shoots
    # — the table, the shelf, the consumers, the receipt — lands in a single
    # FileRecapCategory and the recap PDF can't tell them apart. Brands that
    # want them separated get a list here; each entry is one labelled dropzone
    # backed by one of the tenant's OWN FileRecapCategory rows:
    #
    #   [{"name": "Table Set Up"},
    #    {"name": "Consumer Sampling Pictures",
    #     "helper": "please try to upload 8+", "min": 8}]
    #
    # A brand running MORE THAN ONE PROGRAM keys the lists by event type name
    # instead, because the required shots are a property of the program, not the
    # brand — a retail demo has a table and a shelf, an activation has neither
    # and does have parking to expense:
    #
    #   {"Retail Sampling":  [{"name": "Table Set Up"}, ...],
    #    "Event Activation": [{"name": "Activation Set Up"}, ...],
    #    "default":          [...]}          # optional, for any other program
    #
    # Keys are matched against the event's own event type the same fuzzy way
    # bucket names are matched to categories, so "Retail Sampling" and
    # "retail-sampling" are one key. A program with no entry and no "default"
    # gets the generic grid rather than another program's list — offering a
    # retail BA an "Expense Receipts (Parking)" dropzone would be worse than
    # offering nothing.
    #
    # `name` is matched against the tenant's categories at render time (see
    # checkin_web.serialize_photo_buckets) so this stays readable and survives
    # a category being re-created; `helper` and `min` are BA-facing hints only
    # — a short bucket never blocks submit, because a BA in a parking lot on
    # one bar still has to be able to finish and clock out.
    #
    # Two programs that want the SAME bucket share one category row. A recap
    # belongs to one event and therefore one program, so a shared row is never
    # ambiguous in the PDF — and splitting it per program would fragment the
    # brand's photo history for no reader's benefit.
    #
    # NULL/empty = off, which is every tenant by default: the page keeps its
    # single generic grid and uploads keep using the "photos" sentinel. Set
    # per-brand (Liquid Death: `setup_ld_retail_checkin`).
    checkin_photo_buckets = models.JSONField(null=True, blank=True)
    # BA-facing resources rendered as buttons on the check-in page, in order:
    #
    #   [{"label": "BA Training Guide",  "kind": "pdf",   "url": "...",
    #     "note": "23 slides"},
    #    {"label": "Photo Release Form", "kind": "image", "url": "..."}]
    #
    # A list because one URL stopped being enough: Feel Free needs a training
    # deck AND a photo-release QR, and `kind` is what lets ONE list serve both —
    # the deck opens in a tab, the QR renders inline and large so a consumer can
    # scan it off the BA's screen. See `normalize_checkin_resources` (which
    # sanitises this before it ever reaches an href) and CHECKIN_RESOURCE_KINDS.
    #
    # Null/empty falls back to `checkin_training_url`, so nothing regresses for
    # a tenant configured before this field existed. Set with
    # `set_checkin_resources`.
    checkin_resources = models.JSONField(null=True, blank=True)
    # TIME-SHEET-ONLY check-in. The standing link (and any event walk-up code
    # on this tenant) becomes a plain time clock: name + mobile phone, where
    # they are (phone GPS, reverse-geocoded; typed only if location is
    # denied), clock in, clock out, done. No program picker unless the brand
    # really has several, no store-name gate, no recap step, no resources.
    #
    # Tenant-wide rather than per-link on purpose: "is a recap owed for this
    # shift?" is asked from the EVENT (Missing Recaps, recap texts, brand
    # dashboards, digests all start from event.tenant) and the link code that
    # opened an event is never recorded on it. A per-link flag could switch
    # off the recap step but not the chasing. recaps.dismissals reads this so
    # every list, count and reminder that chases a recap skips these shifts.
    # Hours are untouched: they flow to the timesheet / payroll exactly like
    # any web check-in (pending until staff confirm the walk-up).
    # Set with `setup_tenant_checkin --timesheet-only`.
    checkin_timesheet_only = models.BooleanField(default=False)
    # Facts staff write for this brand's ambassadors — ingredients, caffeine,
    # ABV, sizes, talking points, what NOT to say. The product-questions box
    # on the web check-in answers ONLY from this text, the brand's product
    # catalog and its training hub, so this is where a lead puts "how much
    # caffeine is in it" for a BA to find mid-shift. Empty = the box says the
    # lead hasn't added notes yet. See ambassadors/product_qa.py.
    ba_product_notes = models.TextField(blank=True, default="")
    # Brand Kit target MSRP (kept in sync with ExecutiveSnapshotConfig.target_msrp
    # when Brand Kit proposals are approved) and approved shopper FAQs surfaced
    # on BA Store Prep Kit and check-in product Q&A.
    target_msrp = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    shopper_faqs = models.JSONField(default=list, blank=True)
    # The brand's own public website ("https://famusenergy.com"). The
    # product-questions box also answers from a bounded, polite crawl of this
    # site (homepage + product/FAQ/about pages, Shopify products.json), stored
    # in product_knowledge.KnowledgeSource and refreshed weekly. Empty = no
    # crawl. Staff set it on the "BA product notes" card.
    brand_website_url = models.CharField(max_length=300, blank=True, default="")
    # Per-tenant Google Sheet that mirrors the Master Tracker. Set by
    # admins via the front-end "Link Sheet" chip; the "Copy for Sheets"
    # TSV path expects this URL to live somewhere persistent. Storing
    # here (instead of localStorage) means every teammate sees the
    # same link from any device, and Phase 2 sync workers know which
    # sheet to write back to.
    linked_sheet_url = models.URLField(max_length=512, null=True, blank=True)
    # Per-tenant Google Sheet that receives a daily full-refresh dump of
    # every recap's data (one row per recap: event/BA metadata + every
    # custom-template field value, including the demographic breakdowns).
    # Distinct from linked_sheet_url (which mirrors the Master Tracker of
    # Requests) — this is the recap-level "demo data" export the daily
    # cron writes to. The runtime service account
    # (spark-api-new-sa@spark-479222.iam.gserviceaccount.com) needs Editor
    # access on the target sheet. See recaps/recap_sheet_export.py.
    recap_export_sheet_url = models.URLField(max_length=512, null=True, blank=True)
    # When set, the Master-Tracker request mirror (utils/sheets_mirror) writes
    # to THIS worksheet (by name) on linked_sheet_url instead of the
    # spreadsheet's first worksheet. Needed when the live tracker isn't the
    # first tab — e.g. Liquid Death, whose first tab is "backup_MASTER_Tracker".
    # Leave blank to keep the first-worksheet default (Girl Beer + all others).
    master_tracker_tab_name = models.CharField(max_length=128, null=True, blank=True)
    # When True, a NEW Master-Tracker row is inserted at its date-sorted
    # position (descending — newest first, matching LD's schedule) instead of
    # appended at the bottom. Existing rows are never reordered. Only honored
    # when master_tracker_tab_name is set. See utils/sheets_mirror.
    master_tracker_insert_by_date = models.BooleanField(default=False)
    # Column layout the Master-Tracker mirror writes. Blank = Spark's generic
    # 15-column layout (Request UUID, Status, Date, Brand, … Spark Link) keyed
    # by UUID in column A — the default for Girl Beer + everyone. "ld_retail" =
    # Liquid Death's hand-built MASTER_Tracker columns: write ONLY A–I (State,
    # weekday, date, Store Name, Start, End, Address, Notes, SKUs to sample) in
    # their order/format, key Spark's own rows by a UUID stashed in a far-right
    # column, and never touch row 1 or the client's manual columns (J onward:
    # BA Name, Rate, Recap, Email …). See utils/sheets_mirror LD_RETAIL_LAYOUT.
    master_tracker_layout = models.CharField(max_length=32, default="", blank=True)
    # Last Google Sheet mirror attempt for linked_sheet_url — surfaced in
    # admin Settings so ops can see silent append failures without logs.
    linked_sheet_last_sync_at = models.DateTimeField(null=True, blank=True)
    linked_sheet_last_sync_error = models.TextField(null=True, blank=True)
    linked_sheet_last_request_id = models.BigIntegerField(null=True, blank=True)
    # Which worksheet the recap "demo data" export writes into. Null/blank =
    # "Demo Recaps" (the Girl Beer default, which feeds an existing Summary).
    # Liquid Death sets "Spark Recaps" — a dedicated branded raw-recaps tab on
    # its main sheet. See recaps/ld_recaps_export.py / recap_sheet_export.py.
    recap_export_tab_name = models.CharField(max_length=128, null=True, blank=True)
    # When True, the recap export refreshes on every recap save (post_save),
    # not only on the daily cron — so a submitted/edited recap shows up in the
    # sheet right away. Off by default (Girl Beer stays daily). LD = True.
    recap_export_on_submit = models.BooleanField(default=False)
    # When True, the 24h-before and 3h-before AmbassadorJob reminder EMAILS
    # (jobs/tasks.py send_ambassador_job_24h_reminder / _3h_reminder, fired by
    # the ambassador-job-reminders cron) are suppressed for this tenant.
    #
    # Why this exists: the "Send Event Confirmation" tab sends its own 24h/3h
    # emails off EventConfirmation, so a brand using it would have a BA getting
    # two different-looking reminders for the same shift. This is the switch
    # that says "this tenant's shift reminders come from the confirmation tab
    # now". Off by default, so every other brand is unaffected.
    #
    # SCOPE IS EMAIL ONLY. The 15-min-before and 15-min-after-end reminders on
    # that same cron are PUSH notifications with no equivalent in the
    # confirmation tab, so they keep firing — suppressing those would quietly
    # delete a reminder rather than replace it.
    suppress_job_reminder_emails = models.BooleanField(default=False)
    # When set, the recap export ALSO rebuilds a computed "Summary" dashboard
    # tab (KPIs + per-ambassador/date/store/flavor/age) as plain values — no
    # fragile in-sheet formulas. Girl Beer = "Summary". See
    # recaps/girlbeer_summary_export.py.
    recap_summary_tab_name = models.CharField(max_length=128, null=True, blank=True)
    # When set, ALL external (public-form) requests for this tenant route
    # to this user as the assigned RMM/approver, overriding territory
    # logic. Chosen on the Team page. SET_NULL so removing the user from
    # the tenant doesn't break request creation.
    default_external_rmm = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="default_external_rmm_for_tenants",
    )
    # Explicit email addresses that should receive recap-approval emails
    # for this brand, on top of the RMM, the tenant's client-role users,
    # and the original requestor. Lets staff route approved recaps to a
    # brand contact even when that brand has no client-role user set up.
    # Free text (comma/newline/semicolon-separated) — parsed at send time
    # in recaps.mutations._notify_recap_approved_to_rmm_or_clients.
    recap_recipient_emails = models.TextField(
        blank=True,
        default="",
        help_text="Extra email addresses (comma/newline/semicolon-separated) that receive recap-approval emails for this brand, in addition to the RMM, client-role users, and requestor.",
    )
    # People who keep their login on this brand but should NOT be emailed its
    # approved recaps (e.g. a contact who sits on two sister brands and only
    # wants one brand's mail). Applied to every address on the approved-recap
    # email for this brand, however it got there: client user, RMM, the list
    # above or the requestor. Their Spark access is unchanged.
    recap_skip_emails = models.TextField(
        blank=True,
        default="",
        help_text="Emails (comma/newline/semicolon-separated) that never receive this brand's approved-recap email, even if they are a client user, RMM or requestor on it.",
    )
    # Brand-submitted requests (public spark-form + client portal login) land
    # approved — Event materialized like an Approvals click — instead of
    # waiting in Approvals. The approval email then goes to the requestor with
    # `request_approved_cc_emails` on CC in place of the whole-Ignite roll-up.
    # Recaps are untouched: they keep the admin-approval gate. OFF by default.
    auto_approve_requests = models.BooleanField(default=False)
    request_approved_cc_emails = models.TextField(
        blank=True,
        default="",
        help_text="Emails (comma/newline/semicolon-separated) CC'd on this brand's auto-approved request email.",
    )
    # Opt-in switch for the scheduled monthly client performance report
    # (the `send_scheduled_client_reports` cron). SAFE DEFAULT: OFF — a
    # tenant is NEVER emailed a scheduled report until Ignite explicitly
    # flips this on, so deploying the feature mails nobody. The report's
    # recipients reuse `recap_recipient_emails` (the same client contacts
    # the recap-approval emails go to); see `scheduled_report_recipients()`.
    # Public program page (``/program/<token>``). OFF by default: the signed
    # link only resolves while this is on, so switching it off revokes every
    # link that was ever shared for this brand.
    program_share_enabled = models.BooleanField(default=False)
    # Programs where several ambassadors each file a recap for the SAME
    # booth on the same day (roadshows): every recap repeats the booth's
    # totals, so adding recaps up double-counts. When on, roll-ups of recap
    # answers count one recap per store per day. Off by default.
    count_one_recap_per_booth_day = models.BooleanField(default=False)
    # Optional end date for the public link; NULL = no expiry. Past this
    # moment the link behaves exactly like one that was switched off.
    program_share_expires_at = models.DateTimeField(null=True, blank=True)
    # How many times the public page has been opened, and when last. A
    # plain counter — no visitor details are kept.
    program_share_views = models.PositiveIntegerField(default=0)
    program_share_last_viewed_at = models.DateTimeField(null=True, blank=True)
    scheduled_report_enabled = models.BooleanField(
        default=False,
        help_text="When ON, this brand receives an automated monthly performance-report PDF by email (sent to recap_recipient_emails). OFF by default — opt-in only.",
    )
    # Opt-in switch for the WEEKLY client digest (the
    # `send_client_weekly_digest` cron). Its own flag — independent from the
    # monthly report above — so Ignite can roll each out per tenant
    # separately; the digest previously piggybacked on
    # `scheduled_report_enabled`, and the migration copies that value so
    # tenants already receiving it keep receiving it. Recipients reuse
    # `scheduled_report_recipients()`. SAFE DEFAULT: OFF.
    client_weekly_digest_enabled = models.BooleanField(
        default=False,
        help_text="When ON, this brand receives the weekly field-marketing digest email (sent to recap_recipient_emails). OFF by default — opt-in only.",
    )
    # Sibling brands Ignite runs as one program (multi-brand activations,
    # per-brand recap slices, the Compare brands tab). Null = standalone.
    brand_group = models.ForeignKey(
        "tenants.BrandGroup",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tenants",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="tenants_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenants_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    @classmethod
    def active(cls):
        """Tenants that haven't been archived-by-convention.

        Excludes any tenant whose name starts with the "[ARCHIVED]" prefix.
        Use this anywhere a dead client should not surface (tenant pickers,
        client lists, scheduled digests). Call Tenant.objects to include
        archived tenants on purpose (Django admin, explicit single-tenant
        operations).
        """
        return cls.objects.exclude(name__istartswith=ARCHIVED_NAME_PREFIX)

    @property
    def is_archived(self) -> bool:
        """True when this tenant was archived by the "[ARCHIVED]" rename."""
        return (self.name or "").upper().startswith(ARCHIVED_NAME_PREFIX)

    def scheduled_report_recipients(self) -> list[str]:
        """The client email addresses the scheduled monthly report goes to.

        REUSES ``recap_recipient_emails`` (the same client contacts the
        recap-approval emails reach) rather than introducing a second list to
        keep in sync — parsed/deduped via :func:`parse_recipient_emails`.
        Returns ``[]`` when no recipients are configured; the cron uses an
        empty result to SKIP a tenant (no recipients → nothing sent), which —
        combined with ``scheduled_report_enabled`` defaulting to ``False`` —
        is what makes the feature mail nobody until it is explicitly set up.
        """
        return parse_recipient_emails(self.recap_recipient_emails)

    def recap_skip_email_set(self) -> set[str]:
        """Lower-cased addresses left off this brand's approved-recap email."""
        return {e.lower() for e in parse_recipient_emails(self.recap_skip_emails)}


class BaProductQuestion(models.Model):
    """One question an ambassador asked the product-questions box on the web
    check-in, with the answer they got.

    Kept so staff can see what BAs ask and fill the gaps in the brand's
    product notes. Holds nothing about the BA beyond the check-in's own
    event + ambassador link (already stored by check-in itself).
    """

    OUTCOME_ANSWERED = "answered"
    OUTCOME_NOT_IN_NOTES = "not_in_notes"
    OUTCOME_NO_MATERIAL = "no_material"
    OUTCOME_AI_UNAVAILABLE = "ai_unavailable"
    OUTCOME_CHOICES = (
        (OUTCOME_ANSWERED, "Answered from notes"),
        (OUTCOME_NOT_IN_NOTES, "Not in the notes"),
        (OUTCOME_NO_MATERIAL, "No notes yet"),
        (OUTCOME_AI_UNAVAILABLE, "AI unavailable"),
    )

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="ba_product_questions"
    )
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ba_product_questions",
    )
    ambassador = models.ForeignKey(
        "ambassadors.Ambassador",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ba_product_questions",
    )
    question = models.CharField(max_length=300)
    answer = models.TextField(blank=True, default="")
    outcome = models.CharField(max_length=20, choices=OUTCOME_CHOICES)
    # The citation shown under the answer ("From famusenergy.com/products/og-luxe",
    # a document title, or "From <brand> notes"). Empty when not answered.
    source = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["tenant", "-created_at"])]

    def __str__(self) -> str:  # pragma: no cover - debug only
        return f"{self.question[:40]} ({self.outcome})"


class ClientReportSubscription(models.Model):
    """One person's opt-in to a brand's scheduled MONTHLY report email.

    Separate from ``Tenant.recap_recipient_emails`` (the brand-wide client
    contact list an Ignite admin curates, which also drives recap-approval
    email): a brand user can subscribe or unsubscribe THEMSELVES without
    touching who gets approval mail. The monthly cron emails the union of the
    brand-wide list (when ``scheduled_report_enabled``) and these subscribers.
    """

    id = models.BigAutoField(primary_key=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="client_report_subscriptions",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="client_report_subscriptions",
    )
    monthly_report = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "tenant"],
                name="uniq_client_report_subscription_user_tenant",
            )
        ]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"{self.user_id}→{self.tenant_id} monthly={self.monthly_report}"


def monthly_report_subscriber_emails(tenant) -> list[str]:
    """Emails of people who subscribed THEMSELVES to ``tenant``'s monthly
    report and can still see that brand: an active user who is either an
    active member of the tenant (not a distributor login) or Ignite staff.
    Deduped, lower-cased order of first appearance."""
    from events.distributor_scope import hears_about_brand  # lazy: avoid cycles
    from utils.graphql.permissions import user_grants_ignite_admin  # lazy: avoid cycles

    subs = (
        ClientReportSubscription.objects.filter(
            hears_about_brand(),
            tenant=tenant, monthly_report=True, user__is_active=True
        )
        .select_related("user", "user__role")
        .order_by("id")
    )
    member_ids = set(
        TenantedUser.objects.filter(
            tenant=tenant, is_active=True
        ).values_list("user_id", flat=True)
    )
    out: list[str] = []
    seen: set[str] = set()
    for sub in subs:
        user = sub.user
        email = (getattr(user, "email", "") or "").strip()
        if not email:
            continue
        if user.id not in member_ids and not user_grants_ignite_admin(user):
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(email)
    return out


class BrandGroup(models.Model):
    """Tenants Ignite runs together (e.g. brands sold by one parent company).

    Drives the request form's multi-brand selector, per-brand recap slices
    on co-activations, and the Compare brands tab. Membership never grants
    one brand's client users access to another brand's data — that takes
    an explicit :class:`BrandGroupAccess` row (Ignite staff always see it).
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=60, unique=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.name

    def member_tenants(self):
        return Tenant.objects.filter(brand_group_id=self.id).order_by("name", "id")


class BrandGroupAccess(models.Model):
    """Lets one (client) user see a brand group's Compare tab."""

    id = models.BigAutoField(primary_key=True)
    brand_group = models.ForeignKey(
        BrandGroup, on_delete=models.CASCADE, related_name="access_grants"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="brand_group_access",
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="brand_group_access_granted",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["brand_group", "user"], name="uniq_brand_group_access"
            )
        ]


class TenantTheme(models.Model):
    """
    Per-tenant visual theme configuration compatible with DaisyUI.

    The frontend can use `css_variables` directly to construct a theme
    definition or apply CSS custom properties.
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="themes",
    )

    # Optional human-readable / daisyUI theme name
    name = models.CharField(max_length=64, default="default")

    # High-level color scheme hint (e.g. for prefers-color-scheme)
    color_scheme = models.CharField(
        max_length=16,
        choices=[("light", "Light"), ("dark", "Dark")],
        default="dark",
    )

    # Raw DaisyUI-compatible variables
    css_variables = models.JSONField(default=default_tenant_theme)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenant_themes_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenant_themes_updated",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Each tenant may have multiple themes (e.g. light/dark) but only
        # one per color_scheme.
        unique_together = ("tenant", "color_scheme")

    def __str__(self) -> str:
        return f"Theme '{self.name}' ({self.color_scheme}) for tenant {self.tenant_id}"


class Role(models.Model):
    AMBASSADOR_SLUG = "ambassador"
    SPARK_ADMIN_SLUG = "spark-admin"
    CLIENT_SLUG = "client"

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=50, unique=True)
    slug = models.SlugField(max_length=50, unique=True, null=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="role_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="role_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    @property
    async def is_ambassador(self) -> bool:
        return self._is_ambassador

    @property
    async def is_spark_admin(self) -> bool:
        return self._is_spark_admin

    @property
    async def is_client(self) -> bool:
        return self._is_client

    @property
    def _is_spark_admin(self) -> bool:
        return self.slug == Role.SPARK_ADMIN_SLUG

    @property
    def _is_client(self) -> bool:
        return self.slug == Role.CLIENT_SLUG

    @property
    def _is_ambassador(self) -> bool:
        return self.slug == Role.AMBASSADOR_SLUG

    @staticmethod
    async def get_ambassador_role() -> "Role":
        return await sync_to_async(Role.objects.get)(slug=Role.AMBASSADOR_SLUG)

    @staticmethod
    async def get_spark_admin_role() -> "Role":
        return await sync_to_async(Role.objects.get)(slug=Role.SPARK_ADMIN_SLUG)

    @staticmethod
    async def get_client_role() -> "Role":
        return await sync_to_async(Role.objects.get)(slug=Role.CLIENT_SLUG)


class User(AbstractUser):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    image = models.ImageField(upload_to="users/images", null=True)
    role = models.ForeignKey(Role, on_delete=models.RESTRICT, related_name="users")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="user_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="user_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    # Flipped True by admin-created flows (createAmbassadorWithUser
    # with an admin-set temp password). Mobile uses this to force the
    # user through ChangePasswordScreen on first sign-in instead of
    # letting them into the app with a credential the admin chose for
    # them. Cleared on successful changeUserPassword.
    requires_password_change = models.BooleanField(default=False)

    objects = UserManager()

    def __str__(self):
        return self.username

    @property
    def tenant(self) -> Tenant:
        """Get the tenant for the user.

        @TODO: Maybe we should check performance of this property.

        Duplicate membership rows for the same tenant count once; only
        active memberships on two different tenants are ambiguous.

        Returns:
            Tenant: The tenant for the user.
        """
        tenant_ids = set(
            TenantedUser.objects.filter(user=self, is_active=True).values_list(
                "tenant_id", flat=True
            )
        )
        if not tenant_ids:
            raise TenantedUser.DoesNotExist
        if len(tenant_ids) > 1:
            raise TenantedUser.MultipleObjectsReturned
        return Tenant.objects.get(id=tenant_ids.pop())

    def get_tenant(
        self,
        tenant_id: int | None = None,
        tenant_uuid: str | None = None,
    ) -> Tenant | None:
        """Get the tenant for the user by id or uuid.

        @TODO: Maybe we should check performance of this method.
        Maybe we should cache the tenant for the user for the given tenant_id.

        Returns:
            Tenant: The tenant for the user.
        """
        try:
            if not tenant_id and not tenant_uuid:
                return self.tenant

            filters = {
                "user": self,
                "is_active": True,
            }

            if tenant_id:
                filters["tenant_id"] = tenant_id
            if tenant_uuid:
                filters["tenant__uuid"] = tenant_uuid

            membership = (
                TenantedUser.objects.filter(**filters).select_related("tenant").first()
            )
            if membership is None:
                raise TenantedUser.DoesNotExist
            return membership.tenant
        except (Tenant.DoesNotExist, TenantedUser.DoesNotExist):
            raise Tenant.DoesNotExist


class PasswordResetCode(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="password_reset_codes",
    )
    code = models.CharField(max_length=4)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        indexes = [
            models.Index(fields=["user", "code", "is_used", "expires_at"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"Password reset code for {self.user.email}"


class TenantedUser(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        related_name="tenanted_users",
    )
    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, related_name="tenanted_users"
    )
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenanted_users_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenanted_users_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantedUserManager()

    def __str__(self):
        return f"{self.user.username} @ {self.tenant.name}"


class TenantedRole(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, related_name="tenanted_roles"
    )
    role = models.ForeignKey(
        Role, on_delete=models.RESTRICT, related_name="tenanted_roles"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenanted_roles_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="tenanted_roles_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.role.name} @ {self.tenant.name}"


class GoogleCalendarConnection(models.Model):
    """Model to store Google Calendar OAuth connection for users."""

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="google_calendar_connection",
    )

    # Encrypted OAuth tokens
    access_token = models.TextField(null=False)
    refresh_token = models.TextField(null=True)
    token_expiry = models.DateTimeField(null=True)

    calendar_id = models.CharField(max_length=255, default="primary")
    is_active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="google_calendar_connections_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="google_calendar_connections_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Google Calendar: {self.user.username}"

    def get_access_token(self) -> str:
        """Get decrypted access token."""
        from utils.encryption import decrypt_token

        return decrypt_token(self.access_token)

    def set_access_token(self, token: str):
        """Set encrypted access token."""
        from utils.encryption import encrypt_token

        self.access_token = encrypt_token(token)

    def get_refresh_token(self) -> str | None:
        """Get decrypted refresh token."""
        if not self.refresh_token:
            return None
        from utils.encryption import decrypt_token

        return decrypt_token(self.refresh_token)

    def set_refresh_token(self, token: str | None):
        """Set encrypted refresh token."""
        if not token:
            self.refresh_token = None
            return
        from utils.encryption import encrypt_token

        self.refresh_token = encrypt_token(token)


class Insights(models.Model):
    """Model to store AI-generated insights analysis for a tenant."""

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, related_name="insights"
    )
    from_date = models.DateField(null=False)
    to_date = models.DateField(null=False)
    total_feedback_count = models.IntegerField(null=False)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="insights_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="insights_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Insights for {self.tenant.name} ({self.from_date} to {self.to_date})"


class InsightReport(models.Model):
    """Model to store individual insight reports generated by AI analysis."""

    PRIORITY_CHOICES = [
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
    ]

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    insights = models.ForeignKey(
        Insights, on_delete=models.RESTRICT, related_name="reports"
    )
    title = models.CharField(max_length=200, null=False)
    content = models.TextField(null=False)
    priority = models.CharField(
        max_length=10, choices=PRIORITY_CHOICES, default="low", null=False
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="insight_reports_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="insight_reports_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.title} ({self.priority})"


class TenantInsightSnapshot(models.Model):
    """A cached set of proactive "what's notable" AI insights for a tenant.

    Distinct from :class:`Insights` / :class:`InsightReport` (which analyze
    ConsumerFeedback text over a date range): this is the server-side cache
    for the dashboard's PROACTIVE insights — a small list of auto-generated
    headline observations about the client's whole program, surfaced without
    the user asking. Each snapshot is one generation; the newest one younger
    than the read freshness window is served, and a daily cron precomputes a
    fresh snapshot so dashboard reads stay fast (see
    :func:`recaps.tenant_insights.get_or_refresh_tenant_insights`).

    ``items`` is the parsed list of insight dicts straight off the model
    (``{title, detail, sentiment, metric}`` each); it is stored verbatim so
    the GraphQL layer can shape it without a second model table.
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="insight_snapshots"
    )
    generated_at = models.DateTimeField(auto_now_add=True, db_index=True)
    items = models.JSONField(default=list)

    def __str__(self) -> str:
        return f"Insight snapshot for tenant {self.tenant_id} @ {self.generated_at}"


class TenantSentimentSnapshot(models.Model):
    """A cached "What people are saying" consumer-sentiment read for a tenant.

    The AI-backed sibling of :class:`TenantInsightSnapshot` (which caches the
    now-deterministic proactive buckets): this stores the OpenAI-summarized
    consumer sentiment for a tenant's free-text recap feedback — an overall
    sentiment, a one-line summary, the recurring themes, and a few verbatim
    quotes. Older snapshots may also hold ``positive_pct``, a guess
    by the AI that must not be shown. Because the read costs an
    OpenAI call, it is cached here and refreshed at most daily; the newest
    snapshot younger than the read freshness window is served, and a daily cron
    precomputes a fresh one so dashboard reads stay fast (see
    :func:`recaps.tenant_sentiment.get_or_refresh_tenant_sentiment`).

    ``payload`` is the cleaned structured dict straight off
    :func:`recaps.tenant_sentiment.build_tenant_sentiment`
    (``{overall_sentiment, summary, themes, quotes}``), stored
    verbatim so the GraphQL layer can shape it without a second table.
    ``sample_size`` is the number of feedback snippets the summary was built
    from. ``year`` partitions the cache: ``None`` is the all-time snapshot, an
    integer is that calendar year's snapshot (mirrors the ``year`` argument the
    tenant aggregates accept), so per-year and all-time reads never collide.

    NOTE on ``related_name``: :class:`TenantInsightSnapshot` already owns
    ``Tenant.insight_snapshots``; two FKs to ``Tenant`` cannot share one
    reverse accessor (Django ``fields.E304``), so this uses
    ``related_name="sentiment_snapshots"`` to stay distinct (the
    ``TenantGoal.kpi_goals`` lesson).
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="sentiment_snapshots"
    )
    # All-time when null; otherwise the calendar year this snapshot summarizes.
    year = models.IntegerField(null=True, blank=True, db_index=True)
    payload = models.JSONField(default=dict)
    sample_size = models.IntegerField(default=0)
    generated_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self) -> str:
        scope = "all-time" if self.year is None else str(self.year)
        return (
            f"Sentiment snapshot ({scope}) for tenant {self.tenant_id} "
            f"@ {self.generated_at}"
        )


class TenantWeeklyNarration(models.Model):
    """Stored weekly ops paragraph for one tenant.

    Written by the manual ``generate_weekly_narration`` job. Dashboard
    reads this row and does not call the model. ``facts`` is the bucket
    packet the sentences were checked against. ``source`` is ``model``
    when every number in ``body`` was in that packet, otherwise
    ``fallback`` (the bucket sentences themselves).
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="weekly_narrations"
    )
    week_start = models.DateField()
    week_end = models.DateField()
    body = models.TextField()
    facts = models.JSONField(default=dict)
    filed_recaps = models.IntegerField(default=0)
    source = models.CharField(max_length=16, default="fallback")
    generated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "week_start"],
                name="tenants_weekly_narration_tenant_week_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"Weekly narration {self.week_start} for tenant {self.tenant_id}"


class TenantWeeklySummary(models.Model):
    """A written summary of one brand's week, drafted for Ignite staff.

    One row per (tenant, period, first day): a week starting on a Monday,
    or a calendar month, which is drafted as a short email. ``body`` is the generated draft and is
    never changed by an edit; ``edited_body`` holds what staff changed it
    to (blank when untouched). ``facts`` is the packet of numbers and
    comments the draft was written from, all of it from approved recaps.
    Staff can email the finished text via ``sendWeeklyClientSummary``, which
    stamps ``sent_at`` / ``sent_by`` / ``sent_to``.
    """

    STATUS_DRAFT = "draft"
    STATUS_REVIEWED = "reviewed"
    PERIOD_WEEK = "week"
    PERIOD_MONTH = "month"

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="weekly_summaries"
    )
    # "week" (Monday to Sunday) or "month" (a calendar month). For a month,
    # week_start / week_end hold its first and last day.
    period = models.CharField(max_length=8, default=PERIOD_WEEK)
    week_start = models.DateField()
    week_end = models.DateField()
    body = models.TextField()
    edited_body = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, default=STATUS_DRAFT)
    facts = models.JSONField(default=dict)
    generated_at = models.DateTimeField()
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="weekly_summaries_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # Set when staff email the branded summary to brand recipients.
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="weekly_summaries_sent",
    )
    # Deduped recipient list from the last send (audit; empty until sent).
    sent_to = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "period", "week_start"],
                name="tenants_summary_tenant_period_start_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"Weekly summary {self.week_start} for tenant {self.tenant_id}"


class TenantProgramBrief(models.Model):
    """A short program-report brief for one brand and date range.

    ``paragraph``, ``bullets`` and ``quote`` are the generated draft and are
    never changed by an edit. Staff edits live in the ``edited_*`` fields
    when ``has_edit`` is set. ``facts`` is the packet the draft was checked
    against: approved-recap counts, not model arithmetic. A 30- or 90-day
    preset whose dates match that length can be published as soon as every
    number checks out. Any other range stays a draft until Ignite staff mark
    it reviewed. Nothing here is emailed.
    """

    STATUS_DRAFT = "draft"
    STATUS_REVIEWED = "reviewed"

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="program_briefs"
    )
    start_date = models.DateField()
    end_date = models.DateField()
    preset = models.CharField(max_length=16, default="custom")
    paragraph = models.TextField()
    bullets = models.JSONField(default=list)
    quote = models.TextField(blank=True, default="")
    has_edit = models.BooleanField(default=False)
    edited_paragraph = models.TextField(blank=True, default="")
    edited_bullets = models.JSONField(default=list)
    edited_quote = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, default=STATUS_DRAFT)
    facts = models.JSONField(default=dict)
    generated_at = models.DateTimeField()
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="program_briefs_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "start_date", "end_date"],
                name="tenants_program_brief_tenant_window_uniq",
            )
        ]

    def __str__(self) -> str:
        return (
            f"Program brief {self.start_date} to {self.end_date} "
            f"for tenant {self.tenant_id}"
        )


class TenantFeedbackThemes(models.Model):
    """Consumer comments grouped into themes, kept so a page load is a read.

    Keyed by ``source_hash``, a digest of the exact comments the themes were
    built from. A window with the same approved comments reads the same row;
    a newly approved recap with a comment changes the digest, so the themes
    are built again once. ``start_date`` / ``end_date`` record the window of
    the request that last wrote the row.
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="feedback_themes"
    )
    source_hash = models.CharField(max_length=64)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    payload = models.JSONField(default=dict)
    recap_count = models.IntegerField(default=0)
    comment_count = models.IntegerField(default=0)
    generated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "source_hash"],
                name="tenants_feedback_themes_tenant_hash_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"Feedback themes for tenant {self.tenant_id} @ {self.generated_at}"


class TenantCommentInsight(models.Model):
    """What the model tagged in a tenant's approved consumer comments, kept
    so a page load is a read (see :mod:`recaps.comment_insights`).

    ``kind`` is the reading ("competitors", "product_feeling").
    ``source_hash`` is a digest of the exact comments, and of the brand and
    product names they were read against, so the same comments read the
    same row and a newly approved comment builds once more.
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="comment_insights"
    )
    kind = models.CharField(max_length=24)
    source_hash = models.CharField(max_length=64)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    payload = models.JSONField(default=dict)
    generated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "kind", "source_hash"],
                name="tenants_comment_insight_tenant_kind_hash_uniq",
            )
        ]

    def __str__(self) -> str:
        return f"{self.kind} for tenant {self.tenant_id} @ {self.generated_at}"


class Goal(models.Model):
    """
    Per-user, per-tenant, per-year goals (target values only).
    Current values are computed at query time from events and ConsumerEngagements.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(Tenant, on_delete=models.RESTRICT, related_name="goals")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        related_name="goals",
    )
    year = models.IntegerField(null=False)

    # Target values (nullable so only set goals are stored)
    event_target_goal = models.IntegerField(null=True, blank=True)
    consumer_sampling_goal = models.IntegerField(null=True, blank=True)
    brand_awareness_goal = models.FloatField(null=True, blank=True)
    purchase_intent_goal = models.FloatField(null=True, blank=True)
    female_participation_goal = models.FloatField(null=True, blank=True)
    first_time_buyers_goal = models.IntegerField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "user", "year"],
                name="tenants_goal_tenant_user_year_uniq",
            )
        ]

    def __str__(self):
        return f"Goals {self.year} for user {self.user_id} @ tenant {self.tenant_id}"


class UserPreference(models.Model):
    """Per-user Settings preferences, persisted server-side.

    Backs the web Settings page (``SparkSettings.tsx``), which previously
    kept these UI prefs only in ``localStorage`` (under ``@spark.settings.*``)
    so they did not follow the user across devices/browsers. One row per
    user.

    ``prefs`` is a free-form JSON blob (not typed columns) so adding a new
    Settings toggle later needs no migration — the GraphQL layer owns the
    shape. The keys we mirror today (see ``DEFAULT_PREFS``):

    * ``timezone``    — IANA tz string (default ``"America/Chicago"``).
    * ``currency``    — display currency label (default ``"USD ($)"``).
    * ``activations`` — map of activation-type id -> enabled bool
      (default ``{"retail": True, "onprem": True, "event": True}``).

    Reads merge stored values over ``DEFAULT_PREFS`` so a user who has never
    saved — or who is missing a newly added key — still gets sane defaults.
    """

    # Source-of-truth defaults, mirrored from SparkSettings.tsx's
    # localStorage fallbacks. Kept here so both the GraphQL resolver and any
    # future server-side reader agree on the baseline.
    DEFAULT_PREFS: dict = {
        "timezone": "America/Chicago",
        "currency": "USD ($)",
        "activations": {"retail": True, "onprem": True, "event": True},
    }

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="preference",
    )
    prefs = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Preferences for user {self.user_id}"

    def merged(self) -> dict:
        """Stored prefs layered over :attr:`DEFAULT_PREFS`.

        Defaults fill any key the user has never saved (or that was added
        after they last saved), so reads always return a complete object.
        """
        base = dict(self.DEFAULT_PREFS)
        if isinstance(self.prefs, dict):
            base.update(self.prefs)
        return base


class CustomForm(models.Model):
    """A tenant-scoped custom form DEFINITION built in the web Form Builder.

    Backs the web Form Builder page (``SparkFormBuilder.tsx``), which
    previously kept every form definition only in ``localStorage`` (under
    ``@spark.formBuilder/<tenantId>``) — so a cache-clear lost them and they
    never synced across devices or teammates. One row per built form.

    ``schema`` is the whole field-definition blob straight off the builder
    (NOT typed columns) so the builder can grow new field kinds / settings
    without a backend migration each time — the front-end owns the shape.
    Today the builder stores (see ``FormDef`` in ``SparkFormBuilder.tsx``):

    * ``description`` (str) — what the form is for.
    * ``internal`` (bool) — publish to the internal ``/requests/create`` queue.
    * ``external`` (bool) — publish to the public ``/spark-form/<slug>`` link.
    * ``fields`` (list) — ordered field defs, each
      ``{id, label, kind, required, helpText?, options?}`` where ``kind`` is
      one of text/longtext/number/email/date/time/select/checkbox/file and
      ``options`` is the choice list for ``select``.

    The builder's own ``id`` / ``name`` / ``updatedAt`` map onto this row's
    ``pk`` / :attr:`name` / :attr:`updated_at`; everything else lives in
    ``schema`` verbatim, so a saved blob round-trips through the GraphQL layer
    unchanged. SUBMISSIONS (people filling out a published form) are a
    separate, future concern — this model persists DEFINITIONS only.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="custom_forms",
    )
    name = models.CharField(max_length=255)
    # The whole builder field-definition blob (description, internal/external
    # flags, ordered fields). Free-form so the builder can evolve without a
    # migration; the GraphQL layer / front-end own the shape.
    schema = models.JSONField(default=dict, blank=True)
    # Whether this definition has been published (made available to the
    # internal/external request surfaces). Defaults False — a freshly built
    # form is a draft until explicitly published.
    is_published = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="custom_forms_created",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Newest-first is the builder's grid order (it prepends new forms).
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["tenant", "-updated_at"]),
        ]

    def __str__(self) -> str:
        return f"CustomForm '{self.name}' @ tenant {self.tenant_id}"


class SupportTicket(models.Model):
    """A support request submitted from the web Help page (``SparkHelp.tsx``).

    Backs the Help page's "How can we help?" form. Previously that page was
    fully static (FAQs + mailto links); this captures the request as a row so
    nothing relies on a user actually opening their mail client, and so we keep
    a record. On create, the ``createSupportTicket`` mutation also notifies the
    Ignite team by REUSING the same recipient resolution the request-approval
    email uses (``events/mutations.py`` — ``IGNITE_REVIEW_CC`` + active
    spark-admins + ``REQUEST_REVIEW_COPY_EMAILS``).

    ``tenant`` is nullable: a signed-in user without a bound tenant can still
    file a ticket (we just notify Ignite without a brand name). ``created_by``
    is the authenticated submitter; ``SET_NULL`` so deleting a user doesn't
    erase the support history.
    """

    # Category choices — kept loose (a plain CharField with choices for the
    # admin) so the front-end can offer a dropdown without a migration per new
    # bucket. Defaults to "other" when the form omits it.
    CATEGORY_QUESTION = "question"
    CATEGORY_BUG = "bug"
    CATEGORY_BILLING = "billing"
    CATEGORY_OTHER = "other"
    CATEGORY_CHOICES = [
        (CATEGORY_QUESTION, "Question"),
        (CATEGORY_BUG, "Bug"),
        (CATEGORY_BILLING, "Billing"),
        (CATEGORY_OTHER, "Other"),
    ]

    # Status lifecycle — "open" on create; "closed"/"resolved" are for a future
    # admin triage surface. Loose CharField for the same reason as category.
    STATUS_OPEN = "open"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_OPEN, "Open"),
        (STATUS_CLOSED, "Closed"),
    ]

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="support_tickets",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="support_tickets_created",
    )
    subject = models.CharField(max_length=255)
    body = models.TextField()
    category = models.CharField(
        max_length=32,
        choices=CATEGORY_CHOICES,
        default=CATEGORY_OTHER,
        blank=True,
    )
    status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default=STATUS_OPEN,
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Newest-first for an admin triage list.
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["tenant", "-created_at"]),
            models.Index(fields=["status", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"SupportTicket #{self.pk} '{self.subject}' @ tenant {self.tenant_id}"


class TenantGoal(models.Model):
    """Per-CLIENT (tenant-level), per-year KPI targets for the headline KPIs.

    The client-level sibling of :class:`Goal` (which stores per-USER targets
    for the team dashboard). One row per (tenant, year) holds the brand's
    annual targets for the four headline KPIs the report surface tracks.
    Pace-to-goal is computed at query time by comparing each target against
    the live actuals from
    :func:`recaps.tenant_overview.tenant_kpi_totals` (year-filtered), so no
    "current" value is stored here.

    NOTE on ``related_name``: the spec asked for ``related_name="goals"``,
    but :class:`Goal` already owns ``Tenant.goals`` (its per-user reverse
    accessor). Two FKs to ``Tenant`` cannot share one reverse accessor
    (Django ``fields.E304``), so this uses ``related_name="kpi_goals"`` to
    keep ``manage.py check`` green while leaving the existing per-user
    ``Goal`` accessor untouched.
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="kpi_goals",
    )
    year = models.IntegerField()

    # Annual targets for the four headline KPIs (0 = no target set). These
    # mirror the like-named fields on
    # :class:`recaps.tenant_overview.TenantKpiTotals`, which supplies the
    # matching "current" actuals at query time.
    target_consumers_reached = models.IntegerField(default=0)
    target_samples_distributed = models.IntegerField(default=0)
    target_products_sold = models.IntegerField(default=0)
    target_total_engagements = models.IntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("tenant", "year")

    def __str__(self) -> str:
        return f"KPI goals {self.year} @ tenant {self.tenant_id}"


class NotificationPreference(models.Model):
    """One person's choice to stop (or resume) an optional email category.

    Opt-OUT: no row means the person gets the email, exactly as before this
    model existed. A row with ``email_enabled=False`` mutes that category for
    that person only. Categories and what they cover live in
    ``utils.notification_prefs`` — account, sign-in and shift emails are not
    categories and can never be muted.
    """

    id = models.BigAutoField(primary_key=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preferences",
    )
    category = models.CharField(max_length=40)
    email_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "category"],
                name="uniq_notification_preference_user_category",
            )
        ]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"{self.user_id}:{self.category}={self.email_enabled}"


class BrandKitProposal(models.Model):
    """Client-proposed Brand Kit update awaiting Ignite admin review.

    Never overwrites live Tenant / Store Prep Kit / Product Q&A fields until
    an Ignite admin approves it via ``reviewBrandKitProposal``.
    """

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_DECLINED = "declined"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_DECLINED, "Declined"),
    ]

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="brand_kit_proposals",
    )
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    proposed_talking_points = models.TextField(null=True, blank=True)
    proposed_shopper_faqs = models.JSONField(null=True, blank=True)
    proposed_target_msrp = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    clear_target_msrp = models.BooleanField(default=False)
    proposed_prep_links = models.JSONField(null=True, blank=True)
    summary_note = models.CharField(max_length=500, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="brand_kit_proposals_created",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="brand_kit_proposals_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["tenant", "status", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"BrandKitProposal #{self.pk} ({self.status}) @ tenant {self.tenant_id}"
