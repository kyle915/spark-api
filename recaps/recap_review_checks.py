"""Plain rule-based review checks for one recap (roadmap #3).

These are ADVISORY checks shown beside Approve so ops can eyeball a recap
before approving it. They are not a score, they never auto-approve or
auto-reject, and they never mutate the recap. Every check is a fixed,
explainable rule over facts already stored on the recap:

* ``engagements_rate`` — engagements / samples per shift hour. Flagged only
  past 300/hour (five people a minute, sustained for the whole shift),
  a rate no sampling shift can physically sustain. Anything at or below
  that line passes; this flags typos (an extra zero), not busy days.
* ``gps_distance`` — haversine distance between the clock-in GPS fix and
  the venue coordinates, flagged past 1.0 mile. Hidden (``na``) when
  either coordinate pair is missing — no fix is not a flag.
* ``clock_out_distance`` — the same distance rule for the CLOCK-OUT fix. A
  BA who leaves without clocking out and closes the shift from home shows
  up here. ``na`` when there is no clock-out fix.
* ``shift_overrun`` — time on the clock versus the scheduled shift length,
  flagged when the BA was clocked in more than an hour past the scheduled
  length (a forgotten clock-out). Compares durations, not wall-clock
  times, so stored-timezone quirks on the event cannot cause a false flag.
  ``na`` without a clock-in/out pair or a scheduled window.
* ``photo_buckets`` — photo buckets configured for this tenant/program
  (``Tenant.checkin_photo_buckets`` via ``photo_bucket_specs``) with no
  (or too few) photos filed under that bucket's category, named in the
  label. A bucket with an explicit ``min: 0`` is optional and skipped;
  a bucket with no ``min`` is expected to hold at least one photo.
* ``duplicate_photos`` — the same stored image file (identical blob /
  URL) filed more than once in this recap.
* ``spend_without_receipt`` — a spend total over $0 with no photo filed
  under a Receipt / Product Spend / Expense bucket, when the tenant's
  buckets ask for one.

Each check returns ``{"code", "label", "status", "detail"}`` with
``status`` in ``"pass" | "flag" | "na"``. ``na`` means "cannot judge from
stored facts" and the UI hides it. This module never raises: a missing
recap (or any failure) returns the all-``na`` list.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from datetime import datetime

logger = logging.getLogger(__name__)

# Five engagements or samples a minute, every minute of the shift, is
# beyond what a person handing out samples can do; past it the number is
# almost certainly a typo. Deliberately generous so real activations
# (festivals, stadium pours) never trip it.
MAX_PER_HOUR = 300

# A clock-in more than a mile from the venue is worth a look (wrong store,
# GPS drift in a mall aside). Distances at or under it pass quietly.
GPS_FLAG_MILES = 1.0

_IMAGE_EXT_RE = re.compile(r"\.(jpe?g|png|webp|gif|heic|heif)(\?|$)", re.IGNORECASE)
_RECEIPT_BUCKET_RE = re.compile(r"receipt|product\s*spend|expense", re.IGNORECASE)
_MONEY_RE = re.compile(r"-?\d+(?:\.\d+)?")

# Clocked in this much longer than the shift was scheduled for reads as a
# forgotten clock-out rather than a busy day.
OVERRUN_FLAG_HOURS = 1.0

CHECK_CODES = (
    "engagements_rate",
    "gps_distance",
    "clock_out_distance",
    "shift_overrun",
    "clock_punches",
    "photo_buckets",
    "duplicate_photos",
    "spend_without_receipt",
    "out_of_template_skus",
    "sales_exceed_sampled",
)

# Ops checks for Ignite staff only: how far from the store an ambassador
# checked in or out, and their missing punches.
STAFF_ONLY_CODES = frozenset({"gps_distance", "clock_out_distance", "clock_punches"})


def _check(code: str, label: str, status: str, detail: str = "") -> dict:
    return {"code": code, "label": label, "status": status, "detail": detail}


def _na(code: str, label: str) -> dict:
    return _check(code, label, "na")


def _flag(code: str, label: str, detail: str = "") -> dict:
    return _check(code, label, "flag", detail)


def _pass(code: str, label: str, detail: str = "") -> dict:
    return _check(code, label, "pass", detail)


def _all_na() -> list[dict]:
    return [
        _na("engagements_rate", "Engagements vs shift hours"),
        _na("gps_distance", "Check-in distance"),
        _na("clock_out_distance", "Check-out distance"),
        _na("shift_overrun", "Time on shift"),
        _na("clock_punches", "Clock punches"),
        _na("photo_buckets", "Photo buckets"),
        _na("duplicate_photos", "Duplicate photos"),
        _na("spend_without_receipt", "Spend receipt"),
        _na("receipt_total_mismatch", "Receipts match spend"),
        _na("out_of_template_skus", "Template SKU match"),
        _na("sales_exceed_sampled", "Sales vs sampled"),
    ]


def _na_list(*, include_staff_only: bool = False) -> list[dict]:
    rows = _all_na()
    if include_staff_only:
        return rows
    return [c for c in rows if c["code"] not in STAFF_ONLY_CODES]


def _valid_coords(raw) -> tuple[float, float] | None:
    if not raw or len(raw) < 2:
        return None
    try:
        lat, lng = float(raw[0]), float(raw[1])
    except (TypeError, ValueError):
        return None
    if lat == 0.0 and lng == 0.0:
        return None
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        return None
    return (lat, lng)


def _haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def _fmt_hours(hours: float) -> str:
    return f"{hours:.1f}h" if hours != int(hours) else f"{int(hours)}h"


class _Facts:
    __slots__ = (
        "exists", "event", "tenant", "ambassador_id", "engagements",
        "samples", "files", "field_pairs", "account_spend", "submit_checks",
        "template_product_types", "sampled_choice_checks",
        "product_sample_rows", "products_sold", "consumers_reached",
        "is_dry_or_seeding", "has_booking", "is_third_party", "source_label",
        "tenant_has_receipt_category", "receipt_readings", "quality_facts",
    )

    def __init__(self):
        self.exists = False
        self.event = None
        self.tenant = None
        self.ambassador_id = None
        self.engagements: int | None = None
        self.samples: int | None = None
        # (blob_name, category_name) per filed file.
        self.files: list[tuple[str, str]] = []
        # (field_name, value, field_type_name) per custom field value.
        self.field_pairs: list[tuple[str, str, str]] = []
        self.account_spend: float | None = None
        # CustomRecap.submit_checks: what the check-in's answer check found
        # at submit and what the ambassador confirmed.
        self.submit_checks: dict | None = None
        self.template_product_types: list[str] | None = None
        # (field_name, selected_options, allowed_options) for Products Sampled fields.
        self.sampled_choice_checks: list[tuple[str, list[str], list[str]]] = []
        # (product_name, product_type_name, quantity) for CustomRecapProductSample qty > 0.
        self.product_sample_rows: list[tuple[str, str, int]] = []
        self.products_sold: int | None = None
        self.consumers_reached: int | None = None
        self.is_dry_or_seeding: bool = False
        self.has_booking: bool = False
        self.is_third_party: bool = False
        self.source_label: str = ""
        # Optional bulk-preloaded flags / readings (None means fall back to single query).
        self.tenant_has_receipt_category: bool | None = None
        self.receipt_readings: tuple[int, list[dict]] | None = None
        # Precomputed recaps.recap_quality._RecapFacts so triage shares one bulk pass.
        self.quality_facts = None


def _file_rows(qs, blob_attr: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for f in qs:
        field_file = getattr(f, blob_attr, None)
        if not field_file:
            continue
        try:
            blob = field_file.name or ""
        except Exception:
            blob = str(field_file)
        category = getattr(f, "file_recap_category", None)
        cat_name = (getattr(category, "name", "") or "").strip()
        if not cat_name:
            cat_name = (getattr(f, "name", "") or "").strip()
        rows.append((blob, cat_name))
    return rows


def _parse_choice_selection(raw_value: str, field_type_name: str) -> list[str]:
    text = (raw_value or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except (TypeError, ValueError):
            pass
    if "multi" in (field_type_name or "").lower() and "," in text:
        return [part.strip() for part in text.split(",") if part.strip()]
    return [text]


def _extract_template_product_types(tpl) -> list[str] | None:
    from recaps.products_sampled import PRODUCTS_SAMPLED_TYPES_KEY

    layout = getattr(tpl, "layout", None) if tpl is not None else None
    if not isinstance(layout, dict):
        return None
    raw = layout.get(PRODUCTS_SAMPLED_TYPES_KEY)
    if not isinstance(raw, list) or not raw:
        return None
    cleaned = [str(t).strip() for t in raw if str(t).strip()]
    return cleaned or None


def _build_custom_quality_facts(
    recap,
    prefetched_files: list,
    cfv_rows: list,
    confirmed: dict,
    sample_rows: list,
):
    """Build ``recaps.recap_quality._RecapFacts`` in memory (zero DB queries)."""
    from recaps import metric_mapping
    from recaps.recap_quality import (
        _CUSTOM_FEEDBACK_NAME_RE,
        _CUSTOM_KPI_NAME_RE,
        _RecapFacts,
        _count_image_files,
        _is_blank,
        _leading_int,
    )
    from recaps.types import _is_giveaway_name, _samples_given_from_fields

    qfacts = _RecapFacts()
    qfacts.exists = True
    qfacts.tenant_id = recap.tenant_id
    qfacts.photo_count = _count_image_files(prefetched_files, "url")
    qfacts.total_engagements = recap.total_engagements

    pairs = [
        (
            metric_mapping.tag_name(
                getattr(cfv.custom_field, "name", None),
                cfv.custom_field_id,
                confirmed,
            ),
            cfv.value,
        )
        for cfv in cfv_rows
    ]

    texts: list[str] = []
    consumers_reached = 0
    products_sold = 0
    cans_sold = 0
    packs_sold = 0
    first_time_sum = 0
    brand_aware_sum = 0
    willing_sum = 0
    not_willing_sum = 0
    saw_audience_sub = False
    saw_consumers = False
    saw_sold = False
    for name, value in pairs:
        label = name or ""
        if _CUSTOM_FEEDBACK_NAME_RE.search(label) and not _is_blank(value):
            texts.append(value.strip())
        low_all = label.lower()
        sub_parsed = _leading_int(value)
        if sub_parsed is not None and sub_parsed >= 0:
            if "not" in low_all and "willing" in low_all and "purchase" in low_all:
                not_willing_sum += sub_parsed
                saw_audience_sub = True
            elif "willing" in low_all and "purchase" in low_all:
                willing_sum += sub_parsed
                saw_audience_sub = True
            elif "first time" in low_all or "first-time" in low_all:
                first_time_sum += sub_parsed
                saw_audience_sub = True
            elif (
                "knew about" in low_all
                or "brand aware" in low_all
                or "already aware" in low_all
            ):
                brand_aware_sum += sub_parsed
                saw_audience_sub = True
        decided = metric_mapping.confirmed_metric_of(name)
        if decided is not None:
            parsed = _leading_int(value)
            if parsed is None:
                continue
            if decided == metric_mapping.CONSUMERS_SAMPLED:
                consumers_reached += parsed
                saw_consumers = True
            elif decided == metric_mapping.UNITS_SOLD_SINGLE:
                cans_sold += parsed
                saw_sold = True
            elif decided == metric_mapping.UNITS_SOLD_PACK:
                packs_sold += parsed
                saw_sold = True
            continue
        if not _CUSTOM_KPI_NAME_RE.search(label):
            continue
        parsed = _leading_int(value)
        if parsed is None:
            continue
        low = label.lower()
        if "consumers sampled" in low:
            consumers_reached += parsed
            saw_consumers = True
            saw_sold = True if "sold" in low else saw_sold
        if _is_giveaway_name(label):
            continue
        if re.search(r"\bcans?\b", low):
            cans_sold += parsed
            saw_sold = True
        elif re.search(r"\bpacks?\b", low):
            packs_sold += parsed
            saw_sold = True

    qfacts.feedback_texts = texts
    qfacts.consumers_reached = consumers_reached if saw_consumers else None
    if saw_audience_sub:
        qfacts.max_audience_subcount = max(
            first_time_sum, brand_aware_sum, willing_sum, not_willing_sum
        )
        qfacts.audience_pair_max = max(
            first_time_sum + brand_aware_sum,
            willing_sum + not_willing_sum,
        )
    if cans_sold or packs_sold:
        products_sold = cans_sold + packs_sold
        saw_sold = True
    qfacts.products_sold = products_sold if saw_sold else None
    qfacts.cans_sold = cans_sold if saw_sold else None
    qfacts.packs_sold = packs_sold if saw_sold else None

    samples_given = _samples_given_from_fields(pairs)
    structured_samples = (
        sum(int(row.quantity or 0) for row in sample_rows) if sample_rows else None
    )
    if samples_given is not None:
        qfacts.samples_distributed = int(samples_given)
    elif structured_samples:
        qfacts.samples_distributed = int(structured_samples)
    elif saw_consumers:
        qfacts.samples_distributed = consumers_reached
    else:
        qfacts.samples_distributed = None

    return qfacts


def _build_legacy_quality_facts(
    recap,
    prefetched_files: list,
    eng_agg: dict | None,
    samples_total: int | None,
):
    """Build ``recaps.recap_quality._RecapFacts`` for a legacy Recap in memory."""
    from recaps.recap_quality import _RecapFacts, _count_image_files, _is_blank

    qfacts = _RecapFacts()
    qfacts.exists = True
    qfacts.tenant_id = getattr(recap.event, "tenant_id", None)
    qfacts.photo_count = _count_image_files(prefetched_files, "file")

    texts: list[str] = []
    for cf in recap.consumer_feedback.all():
        for value in (
            cf.quotes,
            cf.positive_stories,
            cf.feedback,
            cf.reasons_to_decline,
        ):
            if not _is_blank(value):
                texts.append(value.strip())
    for af in recap.account_feedback.all():
        for value in (af.feedback, af.do_differently_feedback):
            if not _is_blank(value):
                texts.append(value.strip())
    qfacts.feedback_texts = texts

    qfacts.total_engagements = recap.total_engagements
    qfacts.products_sold = recap.products_sold
    qfacts.cans_sold = recap.total_cans_sold
    qfacts.packs_sold = recap.total_packs_sold

    if eng_agg:
        qfacts.consumers_reached = eng_agg.get("total")
        sub_vals = [
            v
            for v in (
                eng_agg.get("first_time"),
                eng_agg.get("brand_aware"),
                eng_agg.get("willing"),
                eng_agg.get("not_willing"),
            )
            if v is not None
        ]
        if sub_vals:
            qfacts.max_audience_subcount = max(sub_vals)
            ft_ba = (eng_agg.get("first_time") or 0) + (
                eng_agg.get("brand_aware") or 0
            )
            w_nw = (eng_agg.get("willing") or 0) + (eng_agg.get("not_willing") or 0)
            qfacts.audience_pair_max = max(ft_ba, w_nw)

    qfacts.samples_distributed = samples_total
    return qfacts


def _resolve_bulk_sampled_options(
    tenant_id: int | None,
    stored_opts: list[str],
    product_types: list[str] | None,
    active_opts_by_tenant: dict[int, list[str]],
    has_active_by_tenant: dict[int, bool],
    archived_by_tenant: dict[int, list],
) -> list[str]:
    """In-memory equivalent of ``resolve_products_sampled_options`` over preloaded rows."""
    if not tenant_id:
        return stored_opts
    live = active_opts_by_tenant.get(tenant_id, [])
    if product_types:
        wanted = {str(t).strip().lower() for t in product_types if str(t).strip()}
        if wanted:
            sep = " — "
            live = [
                lbl
                for lbl in live
                if (lbl.split(sep, 1)[0].strip().lower() if sep in lbl else "")
                in wanted
            ]
    if live:
        return live
    archived_rows = archived_by_tenant.get(tenant_id, [])
    if archived_rows:
        if not has_active_by_tenant.get(tenant_id, False):
            return []
        from recaps.product_choice_fields import (
            catalog_keys_for_products,
            option_in_catalog,
        )

        archived_keys = catalog_keys_for_products(archived_rows)
        return [o for o in stored_opts if not option_in_catalog(o, archived_keys)]
    return stored_opts


def _bulk_load_attendance_and_bookings(
    recaps: list,
    *,
    include_attendance: bool = True,
) -> tuple[dict[int, list], set[tuple[int, int]]]:
    """Bulk-load Attendance (with source) and AmbassadorEvent booking pairs."""
    att_by_recap: dict[int, list] = {}
    if include_attendance:
        event_ids = {r.event_id for r in recaps if r.event_id is not None}
        att_by_event: dict[int, list] = {}
        att_by_pair: dict[tuple[int, int], list] = {}
        if event_ids:
            try:
                from ambassadors.models import Attendance

                att_qs = (
                    Attendance.objects.filter(event_id__in=event_ids)
                    .select_related("source")
                    .order_by("clock_time")
                )
                has_unassigned = any(
                    r.event_id is not None and not r.ambassador_id for r in recaps
                )
                if not has_unassigned:
                    amb_ids = {r.ambassador_id for r in recaps if r.ambassador_id}
                    if amb_ids:
                        att_qs = att_qs.filter(ambassador_id__in=amb_ids)
                for row in att_qs:
                    if row.event_id is not None:
                        att_by_event.setdefault(row.event_id, []).append(row)
                        if row.ambassador_id is not None:
                            att_by_pair.setdefault(
                                (row.event_id, row.ambassador_id), []
                            ).append(row)
            except Exception:
                logger.warning(
                    "Failed loading attendance rows for recap review checks",
                    exc_info=True,
                )
        for r in recaps:
            if r.event_id is None:
                att_by_recap[r.id] = []
            elif r.ambassador_id:
                att_by_recap[r.id] = att_by_pair.get((r.event_id, r.ambassador_id), [])
            else:
                att_by_recap[r.id] = att_by_event.get(r.event_id, [])

    booked_pairs: set[tuple[int, int]] = set()
    booked_event_ids = {
        r.event_id for r in recaps if r.event_id is not None and r.ambassador_id
    }
    booked_amb_ids = {
        r.ambassador_id for r in recaps if r.event_id is not None and r.ambassador_id
    }
    if booked_event_ids and booked_amb_ids:
        try:
            from ambassadors.models import AmbassadorEvent

            booked_pairs = set(
                AmbassadorEvent.objects.filter(
                    event_id__in=booked_event_ids,
                    ambassador_id__in=booked_amb_ids,
                ).values_list("event_id", "ambassador_id")
            )
        except Exception:
            booked_pairs = set()

    return att_by_recap, booked_pairs


def _gather_many(
    recap_ids: list[int],
    is_custom: bool,
    *,
    include_attendance: bool = True,
) -> tuple[dict[int, _Facts], dict[int, list]]:
    """Bulk-load review-check facts + attendance in constant O(1) (~7-9) queries."""
    unique_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw in recap_ids:
        try:
            rid = int(raw)
        except (TypeError, ValueError):
            continue
        if rid not in seen_ids:
            seen_ids.add(rid)
            unique_ids.append(rid)
    if not unique_ids:
        return {}, {}

    from django.db.models import Prefetch, Sum

    if is_custom:
        from recaps import metric_mapping
        from recaps.models import (
            CustomFieldValue,
            CustomRecap,
            CustomRecapFile,
            CustomRecapProductSample,
            FileRecapCategory,
            ReceiptReading,
        )
        from recaps.products_sampled import is_products_sampled_field
        from recaps.receipt_reader import RECEIPT_CATEGORY_RE, RECEIPT_KEYS

        recaps = list(
            CustomRecap.objects.filter(id__in=unique_ids)
            .select_related(
                "event",
                "tenant",
                "custom_recap_template",
                "event__event_type",
                "event__tenant",
                "ambassador",
            )
            .prefetch_related(
                Prefetch(
                    "custom_recap_files",
                    queryset=CustomRecapFile.objects.select_related(
                        "file_recap_category",
                        "receipt_reading",
                    ),
                )
            )
        )
        if not recaps:
            return {}, {}

        loaded_ids = [r.id for r in recaps]
        cfv_by_recap: dict[int, list] = {rid: [] for rid in loaded_ids}
        all_field_ids: set[int] = set()
        for cfv in CustomFieldValue.objects.filter(
            custom_recap_id__in=loaded_ids
        ).select_related(
            "custom_field",
            "custom_field__custom_field_type",
        ):
            cfv_by_recap[cfv.custom_recap_id].append(cfv)
            if cfv.custom_field_id is not None:
                all_field_ids.add(cfv.custom_field_id)

        samples_by_recap: dict[int, list] = {rid: [] for rid in loaded_ids}
        for row in CustomRecapProductSample.objects.filter(
            custom_recap_id__in=loaded_ids
        ).select_related("product", "product__product_type"):
            samples_by_recap[row.custom_recap_id].append(row)

        confirmed = (
            metric_mapping.confirmed_metrics(field_ids=all_field_ids)
            if all_field_ids
            else {}
        )

        # Determine which tenants need live Product catalog resolution.
        tpl_types_by_recap: dict[int, list[str] | None] = {}
        catalog_tenant_ids: set[int] = set()
        for r in recaps:
            tpl = getattr(r, "custom_recap_template", None)
            tpl_ptypes = _extract_template_product_types(tpl)
            tpl_types_by_recap[r.id] = tpl_ptypes
            if r.tenant_id is None:
                continue
            for cfv in cfv_by_recap[r.id]:
                cf = cfv.custom_field
                fname = (getattr(cf, "name", "") or "").strip()
                ftype = (
                    getattr(getattr(cf, "custom_field_type", None), "name", "") or ""
                ).strip()
                if is_products_sampled_field(fname) and "select" in ftype.lower():
                    stored_opts = [
                        str(o).strip()
                        for o in (getattr(cf, "options", None) or [])
                        if str(o).strip()
                    ]
                    if tpl_ptypes or not stored_opts:
                        catalog_tenant_ids.add(r.tenant_id)
                        break

        active_opts_by_tenant: dict[int, list[str]] = {}
        has_active_by_tenant: dict[int, bool] = {}
        archived_by_tenant: dict[int, list] = {}
        if catalog_tenant_ids:
            from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR
            from events.models import Product

            active_opts_by_tenant = {tid: [] for tid in catalog_tenant_ids}
            active_seen: dict[int, set[str]] = {tid: set() for tid in catalog_tenant_ids}
            has_active_by_tenant = {tid: False for tid in catalog_tenant_ids}
            archived_by_tenant = {tid: [] for tid in catalog_tenant_ids}
            for prod in (
                Product.objects.filter(tenant_id__in=catalog_tenant_ids)
                .select_related("product_type")
                .order_by("product_type__name", "name")
            ):
                tid = prod.tenant_id
                if prod.is_archived:
                    archived_by_tenant[tid].append(prod)
                    continue
                has_active_by_tenant[tid] = True
                pname = (prod.name or "").strip()
                if not pname:
                    continue
                cat = (getattr(prod.product_type, "name", "") or "").strip()
                lbl = f"{cat}{PRODUCT_CATEGORY_SEPARATOR}{pname}" if cat else pname
                key = lbl.lower()
                if key not in active_seen[tid]:
                    active_seen[tid].add(key)
                    active_opts_by_tenant[tid].append(lbl)

        tenant_ids = {r.tenant_id for r in recaps if r.tenant_id is not None}
        receipt_cat_tenants: set[int] = set()
        if tenant_ids:
            try:
                receipt_cat_tenants = set(
                    FileRecapCategory.objects.filter(
                        tenant_id__in=tenant_ids,
                        name__iregex=r"receipt|product spend|expense",
                    ).values_list("tenant_id", flat=True)
                )
            except Exception:
                receipt_cat_tenants = set()

        att_by_recap, booked_pairs = _bulk_load_attendance_and_bookings(
            recaps, include_attendance=include_attendance
        )

        facts_by_id: dict[int, _Facts] = {}
        for recap in recaps:
            facts = _Facts()
            facts.exists = True
            facts.event = recap.event
            facts.tenant = recap.tenant
            facts.ambassador_id = recap.ambassador_id
            facts.submit_checks = getattr(recap, "submit_checks", None)
            facts.is_third_party = bool(getattr(recap, "is_third_party", False))
            facts.source_label = (getattr(recap, "source_label", "") or "").strip()
            facts.has_booking = (
                (recap.event_id, recap.ambassador_id) in booked_pairs
                if (recap.event_id is not None and recap.ambassador_id)
                else False
            )
            facts.tenant_has_receipt_category = (
                recap.tenant_id in receipt_cat_tenants
                if recap.tenant_id is not None
                else False
            )

            prefetched_files = list(recap.custom_recap_files.all())
            cfv_rows = cfv_by_recap[recap.id]
            sample_rows = samples_by_recap[recap.id]

            base = _build_custom_quality_facts(
                recap, prefetched_files, cfv_rows, confirmed, sample_rows
            )
            facts.quality_facts = base
            facts.engagements = base.total_engagements
            facts.samples = base.samples_distributed
            facts.products_sold = base.products_sold
            facts.consumers_reached = base.consumers_reached
            facts.files = _file_rows(prefetched_files, "url")

            receipt_count = 0
            receipt_readings: list[dict] = []
            for f in prefetched_files:
                cat = getattr(f, "file_recap_category", None)
                cat_name = getattr(cat, "name", "") or ""
                if cat_name and RECEIPT_CATEGORY_RE.search(cat_name):
                    receipt_count += 1
                    try:
                        reading = f.receipt_reading
                    except Exception:
                        reading = None
                    if reading is not None and reading.status not in (
                        ReceiptReading.STATUS_PENDING,
                        ReceiptReading.STATUS_FAILED,
                    ):
                        receipt_readings.append(
                            {
                                "status": reading.status,
                                "total": reading.total,
                                **{key: getattr(reading, key) for key in RECEIPT_KEYS},
                            }
                        )
            facts.receipt_readings = (receipt_count, receipt_readings)

            tpl = getattr(recap, "custom_recap_template", None)
            tpl_product_types = tpl_types_by_recap[recap.id]
            facts.template_product_types = tpl_product_types

            tpl_name_low = (getattr(tpl, "name", "") or "").lower()
            ev_type_low = (
                getattr(getattr(recap.event, "event_type", None), "name", "") or ""
            ).lower()
            is_dry_or_seeding = (
                "seeding" in tpl_name_low
                or "drop" in tpl_name_low
                or "seeding" in ev_type_low
                or "drop" in ev_type_low
                or "dry demo" in tpl_name_low
                or "dry demo" in ev_type_low
            )

            for cfv in cfv_rows:
                cf = cfv.custom_field
                fname = (getattr(cf, "name", "") or "").strip()
                val = cfv.value or ""
                ftype = (
                    getattr(getattr(cf, "custom_field_type", None), "name", "") or ""
                ).strip()
                facts.field_pairs.append((fname, val, ftype))

                if "dry demo" in fname.lower() and str(val).strip().lower() in (
                    "yes",
                    "true",
                    "1",
                ):
                    is_dry_or_seeding = True

                if is_products_sampled_field(fname) and "select" in ftype.lower():
                    selected = _parse_choice_selection(val, ftype)
                    stored_opts = [
                        str(o).strip()
                        for o in (getattr(cf, "options", None) or [])
                        if str(o).strip()
                    ]
                    if tpl_product_types or not stored_opts:
                        allowed_opts = _resolve_bulk_sampled_options(
                            recap.tenant_id,
                            stored_opts,
                            tpl_product_types,
                            active_opts_by_tenant,
                            has_active_by_tenant,
                            archived_by_tenant,
                        )
                    else:
                        allowed_opts = stored_opts
                    if allowed_opts:
                        facts.sampled_choice_checks.append(
                            (fname, selected, allowed_opts)
                        )

            facts.is_dry_or_seeding = is_dry_or_seeding
            facts.product_sample_rows = [
                (
                    (getattr(row.product, "name", "") or "").strip(),
                    (
                        getattr(
                            getattr(row.product, "product_type", None), "name", ""
                        )
                        or ""
                    ).strip(),
                    int(row.quantity or 0),
                )
                for row in sample_rows
                if (row.quantity or 0) > 0
            ]
            facts_by_id[recap.id] = facts

        return facts_by_id, att_by_recap

    from recaps.models import (
        ConsumerEngagements,
        FileRecapCategory,
        ProductSamples,
        Recap,
        RecapFile,
    )

    recaps = list(
        Recap.objects.filter(id__in=unique_ids)
        .select_related("event", "event__event_type", "event__tenant", "ambassador")
        .prefetch_related(
            Prefetch(
                "recap_files",
                queryset=RecapFile.objects.select_related("file_recap_category"),
            ),
            "consumer_feedback",
            "account_feedback",
        )
    )
    if not recaps:
        return {}, {}

    loaded_ids = [r.id for r in recaps]
    eng_by_recap = {
        row["recap_id"]: row
        for row in ConsumerEngagements.objects.filter(recap_id__in=loaded_ids)
        .values("recap_id")
        .annotate(
            total=Sum("total_consumer"),
            first_time=Sum("first_time_consumers"),
            brand_aware=Sum("brand_aware_consumers"),
            willing=Sum("willing_to_purchase_consumers"),
            not_willing=Sum("not_willing_consumers"),
        )
    }
    samples_by_recap = {
        row["recap_id"]: row["total"]
        for row in ProductSamples.objects.filter(recap_id__in=loaded_ids)
        .values("recap_id")
        .annotate(total=Sum("quantity"))
    }
    tenant_ids = {
        getattr(r.event, "tenant_id", None)
        for r in recaps
        if getattr(r.event, "tenant_id", None) is not None
    }
    receipt_cat_tenants: set[int] = set()
    if tenant_ids:
        try:
            receipt_cat_tenants = set(
                FileRecapCategory.objects.filter(
                    tenant_id__in=tenant_ids,
                    name__iregex=r"receipt|product spend|expense",
                ).values_list("tenant_id", flat=True)
            )
        except Exception:
            receipt_cat_tenants = set()

    att_by_recap, booked_pairs = _bulk_load_attendance_and_bookings(
        recaps, include_attendance=include_attendance
    )

    facts_by_id = {}
    for recap in recaps:
        facts = _Facts()
        facts.exists = True
        facts.event = recap.event
        facts.tenant = getattr(recap.event, "tenant", None)
        facts.ambassador_id = recap.ambassador_id
        facts.is_third_party = False
        facts.source_label = ""
        facts.has_booking = (
            (recap.event_id, recap.ambassador_id) in booked_pairs
            if (recap.event_id is not None and recap.ambassador_id)
            else False
        )
        ev_tid = getattr(recap.event, "tenant_id", None)
        facts.tenant_has_receipt_category = (
            ev_tid in receipt_cat_tenants if ev_tid is not None else False
        )

        prefetched_files = list(recap.recap_files.all())
        base = _build_legacy_quality_facts(
            recap,
            prefetched_files,
            eng_by_recap.get(recap.id),
            samples_by_recap.get(recap.id),
        )
        facts.quality_facts = base
        facts.engagements = base.total_engagements
        facts.samples = base.samples_distributed
        facts.products_sold = base.products_sold
        facts.consumers_reached = base.consumers_reached
        facts.files = _file_rows(prefetched_files, "file")
        if recap.account_spend_amount is not None:
            try:
                facts.account_spend = float(recap.account_spend_amount)
            except (TypeError, ValueError):
                facts.account_spend = None
        facts_by_id[recap.id] = facts

    return facts_by_id, att_by_recap


def _gather(recap_id: int, is_custom: bool) -> _Facts:
    facts_by_id, _ = _gather_many(
        [recap_id], is_custom, include_attendance=False
    )
    return facts_by_id.get(recap_id) or _Facts()


def _attendance_rows(facts: _Facts) -> list:
    try:
        from ambassadors.models import Attendance

        qs = (
            Attendance.objects.filter(event=facts.event)
            .select_related("source")
            .order_by("clock_time")
        )
        if facts.ambassador_id:
            qs = qs.filter(ambassador_id=facts.ambassador_id)
        return list(qs)
    except Exception:
        return []


def _shift_hours(facts: _Facts, attendance: list) -> float | None:
    """Actual clock span first, scheduled event window as the fallback."""
    times = [r.clock_time for r in attendance if getattr(r, "clock_time", None)]
    if len(times) >= 2:
        span = (max(times) - min(times)).total_seconds() / 3600
        if span > 0:
            return span
    event = facts.event
    start = getattr(event, "start_time", None)
    end = getattr(event, "end_time", None) or getattr(event, "new_end_time", None)
    if start and end and end > start:
        return (end - start).total_seconds() / 3600
    return None


def _check_engagements_rate(facts: _Facts, attendance: list) -> dict:
    label = "Engagements vs shift hours"
    hours = _shift_hours(facts, attendance)
    values = [
        (name, v)
        for name, v in (
            ("engagements", facts.engagements),
            ("samples", facts.samples),
        )
        if v is not None and v > 0
    ]
    if hours is None or not values:
        return _na("engagements_rate", label)
    worst_name, worst_value, worst_rate = "", 0, 0.0
    for name, value in values:
        rate = value / hours
        if rate > worst_rate:
            worst_name, worst_value, worst_rate = name, value, rate
    detail = (
        f"{facts.engagements or 0} engagements · {facts.samples or 0} samples "
        f"in a {_fmt_hours(hours)} shift (check flags over {MAX_PER_HOUR}/hr)"
    )
    if worst_rate > MAX_PER_HOUR:
        return _check(
            "engagements_rate",
            f"{worst_value} {worst_name} in a {_fmt_hours(hours)} shift "
            f"(~{worst_rate:,.0f}/hr) — check for a typo",
            "flag",
            detail,
        )
    return _check("engagements_rate", "Engagements fit the shift length", "pass", detail)


def _check_gps(facts: _Facts, attendance: list) -> dict:
    label = "Check-in distance"
    venue = _valid_coords(getattr(facts.event, "coordinates", None))
    clock = None
    for row in attendance:
        clock = _valid_coords(getattr(row, "coordinates", None))
        if clock is not None:
            break
    if venue is None or clock is None:
        return _na("gps_distance", label)
    miles = _haversine_miles(clock, venue)
    shown = f"{miles:.1f} mi" if miles >= 0.1 else "<0.1 mi"
    detail = f"Check-in GPS is {shown} from the venue address (check flags over {GPS_FLAG_MILES:.0f} mi)"
    if miles > GPS_FLAG_MILES:
        return _check(
            "gps_distance",
            f"Check-in {shown} from the venue — worth a look",
            "flag",
            detail,
        )
    return _check("gps_distance", f"Check-in {shown} from venue", "pass", detail)


def _source_name(row) -> str:
    try:
        return getattr(getattr(row, "source", None), "name", "") or ""
    except Exception:
        return ""


def _check_clock_out_gps(facts: _Facts, attendance: list) -> dict:
    label = "Check-out distance"
    venue = _valid_coords(getattr(facts.event, "coordinates", None))
    clock = None
    for row in reversed(attendance):
        if _source_name(row) != "clock_out":
            continue
        clock = _valid_coords(getattr(row, "coordinates", None))
        break  # only the final clock-out counts
    if venue is None or clock is None:
        return _na("clock_out_distance", label)
    miles = _haversine_miles(clock, venue)
    shown = f"{miles:.1f} mi" if miles >= 0.1 else "<0.1 mi"
    detail = (
        f"Check-out GPS is {shown} from the venue address "
        f"(check flags over {GPS_FLAG_MILES:.0f} mi)"
    )
    if miles > GPS_FLAG_MILES:
        return _check(
            "clock_out_distance",
            f"Checked out {shown} from the venue — worth a look",
            "flag",
            detail,
        )
    return _check(
        "clock_out_distance", f"Check-out {shown} from venue", "pass", detail
    )


def _scheduled_hours(event) -> float | None:
    start = getattr(event, "start_time", None)
    end = getattr(event, "end_time", None) or getattr(event, "new_end_time", None)
    if not start or not end:
        return None
    try:
        delta = (end - start).total_seconds() / 3600
    except TypeError:
        # time objects (no date): wall-clock length, rolling over midnight.
        s = start.hour * 3600 + start.minute * 60 + start.second
        e = end.hour * 3600 + end.minute * 60 + end.second
        delta = (e - s) / 3600
        if delta < 0:
            delta += 24
    return delta if delta > 0 else None


def _check_shift_overrun(facts: _Facts, attendance: list) -> dict:
    label = "Time on shift"
    ins = [r.clock_time for r in attendance if _source_name(r) == "clock_in" and r.clock_time]
    outs = [r.clock_time for r in attendance if _source_name(r) == "clock_out" and r.clock_time]
    scheduled = _scheduled_hours(facts.event)
    if not ins or not outs or scheduled is None:
        return _na("shift_overrun", label)
    worked = (max(outs) - min(ins)).total_seconds() / 3600
    if worked <= 0:
        return _na("shift_overrun", label)
    detail = (
        f"Checked in {_fmt_hours(worked)} for a {_fmt_hours(scheduled)} shift "
        f"(check flags more than {OVERRUN_FLAG_HOURS:.0f}h over)"
    )
    if worked - scheduled > OVERRUN_FLAG_HOURS:
        return _check(
            "shift_overrun",
            f"Checked in {_fmt_hours(worked)} for a {_fmt_hours(scheduled)} shift "
            "— check for a late check-out",
            "flag",
            detail,
        )
    return _check("shift_overrun", "Hours fit the shift", "pass", detail)


def _check_clock_punches(facts: _Facts, attendance: list) -> dict:
    """Flag booked/walk-up shifts filed with missing clock-in/out punches.

    Staff-only check (``STAFF_ONLY_CODES``): brand clients never see internal
    time-clock flags. Returns ``na`` for unbooked test fixtures, third-party
    agency / team-link filings, recap-only check-ins, and timesheet-only brands.
    """
    label = "Clock punches"
    if not facts.ambassador_id or facts.event is None:
        return _na("clock_punches", label)
    if facts.is_third_party or bool((facts.source_label or "").strip()):
        return _na("clock_punches", label)
    clock_meta = (
        facts.submit_checks.get("clockAtSubmit")
        if isinstance(facts.submit_checks, dict)
        else None
    )
    if not isinstance(clock_meta, dict):
        clock_meta = {}
    if bool(clock_meta.get("recapOnly")):
        return _na("clock_punches", label)
    try:
        from ambassadors.checkin_web import is_timesheet_only

        if is_timesheet_only(facts.tenant):
            return _na("clock_punches", label)
    except Exception:
        logger.warning(
            "Failed checking timesheet-only policy for tenant=%s",
            getattr(facts.tenant, "id", None),
            exc_info=True,
        )
    reported_start = str(clock_meta.get("reportedStart") or "").strip()
    reported_end = str(clock_meta.get("reportedEnd") or "").strip()
    reported_note = str(clock_meta.get("note") or "").strip()
    if not attendance and not facts.has_booking and not reported_start:
        return _na("clock_punches", label)

    ins = [
        r.clock_time
        for r in attendance
        if _source_name(r) == "clock_in" and getattr(r, "clock_time", None)
    ]
    outs = [
        r.clock_time
        for r in attendance
        if _source_name(r) == "clock_out" and getattr(r, "clock_time", None)
    ]
    if not ins:
        detail = "No check-in or check-out recorded (0h on timesheet)"
        if reported_start or reported_end:
            span = (
                f"{reported_start}–{reported_end}"
                if (reported_start and reported_end)
                else (reported_start or reported_end)
            )
            detail += f" · BA reported {span}"
            if reported_note:
                detail += f" ({reported_note})"
        elif reported_note:
            detail += f" ({reported_note})"
        return _flag("clock_punches", label, detail)
    if not outs or max(outs) < max(ins):
        return _flag(
            "clock_punches",
            label,
            "Checked in with no check-out recorded yet",
        )
    return _pass("clock_punches", label, "Check-in and check-out recorded")


def _bucket_specs(facts: _Facts) -> list[dict]:
    try:
        from ambassadors.checkin_web import photo_bucket_specs

        return [
            e for e in photo_bucket_specs(facts.tenant, getattr(facts.event, "event_type", None))
            if isinstance(e, dict)
        ]
    except Exception:
        return []


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _check_photo_buckets(facts: _Facts, buckets: list[dict]) -> dict:
    label = "Photo buckets"
    required: list[tuple[str, int]] = []
    for entry in buckets:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if "min" in entry:
            try:
                minimum = int(entry.get("min") or 0)
            except (TypeError, ValueError):
                minimum = 0
            if minimum <= 0:
                continue  # Explicitly optional bucket.
        else:
            minimum = 1
        required.append((name, minimum))
    if not required:
        return _na("photo_buckets", label)
    counts: Counter = Counter()
    req_norms = {_norm(name) for name, _ in required}
    for blob, category in facts.files:
        if blob and _IMAGE_EXT_RE.search(blob) and category:
            norm_cat = _norm(category)
            counts[norm_cat] += 1
            if norm_cat not in req_norms:
                for req_norm in req_norms:
                    if req_norm and req_norm in norm_cat:
                        counts[req_norm] += 1
    # Also count photos stored inside custom-template image/photo fields whose
    # field name matches a required bucket (e.g. "Consumer Sampling Pictures").
    for field_name, field_val, field_type in facts.field_pairs:
        norm_field = _norm(field_name)
        if not norm_field or norm_field not in req_norms or not field_val:
            continue
        low_type = (field_type or "").lower()
        parts = [p.strip() for p in re.split(r"[\n,;]+", str(field_val)) if p.strip()]
        img_hits = [p for p in parts if _IMAGE_EXT_RE.search(p)]
        if img_hits:
            counts[norm_field] = max(counts[norm_field], len(img_hits))
        elif ("image" in low_type or "photo" in low_type) and parts:
            counts[norm_field] = max(counts[norm_field], len(parts))
    missing = [
        name for name, minimum in required if counts.get(_norm(name), 0) < minimum
    ]
    if missing:
        return _check(
            "photo_buckets",
            f"Missing photo bucket{'s' if len(missing) > 1 else ''}: {', '.join(missing)}",
            "flag",
            f"{len(required) - len(missing)}/{len(required)} required buckets have photos",
        )
    return _check(
        "photo_buckets",
        "All required photo buckets have photos",
        "pass",
        f"{len(required)}/{len(required)} required buckets have photos",
    )


def _check_duplicates(facts: _Facts) -> dict:
    label = "Duplicate photos"
    blobs = [b for b, _ in facts.files if b and _IMAGE_EXT_RE.search(b)]
    if not blobs:
        return _na("duplicate_photos", label)
    dupes = [(blob, n) for blob, n in Counter(blobs).items() if n > 1]
    if dupes:
        names = ", ".join(
            f"{blob.rsplit('/', 1)[-1]} ×{n}" for blob, n in dupes[:3]
        )
        return _check(
            "duplicate_photos",
            f"Same photo file filed more than once: {names}",
            "flag",
            f"{sum(n - 1 for _, n in dupes)} duplicate filing(s) of the same stored image",
        )
    return _check("duplicate_photos", "No duplicate photos", "pass", f"{len(blobs)} photos, all distinct files")


def _spend_total(facts: _Facts) -> float | None:
    from recaps.spend_amount import is_spend_amount_field

    total = 0.0
    found = False
    for name, value, type_name in facts.field_pairs:
        if not is_spend_amount_field(name, type_name):
            continue
        match = _MONEY_RE.search(str(value or "").replace(",", ""))
        if not match:
            continue
        try:
            amount = float(match.group())
        except ValueError:
            continue
        if amount > 0:
            total += amount
            found = True
    if facts.account_spend is not None and facts.account_spend > 0:
        total += facts.account_spend
        found = True
    return total if found else None


def _check_spend(facts: _Facts, buckets: list[dict]) -> dict:
    label = "Spend receipt"
    spend = _spend_total(facts)
    if spend is None:
        return _na("spend_without_receipt", label)
    bucket_names = [str(e.get("name") or "") for e in buckets]
    asks = any(_RECEIPT_BUCKET_RE.search(n) for n in bucket_names)
    if not asks:
        if facts.tenant_has_receipt_category is not None:
            asks = bool(facts.tenant_has_receipt_category)
        else:
            # Fall back to the tenant's filed categories: a Receipt / Product
            # Spend category on the tenant means the template asks for one.
            try:
                from recaps.models import FileRecapCategory

                asks = FileRecapCategory.objects.filter(
                    tenant=facts.tenant
                ).filter(name__iregex=r"receipt|product spend|expense").exists()
            except Exception:
                asks = False
    if not asks:
        return _na("spend_without_receipt", label)
    has_receipt_photo = any(
        category and _RECEIPT_BUCKET_RE.search(category) for _, category in facts.files
    )
    detail = f"${spend:,.2f} spend recorded"
    if not has_receipt_photo:
        return _check(
            "spend_without_receipt",
            f"${spend:,.2f} spend with no receipt / Product Spend photo",
            "flag",
            detail,
        )
    return _check(
        "spend_without_receipt", "Spend has a receipt photo", "pass", detail
    )


def _check_receipt_total(recap_id: int, is_custom: bool, facts: _Facts) -> dict:
    """Entered spend vs the totals read off the receipt photos. ``na``
    unless every receipt image on the recap has been read."""
    label = "Receipts match spend"
    if not is_custom:
        return _na("receipt_total_mismatch", label)
    try:
        from recaps.receipt_reader import compare_spend_to_receipts

        if facts.receipt_readings is not None:
            receipt_count, readings = facts.receipt_readings
        else:
            from recaps.models import CustomRecapFile, ReceiptReading
            from recaps.receipt_reader import RECEIPT_CATEGORY_RE, RECEIPT_KEYS

            receipt_ids = list(
                CustomRecapFile.objects.filter(
                    custom_recap_id=recap_id,
                    file_recap_category__name__iregex=RECEIPT_CATEGORY_RE.pattern,
                ).values_list("id", flat=True)
            )
            # A photo still queued or whose read failed has not been read: leave
            # it out so the comparison waits for it instead of judging early.
            readings = list(
                ReceiptReading.objects.filter(custom_recap_file_id__in=receipt_ids)
                .exclude(
                    status__in=(
                        ReceiptReading.STATUS_PENDING,
                        ReceiptReading.STATUS_FAILED,
                    )
                )
                .values("status", "total", *RECEIPT_KEYS)
            )
            receipt_count = len(receipt_ids)
        result = compare_spend_to_receipts(
            _spend_total(facts), readings, receipt_count
        )
    except Exception:
        return _na("receipt_total_mismatch", label)
    if result["status"] == "na":
        return _na("receipt_total_mismatch", label)
    return _check(
        "receipt_total_mismatch", result["label"], result["status"], result["detail"]
    )


_SKU_SEP_RE = re.compile(r"\s*(?:—|–|·|•|\s-\s)\s*")


def _norm_sku_option(label: str) -> str:
    collapsed = re.sub(r"\s+", " ", (label or "").strip().lower())
    return _SKU_SEP_RE.sub(" — ", collapsed)


def _check_out_of_template_skus(facts: _Facts) -> dict:
    """Flag Products Sampled choices or positive CustomRecapProductSample rows
    that fall outside this template's allowed product lines/options."""
    label = "Template SKU match"
    unlisted: list[str] = []
    seen_unlisted: set[str] = set()
    checked_any = False

    def _add_unlisted(raw_label: str) -> None:
        cleaned = (raw_label or "").strip()
        if not cleaned:
            return
        key = _norm_sku_option(cleaned)
        if key not in seen_unlisted:
            seen_unlisted.add(key)
            unlisted.append(cleaned)

    for _fname, selected, allowed_opts in facts.sampled_choice_checks:
        if not allowed_opts:
            continue
        allowed_norm = {_norm_sku_option(o) for o in allowed_opts}
        allowed_bare = {
            _norm_sku_option(o.split(" — ", 1)[1])
            for o in allowed_opts
            if " — " in _norm_sku_option(o)
        }
        for sel in selected:
            checked_any = True
            sel_norm = _norm_sku_option(sel)
            if sel_norm in allowed_norm:
                continue
            # Allow a bare flavor name when it unambiguously matches an allowed
            # option's flavor and the selection itself has no brand/category prefix.
            if " — " not in sel_norm and sel_norm in allowed_bare:
                continue
            _add_unlisted(sel)

    wanted_types = {
        str(t).strip().lower()
        for t in (facts.template_product_types or [])
        if str(t).strip()
    }
    if wanted_types and facts.product_sample_rows:
        for pname, ptype, qty in facts.product_sample_rows:
            if qty <= 0:
                continue
            checked_any = True
            if ptype and ptype.strip().lower() not in wanted_types:
                _add_unlisted(f"{ptype} — {pname}" if pname else ptype)

    if unlisted:
        preview = ", ".join(unlisted[:3])
        if len(unlisted) > 3:
            preview += f" (+{len(unlisted) - 3} more)"
        return _check(
            "out_of_template_skus",
            f"Out-of-template SKU{'s' if len(unlisted) > 1 else ''}: {preview}",
            "flag",
            f"{len(unlisted)} unlisted SKU selection(s) outside template product list",
        )
    if checked_any:
        return _check(
            "out_of_template_skus",
            "Sampled SKUs match template",
            "pass",
            "All selected SKUs belong to this template",
        )
    return _na("out_of_template_skus", label)


def _check_sales_exceed_sampled(facts: _Facts) -> dict:
    """Flag when units sold exceed the largest sampled count (samples poured or
    consumers sampled), excluding dry demos and product-seeding drop-offs."""
    label = "Sales vs sampled"
    if facts.is_dry_or_seeding:
        return _na("sales_exceed_sampled", label)
    sold = facts.products_sold
    candidates = [
        v for v in (facts.samples, facts.consumers_reached) if v is not None and v > 0
    ]
    if sold is None or not candidates:
        return _na("sales_exceed_sampled", label)
    ceiling = max(candidates)
    detail = f"{sold:,} units sold vs {ceiling:,} sampled"
    if sold > ceiling:
        return _check(
            "sales_exceed_sampled",
            f"Units sold ({sold:,}) exceed sampled count ({ceiling:,}) — check counts",
            "flag",
            detail,
        )
    return _check(
        "sales_exceed_sampled",
        "Units sold fit sampled count",
        "pass",
        detail,
    )


# Codes of the ambassador's submit-time findings carry this prefix so they
# never collide with the fixed checks above (or with the quality flags of the
# same name) in the Needs-review triage.
SUBMIT_CHECK_PREFIX = "ba_check_"


def _submit_check_rows(facts: _Facts) -> list[dict]:
    """One flagged row per contradiction the web check-in found when the
    ambassador submitted, saying what they did about it:

    * "BA confirmed: 15 upgrades, 0 tins sold" — they tapped "This is
      correct";
    * "BA submitted anyway: …" — it was on screen and they filed as is;
    * "Found at submit: …" — the check could not reach them (offline, slow
      network), so nobody asked.
    """
    payload = facts.submit_checks
    if not isinstance(payload, dict):
        return []
    rows: list[dict] = []
    seen: set[str] = set()
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        staff = str(item.get("staff") or item.get("message") or "").strip()
        if not isinstance(code, str) or not code or not staff or code in seen:
            continue
        seen.add(code)
        if item.get("confirmed"):
            lead = "BA confirmed"
        elif item.get("shown"):
            lead = "BA submitted anyway"
        else:
            lead = "Found at submit"
        severity = (
            "Likely error" if item.get("severity") == "error" else "Worth a look"
        )
        message = str(item.get("message") or "").strip()
        detail = f"{severity}. The BA was asked: {message}" if message else severity
        rows.append(
            _check(SUBMIT_CHECK_PREFIX + code, f"{lead}: {staff}", "flag", detail)
        )
    return rows


def _evaluate_checks(
    recap_id: int,
    is_custom: bool,
    facts: _Facts,
    attendance: list,
    *,
    include_staff_only: bool = False,
) -> list[dict]:
    """Evaluate all review checks in memory over preloaded facts + attendance."""
    if not facts.exists:
        return _na_list(include_staff_only=include_staff_only)
    buckets = _bucket_specs(facts)
    checks = [
        _check_engagements_rate(facts, attendance),
        _check_gps(facts, attendance),
        _check_clock_out_gps(facts, attendance),
        _check_shift_overrun(facts, attendance),
        _check_clock_punches(facts, attendance),
        _check_photo_buckets(facts, buckets),
        _check_duplicates(facts),
        _check_spend(facts, buckets),
        _check_receipt_total(recap_id, is_custom, facts),
        _check_out_of_template_skus(facts),
        _check_sales_exceed_sampled(facts),
    ]
    if include_staff_only:
        return checks + _submit_check_rows(facts)
    return [c for c in checks if c["code"] not in STAFF_ONLY_CODES]


def _extract_flagged(checks: list[dict]) -> list[dict]:
    out: list[dict] = []
    for item in checks:
        if not isinstance(item, dict):
            continue
        if item.get("status") != "flag":
            continue
        code, label = item.get("code"), item.get("label")
        if isinstance(code, str) and code and isinstance(label, str) and label:
            out.append({"code": code, "label": label})
    return out


def recap_review_checks(
    recap_id, is_custom: bool = False, *, include_staff_only: bool = False
) -> list[dict]:
    """The rule-based review checks for one recap. Never raises.

    ``include_staff_only`` adds internal staff-only checks (``STAFF_ONLY_CODES``)
    and the ambassador's submit-time findings (:func:`_submit_check_rows`).
    Those are Ignite staff only: callers pass True only after a DB-backed admin
    check (``_is_admin_access``), never for a brand user or an ambassador. Off
    by default so a new caller can't leak them."""
    try:
        rid = int(recap_id)
    except (TypeError, ValueError):
        return _na_list(include_staff_only=include_staff_only)
    try:
        facts_by_id, att_by_id = _gather_many(
            [rid], is_custom, include_attendance=True
        )
        facts = facts_by_id.get(rid)
        if facts is None or not facts.exists:
            return _na_list(include_staff_only=include_staff_only)
        return _evaluate_checks(
            rid,
            is_custom,
            facts,
            att_by_id.get(rid, []),
            include_staff_only=include_staff_only,
        )
    except Exception:
        return _na_list(include_staff_only=include_staff_only)


def flagged_review_checks(
    recap_id, is_custom: bool = False, *, include_staff_only: bool = False
) -> list[dict]:
    """Flagged checks only — slim ``{code, label}`` for Needs-review list badges.

    Advisory only: never approves, rejects, or mutates. Missing / broken
    recaps return an empty list (same never-raise posture as the full
    check list).
    """
    return _extract_flagged(
        recap_review_checks(
            recap_id, is_custom=is_custom, include_staff_only=include_staff_only
        )
    )


# Cap for the batched GraphQL list helper — one Needs-review page is ~25.
MAX_REVIEW_FLAG_BATCH = 50


def flagged_review_checks_for_ids(
    recap_ids: list[int],
    is_custom: bool = False,
    *,
    include_staff_only: bool = False,
    max_batch: int = MAX_REVIEW_FLAG_BATCH,
) -> dict[int, list[dict]]:
    """Map each id → flagged ``{code, label}`` summaries (empty when clean).

    Bulk-loads all facts and attendance in constant O(1) queries via
    :func:`_gather_many` and evaluates each recap's rules in memory.
    Cap at ``max_batch`` (defaults to :data:`MAX_REVIEW_FLAG_BATCH`).
    """
    try:
        cap = max(0, int(max_batch))
    except (TypeError, ValueError):
        cap = MAX_REVIEW_FLAG_BATCH
    unique_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw in (recap_ids or [])[:cap]:
        try:
            rid = int(raw)
        except (TypeError, ValueError):
            continue
        if rid not in seen_ids:
            seen_ids.add(rid)
            unique_ids.append(rid)

    out: dict[int, list[dict]] = {rid: [] for rid in unique_ids}
    if not unique_ids:
        return out

    try:
        facts_by_id, att_by_id = _gather_many(
            unique_ids, is_custom, include_attendance=True
        )
    except Exception:
        return out

    for rid in unique_ids:
        facts = facts_by_id.get(rid)
        if facts is None or not facts.exists:
            continue
        try:
            checks = _evaluate_checks(
                rid,
                is_custom,
                facts,
                att_by_id.get(rid, []),
                include_staff_only=include_staff_only,
            )
            out[rid] = _extract_flagged(checks)
        except Exception:
            out[rid] = []
    return out


# ---------------------------------------------------------------------------
# "Not seen in photos" — a line on the staff review note, not a review check.
# ---------------------------------------------------------------------------

NOT_SEEN_IN_PHOTOS = "not_seen_in_photos"
_UNITS_SOLD_RE = re.compile(r"^units sold:\s*(.+)$", re.IGNORECASE)


def _product_key(name: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (name or "").lower()))


def _seen_product_ids(recap_id: int) -> tuple[set[int], datetime | None]:
    """Products the saved tags found in this recap's photos, and when the
    first of those photos was tagged.

    Empty unless every photo has a tag for the file it holds now. Receipts and
    screenshots were looked at and set aside, so they count as done; a photo
    that could not be read or was held back does not.
    """
    from photo_library.models import RecapPhotoTag
    from photo_library.tagging import source_of
    from recaps.models import CustomRecapFile
    from recaps.photo_picks import _related

    seen: set[int] = set()
    first_tagged = None
    files = CustomRecapFile.objects.filter(custom_recap_id=recap_id)
    for photo in files.select_related("library_tag"):
        path, sha = source_of(photo)
        if not _IMAGE_EXT_RE.search(path):
            continue
        tag = _related(photo, "library_tag")
        if tag is None or (tag.source_path, tag.source_sha) != (path, sha):
            return set(), None
        if tag.status == RecapPhotoTag.STATUS_TAGGED:
            seen.update(tag.product_ids)
            first_tagged = min(first_tagged or tag.tagged_at, tag.tagged_at)
        elif tag.excluded_reason not in ("receipt", "screenshot"):
            return set(), None
    return seen, first_tagged


def _reported_product_names(recap_id: int) -> list[str]:
    """Products the recap says were sampled or sold: sample rows, ticked
    Products Sampled choices, and "Units sold: …" answers above zero."""
    from recaps.models import CustomFieldValue, CustomRecapProductSample
    from recaps.products_sampled import is_products_sampled_field

    names = list(
        CustomRecapProductSample.objects.filter(custom_recap_id=recap_id, quantity__gt=0)
        .order_by("id")
        .values_list("product__name", flat=True)
    )
    answers = (
        CustomFieldValue.objects.filter(custom_recap_id=recap_id)
        .order_by("id")
        .values_list("custom_field__name", "custom_field__custom_field_type__name", "value")
    )
    for label, kind, value in answers:
        sold = _UNITS_SOLD_RE.match((label or "").strip())
        if sold:
            try:
                if float(value or 0) > 0:
                    names.append(sold.group(1))
            except ValueError:
                pass
        elif is_products_sampled_field(label) and "select" in (kind or "").lower():
            names.extend(_parse_choice_selection(value or "", kind))
    return names


def not_seen_in_photos(recap_id) -> dict | None:
    """Staff note when a product reported on a web recap is in none of its
    photos: ``{"code", "label", "severity"}``, or None. Never raises.

    Rules over saved photo tags, no model call. It speaks up only when every
    photo is tagged and at least one product was seen, and only about products
    the tagger was given to look for: on its list, and in the catalog before
    the photos were tagged. The same name in another size or pack counts as seen.

    Kept out of :func:`recap_review_checks`: those feed the list badges, triage
    and bulk approve, and a product that is not in a photo may still have been
    there. This must not hold a recap back.
    """
    try:
        seen, first_tagged = _seen_product_ids(int(recap_id))
        if not seen:
            return None
        reported = _reported_product_names(int(recap_id))
        if not reported:
            return None
        from events.models import Product
        from photo_library.vision import catalog_labels
        from recaps.models import CustomRecap

        tenant_id = CustomRecap.objects.values_list("tenant_id", flat=True).get(id=recap_id)
        listed = dict(
            Product.objects.filter(
                id__in=[pid for pid, _label in catalog_labels(tenant_id)],
                created_at__lte=first_tagged,
            ).values_list("id", "name")
        )
        names = {_product_key(name): name for name in listed.values()}
        seen_keys = {_product_key(name) for pid, name in listed.items() if pid in seen}
        missing: list[str] = []
        for raw in reported:
            # A choice reads "Type — Name"; the tag knows the product's name.
            key = _product_key(raw)
            if key not in names:
                key = _product_key(_norm_sku_option(raw).split(" — ", 1)[-1])
            name = names.get(key)
            if name and key not in seen_keys and name not in missing:
                missing.append(name)
        # Nothing recognised in common: a product seen that left the catalog.
        if not missing or not seen_keys:
            return None
        shown = ", ".join(missing[:3])
        if len(missing) > 3:
            shown += f" and {len(missing) - 3} more"
        return {
            "code": NOT_SEEN_IN_PHOTOS,
            "label": f"Not seen in photos: {shown}",
            "severity": "low",
        }
    except Exception:  # noqa: BLE001 — advisory note, never breaks the page
        logger.warning("not-seen-in-photos note skipped recap=%s", recap_id, exc_info=True)
        return None
