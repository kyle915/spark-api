"""Aggregation engine for the per-Request "Client Campaign Report".

A campaign report rolls up everything that happened under one
:class:`events.models.Request` (a brand's activation program) into a
single client-facing deliverable: headline KPIs, the event roster, a
photo gallery, the BA roster, and a handful of consumer quotes.

It is READ-ONLY — no model, no migration, pure aggregation over the
existing recap tables. It must handle BOTH recap shapes:

* **Legacy recaps** (:class:`recaps.models.Recap`) — KPIs live in typed
  columns (``total_engagements``, ``products_sold``,
  ``total_cans_sold`` …) plus a one-row ``consumer_engagements`` child
  (``total_consumer``, ``first_time_consumers`` …) and
  ``product_samples`` quantities.
* **Custom-template recaps** (:class:`recaps.models.CustomRecap`) — most
  KPIs live as free-text ``CustomFieldValue`` rows keyed by the custom
  field NAME. We mirror the exact label/parse rules the rest of the app
  uses (``recaps.types._sold_units_from_fields`` /
  ``_consumers_sampled_from_fields`` and ``recaps.pdf._custom_engagement_totals``)
  so the report's numbers match the recap cards, dashboard, and the
  existing multi-recap PDF byte-for-byte.

The single entry point is :func:`build_campaign_report`, which returns a
plain :class:`CampaignReportData` dataclass. The GraphQL resolver, the
public REST views, and the PDF builder all consume that one dataclass so
the three surfaces never drift.

Everything here is synchronous Django ORM — callers that live in the
async request loop (the GraphQL resolver, the share-token surfaces) wrap
the call in ``sync_to_async``.
"""

from __future__ import annotations

from utils.text_clip import clip_words
import re
import uuid
from dataclasses import dataclass, field

from events.market import tidy_city
from events.models import Request
from recaps.shared_answers import is_private_label
from recaps.types import (
    _consumers_sampled_from_fields,
    _is_image_url,
    _is_paperwork_file,
    _samples_given_from_fields,
    _sold_unit_lines,
)
from utils.gcs import public_url
from utils.stored_links import recap_file_key

# Cap the photo gallery so a 200-event campaign with thousands of recap
# files doesn't render a 400-page PDF / a multi-MB JSON payload. The web
# report shows a gallery preview; deeper drill-down lives on the recap
# detail pages.
MAX_PHOTOS = 60

# Cap the highlight quotes — a "best of" reel, not every comment.
MAX_HIGHLIGHTS = 15

# A consumer-feedback blob can be a paragraph or a single sentence. Trim
# absurdly long entries so one rambling note doesn't dominate the section.
MAX_QUOTE_CHARS = 400


# ---------------------------------------------------------------------------
# Plain data containers. Deliberately framework-free (no Strawberry /
# Django types) so the same objects feed GraphQL, JSON, and the PDF.
# ---------------------------------------------------------------------------
@dataclass
class CampaignReportKpis:
    events: int = 0
    recaps: int = 0
    consumers_reached: int = 0
    samples_distributed: int = 0
    products_sold: int = 0
    cans_sold: int = 0
    packs_sold: int = 0
    total_engagements: int = 0
    first_time_consumers: int = 0
    brand_aware_consumers: int = 0
    willing_to_purchase: int = 0


# Plausibility thresholds for a SINGLE event's parsed KPIs. Shared by the
# submit-time guard (recaps.mutations, fires the moment a recap is filed)
# and the weekly audit (audit_recap_data_health) so both judge "suspect
# numbers" identically. Single source of truth — do NOT duplicate the rules.
DEFAULT_MAX_CONSUMERS = 1000
DEFAULT_MAX_UNITS = 5000


def implausibility_reasons(
    kpis: CampaignReportKpis,
    *,
    max_consumers: int = DEFAULT_MAX_CONSUMERS,
    max_units: int = DEFAULT_MAX_UNITS,
) -> list[str]:
    """Human-readable reasons the parsed KPIs can't be right for one event
    (empty list = looks fine). Catches the failure modes from the SHB
    digit-mash incident: impossible conversion, or counts far above what a
    single sampling event could produce."""
    reasons: list[str] = []
    if kpis.consumers_reached and kpis.willing_to_purchase > kpis.consumers_reached:
        reasons.append(
            f"conversion >100% (willing {kpis.willing_to_purchase} > "
            f"consumers {kpis.consumers_reached})"
        )
    if kpis.consumers_reached > max_consumers:
        reasons.append(f"consumers {kpis.consumers_reached} > {max_consumers}")
    if kpis.cans_sold > max_units:
        reasons.append(f"cans {kpis.cans_sold} > {max_units}")
    if kpis.packs_sold > max_units:
        reasons.append(f"packs {kpis.packs_sold} > {max_units}")
    return reasons


@dataclass
class CampaignReportPhoto:
    url: str
    caption: str | None = None


@dataclass
class CampaignReportEventRow:
    id: str
    name: str | None
    date: str | None
    location_name: str | None
    city: str | None
    state: str | None
    coordinates: str | None
    recap_count: int = 0


@dataclass
class CampaignReportBa:
    name: str
    is_external: bool
    event_count: int


@dataclass
class CampaignReportQuote:
    text: str
    source: str | None = None


@dataclass
class CampaignReportRebates:
    submitted: int = 0
    validated: int = 0
    paid: int = 0
    rebate_paid: float = 0.0
    rebate_committed: float = 0.0
    receipt_purchase_total: float = 0.0
    redemption_rate_pct: float | None = None


@dataclass
class CampaignReportData:
    request_id: int
    brand_name: str
    title: str
    date_range: str | None
    generated_at: str
    kpis: CampaignReportKpis = field(default_factory=CampaignReportKpis)
    events: list[CampaignReportEventRow] = field(default_factory=list)
    photos: list[CampaignReportPhoto] = field(default_factory=list)
    ambassadors: list[CampaignReportBa] = field(default_factory=list)
    highlights: list[CampaignReportQuote] = field(default_factory=list)
    rebates: CampaignReportRebates | None = None
    brand: dict | None = None


# ---------------------------------------------------------------------------
# Custom-field KPI extraction. Mirrors recaps.pdf._custom_engagement_totals
# label matching + recaps.types._sold_units_from_fields / _consumers_sampled
# so the report agrees with the recap cards, dashboard, and multi-recap PDF.
# ---------------------------------------------------------------------------
def _custom_field_pairs(
    custom_recap, confirmed: dict | None = None
) -> list[tuple[str | None, str | None]]:
    """(field_name, value) pairs for a CustomRecap's CustomFieldValue rows.

    A name carries staff's confirmed metric when there is one
    (:mod:`recaps.metric_mapping`), so the matchers count a confirmed field
    whatever it is called. ``confirmed`` is the map a caller folding many
    recaps loads once; left out, it is loaded for this recap's fields.
    """
    from recaps import metric_mapping

    return metric_mapping.tagged_pairs(
        _all(custom_recap, "custom_field_value"), confirmed
    )


def _leading_int(value) -> int | None:
    """The count in a recap answer ('70', '70 cans', '1,234', '~30'), or
    None. One reader for every recap number: :func:`recaps.numbers.parse_count`."""
    from recaps.numbers import parse_count

    return parse_count(value)

def _custom_engagement_totals(pairs) -> dict[str, int]:
    """Map a custom recap's free-text engagement fields onto the four
    consumer metrics by label. Same matching as
    ``recaps.pdf._custom_engagement_totals``.
    """
    from recaps.types import _engagement_totals_from_field_pairs

    return _engagement_totals_from_field_pairs(pairs)


def _confirmed_metrics_for(tenant_id) -> dict:
    """Staff-confirmed field metrics for one tenant; ``{}`` on any failure,
    which leaves every field on the wording match."""
    if tenant_id is None:
        return {}
    try:
        from recaps import metric_mapping

        return metric_mapping.confirmed_metrics(tenant_id=tenant_id)
    except Exception:
        return {}


def _all(obj, attr: str) -> list:
    """Materialize a related manager / iterable to a list, tolerating both
    a prefetched reverse manager (``.all()``) and a plain list.
    """
    relation = getattr(obj, attr, None)
    if relation is None:
        return []
    if hasattr(relation, "all"):
        return list(relation.all())
    return list(relation)


# ---------------------------------------------------------------------------
# Per-recap KPI rollups.
# ---------------------------------------------------------------------------
def _accumulate_legacy(recap, kpis: CampaignReportKpis) -> None:
    """Fold one legacy :class:`recaps.models.Recap` into the KPI totals."""
    kpis.total_engagements += int(getattr(recap, "total_engagements", 0) or 0)
    kpis.products_sold += int(getattr(recap, "products_sold", 0) or 0)
    kpis.cans_sold += int(getattr(recap, "total_cans_sold", 0) or 0)
    kpis.packs_sold += int(getattr(recap, "total_packs_sold", 0) or 0)

    engagements = _all(recap, "consumer_engagements")
    if engagements:
        eng = engagements[0]
        kpis.consumers_reached += int(getattr(eng, "total_consumer", 0) or 0)
        kpis.first_time_consumers += int(
            getattr(eng, "first_time_consumers", 0) or 0
        )
        kpis.brand_aware_consumers += int(
            getattr(eng, "brand_aware_consumers", 0) or 0
        )
        kpis.willing_to_purchase += int(
            getattr(eng, "willing_to_purchase_consumers", 0) or 0
        )

    for sample in _all(recap, "product_samples"):
        kpis.samples_distributed += int(getattr(sample, "quantity", 0) or 0)


def _accumulate_custom(
    custom_recap, kpis: CampaignReportKpis, confirmed: dict | None = None
) -> None:
    """Fold one :class:`recaps.models.CustomRecap` into the KPI totals.

    ``total_engagements`` is a typed column on CustomRecap. The four
    consumer numbers + sold units come from the free-text CustomFieldValue
    rows (label-matched, parsed).     ``samplesDistributed`` prefers the free-text "Total Samples Given Out"
    headline, then structured ``custom_recap_product_sample`` quantities,
    then the "consumers sampled" custom field.
    """
    kpis.total_engagements += int(getattr(custom_recap, "total_engagements", 0) or 0)

    from recaps import metric_mapping

    pairs = _custom_field_pairs(custom_recap, confirmed)

    eng = _custom_engagement_totals(pairs)
    consumers_sampled = _consumers_sampled_from_fields(pairs)
    # consumersReached: the "consumers sampled" headline if present, else
    # the label-matched total_consumer (same value in practice; the
    # explicit helper guards templates that name the field differently).
    kpis.consumers_reached += int(
        consumers_sampled
        if consumers_sampled is not None
        else eng["total_consumer"]
    )
    kpis.first_time_consumers += int(eng["first_time_consumers"])
    kpis.brand_aware_consumers += int(eng["brand_aware_consumers"])
    kpis.willing_to_purchase += int(eng["willing_to_purchase_consumers"])

    # Sold units from _sold_unit_lines (shared with sales_program_metrics and
    # _custom_kpis_window) so inventory/remaining/giveaway/rollup fields never
    # inflate cansSold or packsSold.
    sold_lines = _sold_unit_lines(pairs)
    if sold_lines:
        kpis.products_sold += sum(count for _, count in sold_lines)
        for name, count in sold_lines:
            decided = metric_mapping.confirmed_metric_of(name)
            if decided is not None:
                # Staff confirmed this field: singles and packs by that
                # confirmation, never by the word "can" or "pack" in its label.
                if decided == metric_mapping.UNITS_SOLD_SINGLE:
                    kpis.cans_sold += count
                elif decided == metric_mapping.UNITS_SOLD_PACK:
                    kpis.packs_sold += count
            elif re.search(r"\bcans?\b", name, re.IGNORECASE):
                kpis.cans_sold += count
            elif re.search(r"\bpacks?\b", name, re.IGNORECASE):
                kpis.packs_sold += count

    structured_samples = sum(
        int(getattr(s, "quantity", 0) or 0)
        for s in _all(custom_recap, "custom_recap_product_sample")
    )
    samples_given = _samples_given_from_fields(pairs)
    if samples_given is not None:
        # Free-text "Total Samples Given Out" headline (Girl Beer) wins
        # over leftover SKU rows on CustomRecapProductSample.
        kpis.samples_distributed += int(samples_given)
    elif structured_samples:
        kpis.samples_distributed += structured_samples
    elif consumers_sampled is not None:
        kpis.samples_distributed += int(consumers_sampled)


# ---------------------------------------------------------------------------
# Photo gallery — public URLs for recap file blobs (legacy + custom).
# Mirrors RecapFile.file_url / CustomRecapFile.url_str + hero-image isImage.
# ---------------------------------------------------------------------------
def _file_public_url(file_obj, attr: str) -> str | None:
    """Resolve a FileField blob to a public URL (no signing, no GCS I/O)."""
    field_file = getattr(file_obj, attr, None)
    if not field_file:
        return None
    try:
        blob = field_file.name
    except Exception:
        blob = str(field_file)
    return public_url(recap_file_key(blob))


def _collect_photos(legacy_recaps, custom_recaps) -> list[CampaignReportPhoto]:
    """Image-typed recap files across every recap, capped at MAX_PHOTOS.

    The report opens on the first one, so blurry, dark or tiny photos go to
    the end and receipts and other paperwork after those
    (``recaps/photo_rank.py``). The rest keep the order they were filed in.

    Only browser-renderable image URLs are kept (jpg/jpeg/png/webp/gif) —
    the same ``isImage`` rule the recap hero-image picker uses — so the
    gallery never points an ``<img>`` at a PDF or a HEIC the browser can't
    decode.
    """
    from recaps.photo_rank import RANK_NEVER, RANK_NEUTRAL, rank_of

    ranked: list[tuple[int, CampaignReportPhoto]] = []

    def _emit(files, attr: str, caption: str | None):
        for f in files:
            url = _file_public_url(f, attr)
            if url and _is_image_url(url):
                rank = RANK_NEVER if _is_paperwork_file(f) else rank_of(f)
                ranked.append(
                    (
                        max(rank, RANK_NEUTRAL),
                        CampaignReportPhoto(url=url, caption=caption),
                    )
                )

    for recap in legacy_recaps:
        ev = getattr(recap, "event", None)
        _emit(_all(recap, "recap_files"), "file", getattr(ev, "name", None))
    for custom_recap in custom_recaps:
        ev = getattr(custom_recap, "event", None)
        _emit(
            _all(custom_recap, "custom_recap_files"),
            "url",
            getattr(ev, "name", None),
        )
    ranked.sort(key=lambda item: item[0])
    return [photo for _rank, photo in ranked[:MAX_PHOTOS]]


# ---------------------------------------------------------------------------
# BA roster — real Spark ambassadors + external typed names, with the
# number of distinct events each worked under this request.
# ---------------------------------------------------------------------------
def _ba_display_name(ambassador) -> str:
    user = getattr(ambassador, "user", None)
    if user is not None:
        full = " ".join(
            filter(
                None,
                [
                    (getattr(user, "first_name", "") or "").strip(),
                    (getattr(user, "last_name", "") or "").strip(),
                ],
            )
        ).strip()
        if full:
            return full
        email = getattr(user, "email", None)
        if email:
            return email
    return "(ambassador)"


def _collect_ambassadors(
    legacy_recaps, custom_recaps, *, short_names: bool = False
) -> list[CampaignReportBa]:
    """Roster of BAs credited on this campaign's recaps.

    A real Spark Ambassador FK takes precedence; when it's null we fall
    back to the free-text ``external_ba_name`` (flagged ``isExternal``) —
    same display rule the recap PDF uses. ``eventCount`` is the number of
    distinct events the BA filed a recap for under this request.

    ``short_names`` is for reports a brand reads: "First L.", never an email.
    """
    from utils.graphql.ba_privacy import short_ba_name, short_ba_user_name

    # key -> {"name", "is_external", "event_ids": set}
    roster: dict[str, dict] = {}

    def _credit(ambassador, external_name, event_id):
        if ambassador is not None:
            key = f"ba:{ambassador.id}"
            name = (
                short_ba_user_name(getattr(ambassador, "user", None))
                if short_names
                else _ba_display_name(ambassador)
            )
            is_external = False
        else:
            name = (external_name or "").strip()
            if not name:
                return
            key = f"ext:{name.lower()}"
            is_external = True
            if short_names:
                name = short_ba_name(name)
        name = name or "(ambassador)"
        entry = roster.setdefault(
            key, {"name": name, "is_external": is_external, "event_ids": set()}
        )
        if event_id is not None:
            entry["event_ids"].add(event_id)

    for recap in legacy_recaps:
        _credit(
            getattr(recap, "ambassador", None),
            getattr(recap, "external_ba_name", None),
            getattr(recap, "event_id", None),
        )
    for custom_recap in custom_recaps:
        _credit(
            getattr(custom_recap, "ambassador", None),
            getattr(custom_recap, "external_ba_name", None),
            getattr(custom_recap, "event_id", None),
        )

    rows = [
        CampaignReportBa(
            name=entry["name"],
            is_external=entry["is_external"],
            event_count=len(entry["event_ids"]),
        )
        for entry in roster.values()
    ]
    # Most-active first, then alphabetical for stable ties.
    rows.sort(key=lambda r: (-r.event_count, r.name.lower()))
    return rows


# ---------------------------------------------------------------------------
# Highlights — consumer quotes / positive stories pulled from recaps.
# ---------------------------------------------------------------------------
def _clean_quote(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = " ".join(str(text).split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_QUOTE_CHARS:
        cleaned = clip_words(cleaned, MAX_QUOTE_CHARS)
    return cleaned


def _collect_highlights(legacy_recaps, custom_recaps) -> list[CampaignReportQuote]:
    """Consumer quotes + positive stories, capped at MAX_HIGHLIGHTS.

    Legacy recaps store these on ``consumer_feedback`` (``quotes`` /
    ``positive_stories``). Custom recaps keep them as free-text custom
    fields whose NAME mentions "quote", "story", "highlight", "feedback",
    or "testimonial". Dedupes on the cleaned text and attributes each to
    its event name.
    """
    out: list[CampaignReportQuote] = []
    seen: set[str] = set()

    def _add(text: str | None, source: str | None):
        if len(out) >= MAX_HIGHLIGHTS:
            return
        cleaned = _clean_quote(text)
        if not cleaned:
            return
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        out.append(CampaignReportQuote(text=cleaned, source=source or None))

    for recap in legacy_recaps:
        if len(out) >= MAX_HIGHLIGHTS:
            break
        ev = getattr(recap, "event", None)
        source = getattr(ev, "name", None)
        for feedback in _all(recap, "consumer_feedback"):
            _add(getattr(feedback, "quotes", None), source)
            _add(getattr(feedback, "positive_stories", None), source)

    quote_name_re = re.compile(
        r"quote|story|stories|highlight|feedback|testimonial", re.IGNORECASE
    )
    for custom_recap in custom_recaps:
        if len(out) >= MAX_HIGHLIGHTS:
            break
        ev = getattr(custom_recap, "event", None)
        source = getattr(ev, "name", None)
        # Quotes only: no metric is read here, so no mapping is loaded.
        for name, value in _custom_field_pairs(custom_recap, {}):
            if name and quote_name_re.search(name) and not is_private_label(name):
                _add(value, source)

    return out


# ---------------------------------------------------------------------------
# Event roster + date range.
# ---------------------------------------------------------------------------
def _event_row(event, recap_count: int) -> CampaignReportEventRow:
    city = tidy_city(getattr(getattr(event, "location", None), "name", None)) or None
    state = getattr(event, "state", None)
    coordinates = getattr(event, "coordinates", None)
    coord_str = None
    if coordinates and len(coordinates) >= 2:
        coord_str = f"{coordinates[0]},{coordinates[1]}"
    date_val = getattr(event, "date", None)
    return CampaignReportEventRow(
        id=str(event.id),
        name=getattr(event, "name", None),
        date=date_val.isoformat() if date_val else None,
        location_name=city,
        city=city,
        state=getattr(state, "name", None) if state else None,
        coordinates=coord_str,
        recap_count=recap_count,
    )


def _format_date_range(events) -> str | None:
    """"Apr 1 – Apr 30, 2026"-style label over the events' min/max date."""
    dates = [getattr(e, "date", None) for e in events]
    dates = [d for d in dates if d]
    if not dates:
        return None
    lo, hi = min(dates), max(dates)
    if lo.date() == hi.date():
        return lo.strftime("%b %-d, %Y")
    if lo.year == hi.year:
        return f"{lo.strftime('%b %-d')} – {hi.strftime('%b %-d, %Y')}"
    return f"{lo.strftime('%b %-d, %Y')} – {hi.strftime('%b %-d, %Y')}"


# ---------------------------------------------------------------------------
# Queryset + entry point.
# ---------------------------------------------------------------------------
def report_request_queryset():
    """Base Request queryset with every relation the report walks.

    Excludes soft-deleted requests (matches the standard requests
    resolver) and prefetches the events + both recap trees + their child
    rows so the whole report renders without an N+1 over a multi-event
    campaign. Mirrors the prefetch posture of the ``requests`` resolver,
    extended with the recap children the aggregation reads.
    """
    from django.db.models import Prefetch

    from recaps.models import CustomRecapFile
    from recaps.photo_rank import with_feature_rank

    return (
        Request.objects.filter(deleted_at__isnull=True)
        .select_related("tenant")
        .prefetch_related(
            "tenant__themes",
            "event_set",
            "event_set__location",
            "event_set__state",
            # Legacy recaps + their KPI children.
            "event_set__recaps",
            "event_set__recaps__consumer_engagements",
            "event_set__recaps__product_samples",
            "event_set__recaps__consumer_feedback",
            "event_set__recaps__recap_files__file_recap_category",
            "event_set__recaps__ambassador__user",
            # Custom-template recaps + their KPI children.
            "event_set__custom_recap",
            "event_set__custom_recap__custom_field_value__custom_field",
            "event_set__custom_recap__custom_recap_product_sample",
            # Ranked, and without the photos held back from every gallery.
            Prefetch(
                "event_set__custom_recap__custom_recap_files",
                queryset=with_feature_rank(
                    CustomRecapFile.objects.select_related("file_recap_category")
                )
                .exclude(library_tag__status="excluded")
                .order_by("id"),
            ),
            "event_set__custom_recap__ambassador__user",
        )
    )


def get_report_request(request_id, tenant_id: int | None = None):
    """Fetch one Request for the report, optionally tenant-scoped.

    ``request_id`` may be the request's UUID (the handle the web app routes
    by — what the admin report view passes) OR its numeric pk (what the
    signed share token carries). Returns ``None`` when the request doesn't
    exist or is out of the caller's tenant scope (``tenant_id`` set +
    mismatch) — the resolver and public surfaces translate that to a
    not-found response.
    """
    qs = report_request_queryset()
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    raw = str(request_id).strip()
    try:
        uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        # Not a uuid → treat it as a numeric pk.
        try:
            return qs.filter(id=int(raw)).first()
        except (ValueError, TypeError):
            return None
    return qs.filter(uuid=raw).first()


def _client_visible(recap) -> bool:
    """Approved and not archived: the bar for anything a client is shown."""
    return bool(getattr(recap, "approved", False)) and not getattr(
        recap, "archived_at", None
    )


def build_campaign_report(
    request_obj: Request, *, generated_at: str, approved_only: bool = False
) -> CampaignReportData:
    """Aggregate one Request into a :class:`CampaignReportData`.

    ``request_obj`` should come from :func:`report_request_queryset` (or an
    equivalently prefetched queryset) so this runs without per-row queries.
    ``generated_at`` is passed in (ISO-8601) so the caller controls the
    clock — keeps the function pure and deterministic in tests.

    ``approved_only`` drops every recap that is not approved or is archived
    before anything is counted or quoted. The AI summary and Q&A pass it for
    brand users, so a needs-review recap never reaches the model for them.
    It is the client view, so ambassadors are listed as "First L." too.
    """
    events = sorted(
        _all(request_obj, "event_set"),
        key=lambda e: (getattr(e, "date", None) is None, getattr(e, "date", None) or 0),
    )

    kpis = CampaignReportKpis()
    kpis.events = len(events)

    legacy_recaps: list = []
    custom_recaps: list = []
    event_rows: list[CampaignReportEventRow] = []

    for event in events:
        ev_legacy = _all(event, "recaps")
        ev_custom = _all(event, "custom_recap")
        if approved_only:
            ev_legacy = [r for r in ev_legacy if _client_visible(r)]
            ev_custom = [r for r in ev_custom if _client_visible(r)]
        legacy_recaps.extend(ev_legacy)
        custom_recaps.extend(ev_custom)
        event_rows.append(_event_row(event, len(ev_legacy) + len(ev_custom)))

    # 3rd-party / agency recaps keep their photos + quotes in the report but
    # never add to the KPI totals.
    counted_custom = [
        r for r in custom_recaps if not getattr(r, "exclude_from_aggregates", False)
    ]
    kpis.recaps = len(legacy_recaps) + len(counted_custom)
    for recap in legacy_recaps:
        _accumulate_legacy(recap, kpis)
    confirmed = _confirmed_metrics_for(getattr(request_obj, "tenant_id", None))
    for custom_recap in counted_custom:
        _accumulate_custom(custom_recap, kpis, confirmed)

    tenant = getattr(request_obj, "tenant", None)
    brand_name = getattr(tenant, "name", None) or ""
    brand_payload: dict | None = None
    if tenant is not None:
        from recaps.share_render import tenant_brand_payload

        brand_payload = tenant_brand_payload(tenant)

    rebates_summary: CampaignReportRebates | None = None
    event_ids = [ev.id for ev in events if getattr(ev, "id", None)]
    if event_ids and getattr(request_obj, "tenant_id", None):
        try:
            from decimal import Decimal as _Dec
            from django.db.models import Count as _Count, Q as _Q, Sum as _Sum
            from django.db.models.functions import Coalesce as _Coalesce
            from receipts.models import ConsumerReceipt

            agg = ConsumerReceipt.objects.filter(
                tenant_id=request_obj.tenant_id, event_id__in=event_ids
            ).aggregate(
                submitted=_Count("id"),
                validated=_Count(
                    "id", filter=_Q(status=ConsumerReceipt.STATUS_VALIDATED)
                ),
                paid=_Count(
                    "id",
                    filter=_Q(
                        status=ConsumerReceipt.STATUS_VALIDATED,
                        paid_at__isnull=False,
                    ),
                ),
                rebate_paid=_Sum(
                    "reward_amount",
                    filter=_Q(
                        status=ConsumerReceipt.STATUS_VALIDATED,
                        paid_at__isnull=False,
                    ),
                ),
                rebate_committed=_Sum(
                    "reward_amount",
                    filter=_Q(status=ConsumerReceipt.STATUS_VALIDATED),
                ),
                purchase_total=_Sum(_Coalesce("ocr_amount", "amount")),
            )
            sub_c = int(agg.get("submitted") or 0)
            if sub_c > 0:
                val_c = int(agg.get("validated") or 0)
                rebates_summary = CampaignReportRebates(
                    submitted=sub_c,
                    validated=val_c,
                    paid=int(agg.get("paid") or 0),
                    rebate_paid=float(agg.get("rebate_paid") or _Dec("0")),
                    rebate_committed=float(agg.get("rebate_committed") or _Dec("0")),
                    receipt_purchase_total=float(agg.get("purchase_total") or _Dec("0")),
                    redemption_rate_pct=(
                        round((val_c / float(kpis.consumers_reached)) * 100.0, 1)
                        if kpis.consumers_reached > 0
                        else None
                    ),
                )
        except Exception:  # noqa: BLE001
            rebates_summary = None

    return CampaignReportData(
        request_id=request_obj.id,
        brand_name=brand_name,
        title=getattr(request_obj, "name", None) or "",
        date_range=_format_date_range(events),
        generated_at=generated_at,
        kpis=kpis,
        events=event_rows,
        photos=_collect_photos(legacy_recaps, custom_recaps),
        ambassadors=_collect_ambassadors(
            legacy_recaps, custom_recaps, short_names=approved_only
        ),
        highlights=_collect_highlights(legacy_recaps, custom_recaps),
        rebates=rebates_summary,
        brand=brand_payload,
    )


def report_to_dict(data: CampaignReportData) -> dict:
    """Serialize a report to camelCase JSON (public REST shape).

    Intentionally omits ``shareToken`` — the public payload is reached
    *via* the token, so re-emitting it is redundant. Keys match the
    GraphQL field names so the web client can share rendering code.
    """
    return {
        "requestId": str(data.request_id),
        "brandName": data.brand_name,
        "brand": data.brand,
        "title": data.title,
        "dateRange": data.date_range,
        "generatedAt": data.generated_at,
        "kpis": {
            "events": data.kpis.events,
            "recaps": data.kpis.recaps,
            "consumersReached": data.kpis.consumers_reached,
            "samplesDistributed": data.kpis.samples_distributed,
            "productsSold": data.kpis.products_sold,
            "cansSold": data.kpis.cans_sold,
            "packsSold": data.kpis.packs_sold,
            "totalEngagements": data.kpis.total_engagements,
            "firstTimeConsumers": data.kpis.first_time_consumers,
            "brandAwareConsumers": data.kpis.brand_aware_consumers,
            "willingToPurchase": data.kpis.willing_to_purchase,
        },
        "events": [
            {
                "id": row.id,
                "name": row.name,
                "date": row.date,
                "locationName": row.location_name,
                "city": row.city,
                "state": row.state,
                "coordinates": row.coordinates,
                "recapCount": row.recap_count,
            }
            for row in data.events
        ],
        "photos": [
            {"url": p.url, "caption": p.caption} for p in data.photos
        ],
        "ambassadors": [
            {
                "name": ba.name,
                "isExternal": ba.is_external,
                "eventCount": ba.event_count,
            }
            for ba in data.ambassadors
        ],
        "highlights": [
            {"text": q.text, "source": q.source} for q in data.highlights
        ],
        "rebates": (
            {
                "submitted": data.rebates.submitted,
                "validated": data.rebates.validated,
                "paid": data.rebates.paid,
                "rebatePaid": data.rebates.rebate_paid,
                "rebateCommitted": data.rebates.rebate_committed,
                "receiptPurchaseTotal": data.rebates.receipt_purchase_total,
                "redemptionRatePct": data.rebates.redemption_rate_pct,
            }
            if data.rebates is not None
            else None
        ),
    }
