"""Client-safe flat raw Excel (.xlsx) export of event recaps with clickable photo hyperlinks.

Produces a two-tab workbook:
  1. ``Recaps`` — one flat row per recap (newest event date first), frozen header,
     auto-filter, canonical KPI totals matching Spark dashboards, every non-internal
     custom template field as its own column, a clickable ``Share Link`` formula,
     and clickable ``=HYPERLINK("...", "Photo N")`` columns for every photo.
  2. ``Summary`` — scope metadata and live SUM/COUNTA totals over ``Recaps``.

When ``client_safe=True`` (the default everywhere):
  - Approved, non-archived, non-deleted, non-excluded events only.
  - Zero ambassador names (not even initials), emails, phones, or external BA names.
  - Zero GPS coordinates.
  - Zero internal notes, review flags, earnings, spend, or corpo-card fields.
  - Zero receipt, expense, invoice, mileage, paperwork, signature, or internal photos.
  - Durable photo URLs (non-expiring HMAC tokens when PRIVATE_MEDIA_ENABLED is on)
    with HEIC → JPG normalization and sibling deduplication.
  - Spreadsheet formula-injection neutralization on all text cells.

Zero DB migrations. Read-only.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone as dt_timezone
from io import BytesIO
from typing import Any
from urllib.parse import urlparse

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from events.event_confirmations import public_page_base
from events.market import parse_address_geo
from events.retailer_aliases import accepted_alias_map
from recaps.consumer_breakdown import _store, place_from_walkin_title
from recaps.excel import (
    _BODY_FONT,
    _HEADER_BORDER,
    _HEADER_FILL,
    _HEADER_FONT,
    _INTERNAL_SPEND_FIELD_RE,
    _LINK_FONT,
    _PAPERWORK_FILE_RE,
    _clean_product_name,
    _format_field_value,
    _num_or_blank,
    _related_items,
)
from recaps.explain_facts import _scope_explain_qs, recap_facts
from recaps.heic_conversion import display_blob_name, is_heic_blob
from recaps.models import CustomRecap, Recap
from recaps.pdf import (
    _sku_names_only,
    is_internal_ops_field,
)
from recaps.products_sampled import is_products_sampled_field
from recaps.recap_sheet_export import _is_image_field
from recaps.recap_tokens import make_recap_token
from recaps.shared_answers import is_private_label
from recaps.tenant_overview import (
    _approved_only,
    _event_date_expr,
    _filter_event_window,
    _inclusive_dates_to_window,
)
from recaps.types import (
    _CLIENT_HIDDEN_PHOTO_CATEGORY_RE,
    _VISIBLE_PHOTO_EXTENSIONS,
)
from utils import security_log
from utils.gcs import public_url
from utils.private_media import is_media_url
from utils.stored_links import answer_file_key, own_key, recap_file_key

MAX_PHOTO_COLUMNS = 50

_EXTRA_HIDDEN_PHOTO_RE = re.compile(
    r"bill[\s_-]*back|corp(?:o|orate)?[\s_-]*card|reimburs",
    re.IGNORECASE,
)

_CLIENT_HIDDEN_CUSTOM_FIELD_RE = re.compile(
    r"(?:"
    r"\bgps\b|\blat(?:itude)?\b|\blng\b|\blon(?:gitude)?\b|\bcoordinates?\b|"
    r"check[\s_-]*in\s+location|clock[\s_-]*(?:in|out)|"
    r"\b(?:ba|ambassador)(?:'s|\u2019s)?\s+(?:email|phone|contact|address|rate|pay|wage|earnings?|stipend|mileage)\b|"
    r"\b(?:hourly\s+rate|pay\s+rate|stipend|mileage|bill[\s_-]*back|reimburs\w*|invoice\w*)\b|"
    r"\breceipt\b|\bexpense\b|"
    r"\b(?:staff|admin|reviewer|internal)[\s_-]*(?:only|notes?|comments?|flags?|review)\b|"
    r"\bsignature\b"
    r")",
    re.IGNORECASE,
)

_LEADING_DATE_RE = re.compile(r"^\s*\d{1,2}/\d{1,2}/\d{2,4}\s*[-–—:]\s*")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"',\]}]+", re.IGNORECASE)
_IMAGE_EXT_SET = frozenset(_VISIBLE_PHOTO_EXTENSIONS)
_TITLE_FONT = Font(name="Calibri", size=14, bold=True, color="14160F")
_SUBTITLE_FONT = Font(name="Calibri", size=10, color="5A5D52")
_SUMMARY_LABEL_FONT = Font(name="Calibri", size=10, bold=True, color="14160F")


def _safe_text(val: Any) -> Any:
    """Neutralize spreadsheet formula injection on string values."""
    if not isinstance(val, str):
        return val
    # Strip ASCII control chars except tab/newline/CR before Excel XML serialization.
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", val)
    if cleaned and cleaned[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{cleaned}"
    return cleaned


def _norm_header(label: str) -> str:
    s = (label or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s.rstrip("?:").strip()


def _is_hidden_client_section(section_name: str | None) -> bool:
    s = (section_name or "").strip()
    if not s:
        return False
    return bool(
        _PAPERWORK_FILE_RE.search(s)
        or _CLIENT_HIDDEN_PHOTO_CATEGORY_RE.search(s)
        or _EXTRA_HIDDEN_PHOTO_RE.search(s)
    )


def _is_hidden_client_field(field_name: str | None, section_name: str | None = None) -> bool:
    name = (field_name or "").strip()
    if not name:
        return False
    if _is_hidden_client_section(section_name):
        return True
    return bool(
        is_internal_ops_field(name)
        or is_private_label(name)
        or _INTERNAL_SPEND_FIELD_RE.search(name)
        or _CLIENT_HIDDEN_CUSTOM_FIELD_RE.search(name)
    )


def _is_hidden_photo_file(recap_file, *, client_safe: bool) -> bool:
    if not client_safe:
        return False
    cat = getattr(getattr(recap_file, "file_recap_category", None), "name", None) or ""
    fname = getattr(recap_file, "name", None) or ""
    file_val = getattr(recap_file, "url", None) or getattr(recap_file, "file", None)
    blob_name = getattr(file_val, "name", None) or (str(file_val) if file_val else "")
    haystack_cat = str(cat)
    haystack_name = f"{fname} {blob_name}"
    if (
        _CLIENT_HIDDEN_PHOTO_CATEGORY_RE.search(haystack_cat)
        or _PAPERWORK_FILE_RE.search(haystack_cat)
        or _EXTRA_HIDDEN_PHOTO_RE.search(haystack_cat)
    ):
        return True
    if (
        _CLIENT_HIDDEN_PHOTO_CATEGORY_RE.search(haystack_name)
        or _PAPERWORK_FILE_RE.search(haystack_name)
        or _EXTRA_HIDDEN_PHOTO_RE.search(haystack_name)
        or re.search(r"(?:^|[\s_./-])(?:signature|internal|staff[\s_-]*only)(?:$|[\s_./-])", haystack_name, re.I)
    ):
        return True
    return False


def _is_image_blob(path_or_url: str | None) -> bool:
    if not path_or_url:
        return False
    head = str(path_or_url).split("?", 1)[0].split("#", 1)[0].lower()
    return any(head.endswith(ext) for ext in _IMAGE_EXT_SET)


def _canonical_photo_entry(raw_ref: Any) -> tuple[str, str] | None:
    """Return ``(dedupe_key, durable_https_url)`` for an image blob/URL, or None."""
    raw = getattr(raw_ref, "name", None) or (str(raw_ref) if raw_ref else "")
    raw = raw.strip()
    if not raw or not _is_image_blob(raw):
        return None
    parsed = urlparse(raw)
    is_spark_storage = (
        not parsed.scheme
        or parsed.scheme == "gs"
        or parsed.netloc.endswith("storage.googleapis.com")
        or is_media_url(raw)
    )
    if is_spark_storage:
        blob_name = recap_file_key(raw)
        if blob_name:
            canonical = (
                display_blob_name(blob_name, check_exists=False)
                if is_heic_blob(blob_name)
                else blob_name
            )
            if canonical:
                url = public_url(canonical, durable=True)
                if url and _safe_http_url(url):
                    return (canonical.lower(), url)
    if _safe_http_url(raw):
        return (raw.lower(), raw)
    return None


def _safe_http_url(url: str | None) -> bool:
    if not url:
        return False
    stripped = url.strip()
    if not stripped or any(ch in stripped for ch in ("\x00", "\r", "\n", "\t")):
        return False
    parsed = urlparse(stripped)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _hyperlink_formula(url: str | None, label: str) -> str:
    if not url or not _safe_http_url(url):
        return ""
    safe_url = url.strip().replace('"', '""')
    safe_label = re.sub(r"[\x00-\x1f]", "", label).replace('"', '""')
    return f'=HYPERLINK("{safe_url}","{safe_label}")'


def _extract_urls_from_value(raw: Any) -> list[str]:
    """Every address or file name in a custom field value (single or JSON array)."""
    if raw is None:
        return []
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                out: list[str] = []
                for item in parsed:
                    if isinstance(item, str) and item.strip():
                        out.append(item.strip())
                    elif isinstance(item, dict):
                        for k in ("url", "file", "path", "src"):
                            v = item.get(k)
                            if isinstance(v, str) and v.strip():
                                out.append(v.strip())
                                break
                return out
        except (TypeError, ValueError):
            pass
    found = _URL_IN_TEXT_RE.findall(text)
    if found:
        return found
    if _is_image_blob(text) and ("/" in text or text.startswith("http")):
        return [text]
    return []


def _answer_photos(value: Any) -> list[str]:
    """The pictures that a photo answer shows.

    A file of ours counts when it is the whole answer, which is what a save
    checks. From a longer answer only addresses on other websites are taken.
    """
    key = answer_file_key(value)
    if key:
        return [key]
    return [
        ref
        for ref in _extract_urls_from_value(value)
        if _safe_http_url(ref) and own_key(ref) is None and not is_media_url(ref)
    ]


def _short_r_id(raw_uuid: Any) -> str:
    alnum = re.sub(r"[^a-zA-Z0-9]", "", str(raw_uuid or "")).upper()
    return f"R-{alnum[-4:]}" if alnum else ""


def _clean_store_display(
    retailer_name: str,
    event_name: str,
    address: str,
    event_type: str,
    aliases: dict[str, str],
) -> str:
    if retailer_name:
        return retailer_name
    title_place, _ = place_from_walkin_title(event_name, address, event_type)
    if title_place:
        return _store(title_place, aliases=aliases) or title_place
    cleaned = _LEADING_DATE_RE.sub("", (event_name or "").strip()).strip()
    # Strip trailing parenthesized client suffix like "(Total Wireless)" only if address-like.
    if cleaned:
        return cleaned
    return (address or "").strip()


def _collect_recap_photos(
    recap,
    *,
    is_custom: bool,
    client_safe: bool,
    custom_field_image_refs: list[str],
) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []

    rel_name = "custom_recap_files" if is_custom else "recap_files"
    files = _related_items(recap, rel_name)
    # Prefer JPG/non-HEIC entries first so if both exist, the canonical JPG wins naturally.
    files_sorted = sorted(
        files,
        key=lambda f: (
            1
            if is_heic_blob(
                getattr(
                    getattr(f, "url", None) or getattr(f, "file", None),
                    "name",
                    "",
                )
                or ""
            )
            else 0,
            getattr(f, "id", 0) or 0,
        ),
    )
    for rf in files_sorted:
        if client_safe:
            tag = getattr(rf, "library_tag", None) if is_custom else None
            if tag is not None and getattr(tag, "status", "") == "excluded":
                continue
        if _is_hidden_photo_file(rf, client_safe=client_safe):
            continue
        ref = getattr(rf, "url", None) or getattr(rf, "file", None)
        entry = _canonical_photo_entry(ref)
        if not entry:
            continue
        dedupe_key, url = entry
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        urls.append(url)

    for raw_ref in custom_field_image_refs:
        entry = _canonical_photo_entry(raw_ref)
        if not entry:
            continue
        dedupe_key, url = entry
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        urls.append(url)

    return urls


def _legacy_products_sampled(recap) -> tuple[int | str, str]:
    total = 0
    seen_any = False
    names: list[str] = []
    seen_names: set[str] = set()
    for sample in _related_items(recap, "product_samples", "custom_recap_product_sample"):
        qty = _num_or_blank(getattr(sample, "quantity", None))
        if isinstance(qty, (int, float)):
            total += int(qty)
            seen_any = True
        raw_name = getattr(getattr(sample, "product", None), "name", None)
        clean_name = _clean_product_name(raw_name, client_safe=True)
        if clean_name and clean_name.casefold() not in seen_names:
            seen_names.add(clean_name.casefold())
            names.append(clean_name)
    return (total if seen_any else ""), ", ".join(names)


def _recap_program_type(recap, *, is_custom: bool) -> str:
    event = getattr(recap, "event", None)
    et = getattr(event, "event_type", None) if event else None
    if et and getattr(et, "name", None):
        return str(et.name).strip()
    if is_custom:
        tmpl = getattr(recap, "custom_recap_template", None)
        tmpl_et = getattr(tmpl, "event_type", None) if tmpl else None
        if tmpl_et and getattr(tmpl_et, "name", None):
            return str(tmpl_et.name).strip()
        if tmpl and getattr(tmpl, "name", None):
            return str(tmpl.name).strip()
    return ""


def _field_is_file_or_image(cf) -> bool:
    if _is_image_field(cf):
        return True
    ft = getattr(cf, "custom_field_type", None)
    name = (getattr(ft, "name", None) or "").lower()
    return any(tok in name for tok in ("signature", "file", "upload"))


def _query_recaps(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
    distributor_ids: list[int] | None,
    approved_only: bool,
    event_type: str | None,
    retailer: str | None,
) -> list[tuple[str, Any]]:
    window = _inclusive_dates_to_window(start, end)
    items: list[tuple[str, Any]] = []

    custom_qs = CustomRecap.objects.filter(
        tenant_id=tenant_id,
        archived_at__isnull=True,
    )
    if approved_only:
        custom_qs = _approved_only(custom_qs, "")
    custom_qs = _filter_event_window(custom_qs, "event__", window)
    custom_qs = _scope_explain_qs(
        custom_qs,
        is_custom=True,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    if event_type:
        custom_qs = custom_qs.filter(event__event_type__name__iexact=event_type.strip())
    if retailer:
        r_clean = retailer.strip()
        from django.db.models import Q

        custom_qs = custom_qs.filter(
            Q(retailer__name__iexact=r_clean)
            | Q(event__retailer__name__iexact=r_clean)
            | Q(event__request__retailer__name__iexact=r_clean)
            | Q(event__request__retailer_name__iexact=r_clean)
        )
    custom_qs = (
        custom_qs.annotate(_export_day=_event_date_expr("event__"))
        .select_related(
            "event",
            "event__event_type",
            "event__state",
            "event__retailer",
            "event__request",
            "event__request__retailer",
            "retailer",
            "custom_recap_template",
            "custom_recap_template__event_type",
        )
        .prefetch_related(
            "custom_field_value__custom_field__custom_field_type",
            "custom_field_value__custom_field__recap_section",
            "custom_recap_files__file_recap_category",
            "custom_recap_files__library_tag",
            "custom_recap_product_sample__product",
        )
    )
    for r in custom_qs:
        items.append(("custom", r))

    legacy_qs = Recap.objects.filter(
        event__tenant_id=tenant_id,
        archived_at__isnull=True,
    )
    if approved_only:
        legacy_qs = _approved_only(legacy_qs, "")
    legacy_qs = _filter_event_window(legacy_qs, "event__", window)
    legacy_qs = _scope_explain_qs(
        legacy_qs,
        is_custom=False,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    if event_type:
        legacy_qs = legacy_qs.filter(event__event_type__name__iexact=event_type.strip())
    if retailer:
        r_clean = retailer.strip()
        from django.db.models import Q

        legacy_qs = legacy_qs.filter(
            Q(retailer__name__iexact=r_clean)
            | Q(event__retailer__name__iexact=r_clean)
            | Q(event__request__retailer__name__iexact=r_clean)
            | Q(event__request__retailer_name__iexact=r_clean)
        )
    legacy_qs = (
        legacy_qs.annotate(_export_day=_event_date_expr("event__"))
        .select_related(
            "event",
            "event__event_type",
            "event__state",
            "event__retailer",
            "event__request",
            "event__request__retailer",
            "retailer",
        )
        .prefetch_related(
            "recap_files__file_recap_category",
            "product_samples__product",
            "consumer_engagements",
            "consumer_feedback",
        )
    )
    for r in legacy_qs:
        items.append(("legacy", r))

    def _sort_key(pair: tuple[str, Any]):
        _, obj = pair
        day_dt = getattr(obj, "_export_day", None)
        d = day_dt.date() if isinstance(day_dt, datetime) else (day_dt or date.min)
        return (d, int(obj.id))

    items.sort(key=_sort_key, reverse=True)
    return items


def _style_sheet(ws, *, date_cols: set[int], int_cols: set[int], pct_cols: set[int], link_cols: set[int]) -> None:
    ws.freeze_panes = "A2"
    if ws.max_row >= 1:
        ws.row_dimensions[1].height = 24
        for cell in ws[1]:
            cell.font = _HEADER_FONT
            cell.fill = _HEADER_FILL
            cell.border = _HEADER_BORDER
            cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=False)
        ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"

    for col_idx in range(1, ws.max_column + 1):
        max_len = len(str(ws.cell(row=1, column=col_idx).value or ""))
        for row_idx in range(2, ws.max_row + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            val = cell.value
            if col_idx in link_cols and isinstance(val, str) and val.startswith("=HYPERLINK("):
                cell.font = _LINK_FONT
                cell.alignment = Alignment(vertical="center", horizontal="left")
                max_len = max(max_len, 11)
                continue
            cell.font = _BODY_FONT
            if col_idx in date_cols and isinstance(val, date):
                cell.number_format = "yyyy-mm-dd"
                max_len = max(max_len, 11)
            elif col_idx in pct_cols and isinstance(val, (int, float)):
                cell.number_format = "0.0%"
                max_len = max(max_len, 9)
            elif col_idx in int_cols and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell.number_format = "#,##0"
                max_len = max(max_len, len(f"{int(val):,}"))
            elif isinstance(val, str):
                if "\n" in val:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                longest = max((len(line) for line in val.splitlines()), default=0)
                if longest > max_len:
                    max_len = longest
        col_letter = get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = max(12, min(44, max_len + 4))


def build_raw_recaps_xlsx(
    tenant,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    client_safe: bool = True,
    approved_only: bool = True,
    event_type: str | None = None,
    retailer: str | None = None,
    max_photos: int = MAX_PHOTO_COLUMNS,
) -> bytes:
    """Build the client-safe flat raw Excel workbook for ``tenant``."""
    # Client-safe exports are strictly approved-only.
    effective_approved_only = True if client_safe else approved_only

    records = _query_recaps(
        tenant.id,
        start=start,
        end=end,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
        approved_only=effective_approved_only,
        event_type=event_type,
        retailer=retailer,
    )

    aliases = accepted_alias_map(tenant.id)
    facts_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for f in recap_facts(
        tenant.id,
        start,
        end,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    ):
        facts_by_key[(f["kind"], int(f["id"]))] = f

    share_base = public_page_base()
    has_legacy = any(kind == "legacy" for kind, _ in records)

    # First pass: collect dynamic custom-field columns + extract per-row photos and values.
    dynamic_col_order: list[str] = []
    dynamic_col_label: dict[str, str] = {}
    row_payloads: list[dict[str, Any]] = []
    max_photos_seen = 0
    unique_retailers: set[str] = set()
    unique_states: set[str] = set()
    by_type_counts: dict[str, int] = {}
    security_log.note(rows=len(records))

    for kind, recap in records:
        is_custom = kind == "custom"
        event = getattr(recap, "event", None)
        day_dt = getattr(recap, "_export_day", None)
        event_day = day_dt.date() if isinstance(day_dt, datetime) else day_dt
        address = (getattr(event, "address", None) or "").strip() if event else ""
        event_name = (getattr(event, "name", None) or "").strip() if event else ""
        prog_type = _recap_program_type(recap, is_custom=is_custom)
        if prog_type:
            by_type_counts[prog_type] = by_type_counts.get(prog_type, 0) + 1

        req = getattr(event, "request", None) if event else None
        raw_retailer = (
            getattr(getattr(recap, "retailer", None), "name", None)
            or getattr(getattr(event, "retailer", None), "name", None)
            or getattr(getattr(req, "retailer", None), "name", None)
            or getattr(req, "retailer_name", None)
            or ""
        )
        geo = parse_address_geo(address)
        banner = _store(raw_retailer, aliases=aliases) or str(raw_retailer).strip()
        store_display = _clean_store_display(banner, event_name, address, prog_type, aliases)
        state_obj = getattr(event, "state", None) if event else None
        state_code = (getattr(state_obj, "code", None) or geo.state_code or "").strip().upper()
        city = (geo.city or "").strip()
        if banner:
            unique_retailers.add(banner)
        if state_code:
            unique_states.add(state_code)

        # Canonical KPI figures matching Spark dashboards.
        fact = facts_by_key.get((kind, int(recap.id)))
        consumers_val: int | str = ""
        units_val: int | str = ""
        conv_val: float | str = ""
        if fact is not None:
            if fact.get("consumers") is not None:
                consumers_val = int(fact["consumers"])
            if fact.get("units") is not None:
                units_val = int(fact["units"])
            base_val = fact.get("base") or 0
            if base_val and fact.get("units") is not None:
                conv_val = round(float(fact["units"]) / float(base_val), 4)
        else:
            raw_eng = _num_or_blank(getattr(recap, "total_engagements", None))
            if isinstance(raw_eng, (int, float)):
                consumers_val = int(raw_eng)
            if not is_custom:
                raw_sold = _num_or_blank(getattr(recap, "products_sold", None))
                if isinstance(raw_sold, (int, float)):
                    units_val = int(raw_sold)

        cans_val: int | str = ""
        packs_val: int | str = ""
        if not is_custom:
            c_num = _num_or_blank(getattr(recap, "total_cans_sold", None))
            p_num = _num_or_blank(getattr(recap, "total_packs_sold", None))
            if isinstance(c_num, (int, float)):
                cans_val = int(c_num)
            if isinstance(p_num, (int, float)):
                packs_val = int(p_num)

        samples_total, sampled_skus = _legacy_products_sampled(recap)

        custom_values: dict[str, Any] = {}
        cf_image_refs: list[str] = []
        if is_custom:
            for cfv in _related_items(recap, "custom_field_value"):
                cf = getattr(cfv, "custom_field", None)
                if cf is None:
                    continue
                cf_name = (getattr(cf, "name", None) or "").strip()
                section = getattr(cf, "recap_section", None)
                section_name = (getattr(section, "name", None) or "").strip()
                if not cf_name:
                    continue
                if client_safe and _is_hidden_client_field(cf_name, section_name):
                    continue
                if _field_is_file_or_image(cf):
                    is_sig = "signature" in (getattr(getattr(cf, "custom_field_type", None), "name", None) or "").lower()
                    if not is_sig and not (
                        client_safe
                        and (
                            _PAPERWORK_FILE_RE.search(cf_name)
                            or _CLIENT_HIDDEN_PHOTO_CATEGORY_RE.search(cf_name)
                            or _EXTRA_HIDDEN_PHOTO_RE.search(cf_name)
                        )
                    ):
                        cf_image_refs.extend(_answer_photos(getattr(cfv, "value", None)))
                    continue
                cf_type = getattr(getattr(cf, "custom_field_type", None), "name", None)
                formatted = _format_field_value(
                    getattr(cfv, "value", None),
                    field_name=cf_name,
                    field_type_name=cf_type,
                    client_safe=client_safe,
                )
                if client_safe and is_products_sampled_field(cf_name) and not sampled_skus:
                    raw_skus = _sku_names_only(getattr(cfv, "value", None))
                    sampled_skus = str(_format_field_value(raw_skus, client_safe=True))
                norm_key = _norm_header(cf_name)
                if norm_key not in dynamic_col_label:
                    dynamic_col_label[norm_key] = cf_name
                    dynamic_col_order.append(norm_key)
                if formatted != "" and formatted is not None:
                    existing = custom_values.get(norm_key)
                    if existing not in (None, "") and str(existing) != str(formatted):
                        custom_values[norm_key] = f"{existing} | {formatted}"
                    else:
                        custom_values[norm_key] = formatted
        elif has_legacy:
            fbs = _related_items(recap, "consumer_feedback")
            for key_label, attr in (
                ("Consumer Demographics", "demographics"),
                ("Consumer Feedback", "feedback"),
                ("Consumer Quotes", "quotes"),
                ("Positive Stories", "positive_stories"),
                ("Reasons to Decline", "reasons_to_decline"),
            ):
                vals = [
                    str(getattr(fb, attr, "") or "").strip()
                    for fb in fbs
                    if str(getattr(fb, attr, "") or "").strip()
                ]
                if vals:
                    nk = _norm_header(key_label)
                    if nk not in dynamic_col_label:
                        dynamic_col_label[nk] = key_label
                        dynamic_col_order.append(nk)
                    custom_values[nk] = " | ".join(vals)

        photos = _collect_recap_photos(
            recap,
            is_custom=is_custom,
            client_safe=client_safe,
            custom_field_image_refs=cf_image_refs,
        )
        photo_count = len(photos)
        capped_photos = photos[: max(0, max_photos)]
        if len(capped_photos) > max_photos_seen:
            max_photos_seen = len(capped_photos)

        token = make_recap_token("custom" if is_custom else "legacy", int(recap.id))
        share_url = f"{share_base}/r/{token}"

        row_payloads.append(
            {
                "r_id": _short_r_id(getattr(recap, "uuid", None)),
                "event_day": event_day,
                "status": "Approved" if getattr(recap, "approved", False) else "Pending",
                "program_type": prog_type,
                "store": store_display,
                "address": address,
                "city": city,
                "state": state_code,
                "retailer": banner,
                "consumers": consumers_val,
                "units": units_val,
                "cans": cans_val,
                "packs": packs_val,
                "conv": conv_val,
                "samples": samples_total,
                "skus": sampled_skus,
                "photo_count": photo_count,
                "share_url": share_url,
                "custom": custom_values,
                "photos": capped_photos,
            }
        )

    # Decide which optional columns have any real data so we keep the sheet crisp.
    include_status = not effective_approved_only
    include_cans = any(r["cans"] != "" for r in row_payloads)
    include_packs = any(r["packs"] != "" for r in row_payloads)

    headers: list[str] = ["R-ID", "Event Date"]
    if include_status:
        headers.append("Status")
    headers.extend(
        [
            "Program / Type",
            "Store / Venue",
            "Address",
            "City",
            "State",
            "Retailer",
            "Consumers Sampled",
            "Units Sold",
        ]
    )
    if include_cans:
        headers.append("Cans Sold")
    if include_packs:
        headers.append("Packs Sold")
    headers.extend(
        [
            "Conversion %",
            "Samples Distributed",
            "Products Sampled",
            "Photo Count",
            "Share Link",
        ]
    )

    custom_labels = [dynamic_col_label[k] for k in dynamic_col_order]
    # Avoid duplicating fixed column headers verbatim.
    fixed_norm = {_norm_header(h) for h in headers}
    filtered_dyn_keys: list[str] = []
    for k, lbl in zip(dynamic_col_order, custom_labels):
        if _norm_header(lbl) in fixed_norm:
            continue
        filtered_dyn_keys.append(k)
        headers.append(lbl)

    photo_start_col_idx = len(headers) + 1
    photo_headers = [f"Photo {i}" for i in range(1, max_photos_seen + 1)]
    headers.extend(photo_headers)

    date_cols = {headers.index("Event Date") + 1}
    int_cols = {
        headers.index("Consumers Sampled") + 1,
        headers.index("Units Sold") + 1,
        headers.index("Samples Distributed") + 1,
        headers.index("Photo Count") + 1,
    }
    if include_cans:
        int_cols.add(headers.index("Cans Sold") + 1)
    if include_packs:
        int_cols.add(headers.index("Packs Sold") + 1)
    pct_cols = {headers.index("Conversion %") + 1}
    link_cols = {headers.index("Share Link") + 1}
    link_cols.update(range(photo_start_col_idx, photo_start_col_idx + max_photos_seen))

    wb = Workbook()
    ws = wb.active
    assert isinstance(ws, Worksheet)
    ws.title = "Recaps"
    ws.append([_safe_text(h) for h in headers])

    for r in row_payloads:
        row: list[Any] = [r["r_id"], r["event_day"] or ""]
        if include_status:
            row.append(r["status"])
        row.extend(
            [
                _safe_text(r["program_type"]),
                _safe_text(r["store"]),
                _safe_text(r["address"]),
                _safe_text(r["city"]),
                _safe_text(r["state"]),
                _safe_text(r["retailer"]),
                r["consumers"],
                r["units"],
            ]
        )
        if include_cans:
            row.append(r["cans"])
        if include_packs:
            row.append(r["packs"])
        row.extend(
            [
                r["conv"],
                r["samples"],
                _safe_text(r["skus"]),
                r["photo_count"],
                _hyperlink_formula(r["share_url"], "View Recap"),
            ]
        )
        for k in filtered_dyn_keys:
            row.append(_safe_text(r["custom"].get(k, "")))
        for idx in range(max_photos_seen):
            if idx < len(r["photos"]):
                row.append(_hyperlink_formula(r["photos"][idx], f"Photo {idx + 1}"))
            else:
                row.append("")
        ws.append(row)

    _style_sheet(
        ws,
        date_cols=date_cols,
        int_cols=int_cols,
        pct_cols=pct_cols,
        link_cols=link_cols,
    )

    # Tab 2: Summary with live Excel/Google Sheets formulas.
    summary = wb.create_sheet(title="Summary")
    assert isinstance(summary, Worksheet)
    brand_name = getattr(tenant, "name", "") or "Brand"
    range_label = (
        f"{start.isoformat()} to {end.isoformat()}"
        if start and end
        else (
            f"From {start.isoformat()}"
            if start
            else (f"Through {end.isoformat()}" if end else "All dates")
        )
    )
    c_title = summary.cell(row=1, column=1, value=_safe_text(f"{brand_name} — Approved Recaps Summary"))
    c_title.font = _TITLE_FONT
    c_sub = summary.cell(
        row=2,
        column=1,
        value=(
            "Client-safe approved recaps only (excludes ambassador names, GPS coordinates, internal notes, and receipts)."
            if client_safe
            else "Internal admin export."
        ),
    )
    c_sub.font = _SUBTITLE_FONT
    for col_i, text in ((1, "Metric"), (2, "Value")):
        hdr_cell = summary.cell(row=4, column=col_i, value=text)
        hdr_cell.font = _HEADER_FONT
        hdr_cell.fill = _HEADER_FILL
        hdr_cell.border = _HEADER_BORDER

    last_row = max(2, len(row_payloads) + 1)
    has_rows = bool(row_payloads)
    rid_col = get_column_letter(headers.index("R-ID") + 1)
    cons_col = get_column_letter(headers.index("Consumers Sampled") + 1)
    units_col = get_column_letter(headers.index("Units Sold") + 1)
    samp_col = get_column_letter(headers.index("Samples Distributed") + 1)
    photo_col = get_column_letter(headers.index("Photo Count") + 1)

    metrics: list[tuple[str, Any, str | None]] = [
        ("Date Range", range_label, None),
        ("Generated (UTC)", datetime.now(dt_timezone.utc).strftime("%Y-%m-%d %H:%M"), None),
        (
            "Approved Recaps" if effective_approved_only else "Total Recaps",
            f"=COUNTA(Recaps!{rid_col}2:{rid_col}{last_row})" if has_rows else 0,
            "#,##0",
        ),
        ("Unique Retailers", len(unique_retailers), "#,##0"),
        ("States Covered", ", ".join(sorted(unique_states)) or "—", None),
        (
            "Consumers Sampled",
            f"=SUM(Recaps!{cons_col}2:{cons_col}{last_row})" if has_rows else 0,
            "#,##0",
        ),
        (
            "Units Sold",
            f"=SUM(Recaps!{units_col}2:{units_col}{last_row})" if has_rows else 0,
            "#,##0",
        ),
        (
            "Samples Distributed",
            f"=SUM(Recaps!{samp_col}2:{samp_col}{last_row})" if has_rows else 0,
            "#,##0",
        ),
        (
            "Total Photos Linked",
            f"=SUM(Recaps!{photo_col}2:{photo_col}{last_row})" if has_rows else 0,
            "#,##0",
        ),
    ]
    r_idx = 5
    for label, value, num_fmt in metrics:
        c_lbl = summary.cell(row=r_idx, column=1, value=label)
        c_lbl.font = _SUMMARY_LABEL_FONT
        c_val = summary.cell(row=r_idx, column=2, value=value)
        c_val.font = _BODY_FONT
        if num_fmt:
            c_val.number_format = num_fmt
        r_idx += 1

    if by_type_counts:
        r_idx += 1
        summary.cell(row=r_idx, column=1, value="Program / Type").font = _HEADER_FONT
        summary.cell(row=r_idx, column=1).fill = _HEADER_FILL
        summary.cell(row=r_idx, column=1).border = _HEADER_BORDER
        summary.cell(row=r_idx, column=2, value="Recaps").font = _HEADER_FONT
        summary.cell(row=r_idx, column=2).fill = _HEADER_FILL
        summary.cell(row=r_idx, column=2).border = _HEADER_BORDER
        r_idx += 1
        for ptype, count in sorted(by_type_counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
            summary.cell(row=r_idx, column=1, value=_safe_text(ptype)).font = _BODY_FONT
            c_cnt = summary.cell(row=r_idx, column=2, value=count)
            c_cnt.font = _BODY_FONT
            c_cnt.number_format = "#,##0"
            r_idx += 1

    summary.column_dimensions["A"].width = 30
    summary.column_dimensions["B"].width = 48

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.read()
