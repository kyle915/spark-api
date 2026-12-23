from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import re
from io import BytesIO
from typing import Iterable
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR
from recaps.drop_off_locations import (
    drop_off_summary_lines,
    looks_like_drop_off_locations,
    parse_drop_off_locations,
)
from recaps.pdf import (
    _client_safe_free_name,
    _sku_names_only,
    client_safe_ba_name,
    is_internal_ops_field,
)
from recaps.products_sampled import is_products_sampled_field
from recaps.shared_answers import is_left_out_label, shared_answer
from recaps.signoff import signature_data_url
from utils import security_log

INVALID_SHEET_CHARS = set(r'[]:*?/\\')

_PAPERWORK_FILE_RE = re.compile(
    r"\b(?:receipts?|product\s*spend|invoice|reimburse|expense|paperwork)\b",
    re.IGNORECASE,
)
_INTERNAL_SPEND_FIELD_RE = re.compile(
    r"\b(?:account\s+spend|reimburse|receipt\s+total|expense\s+amount)\b",
    re.IGNORECASE,
)
_NUMERIC_STR_RE = re.compile(r"^-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$")

_HEADER_FONT = Font(name="Calibri", size=10, bold=True, color="14160F")
_BODY_FONT = Font(name="Calibri", size=10, color="14160F")
_LINK_FONT = Font(name="Calibri", size=10, color="1F4E79", underline="single")
_HEADER_FILL = PatternFill(fill_type="solid", start_color="F4F5EE", end_color="F4F5EE")
_HEADER_BORDER = Border(
    bottom=Side(border_style="thin", color="D5D7CE"),
)


def _format_dt(value) -> str:
    if not value:
        return ""
    try:
        return value.isoformat()
    except Exception:
        return str(value)


def _format_date_mdy(value) -> str:
    if not value:
        return ""
    try:
        return value.strftime("%m/%d/%Y")
    except Exception:
        return str(value)


def _safe(value) -> str:
    if value is None:
        return ""
    return str(value)


def _num_or_blank(value) -> int | float | str:
    """Write native numeric cells so Excel SUM/AVERAGE works out of the box."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else round(value, 4)
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(round(value, 4))
    text = str(value).strip()
    if not text:
        return ""
    cleaned = text.lstrip("$").strip()
    if not _NUMERIC_STR_RE.match(cleaned):
        return text
    try:
        dec = Decimal(cleaned.replace(",", ""))
    except InvalidOperation:
        return text
    if dec == dec.to_integral_value() and "." not in cleaned:
        return int(dec)
    return float(round(dec, 4))


def _clean_product_name(raw: object, *, client_safe: bool) -> str:
    text = _safe(raw).strip()
    if client_safe and PRODUCT_CATEGORY_SEPARATOR in text:
        _, sep, name = text.partition(PRODUCT_CATEGORY_SEPARATOR)
        if sep and name.strip():
            return name.strip()
    return text


def _format_field_value(
    value,
    *,
    field_name: str | None = None,
    field_type_name: str | None = None,
    client_safe: bool = False,
) -> int | float | str:
    """Display a custom-field value for the export.

    Multiselect answers are stored as a JSON array of option strings
    (e.g. '["Detroit", "Lansing"]'); render them as a readable comma list
    instead of raw JSON. Drop-off Locations become one line per stop.
    """
    if client_safe:
        value = shared_answer(field_name, value)
    if value is None:
        return ""
    raw = value
    if field_name and is_products_sampled_field(field_name):
        raw = _sku_names_only(raw)

    if isinstance(raw, str):
        if signature_data_url(raw):
            return "Signed"
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                return _safe(raw)
            if looks_like_drop_off_locations(parsed):
                return "\n".join(drop_off_summary_lines(parse_drop_off_locations(parsed)))
            if isinstance(parsed, list):
                return ", ".join(str(v) for v in parsed)
        if (field_type_name or "").strip().lower() in {"number", "integer", "float", "decimal", "currency"}:
            return _num_or_blank(stripped)
    return _safe(raw)


def _format_recap_status(approved: bool) -> str:
    return "Approved" if approved else "Pending"


def _format_user_name(user, *, external_name: str | None = None, client_safe: bool = False) -> str:
    if client_safe:
        if user:
            masked = client_safe_ba_name(
                getattr(user, "first_name", None),
                getattr(user, "last_name", None),
            )
            if masked:
                return masked
        return _client_safe_free_name(external_name)
    if user:
        first_name = getattr(user, "first_name", "") or ""
        last_name = getattr(user, "last_name", "") or ""
        full_name = f"{first_name} {last_name}".strip()
        if full_name:
            return full_name
        return getattr(user, "username", None) or str(user)
    return (external_name or "").strip()


def _is_paperwork_recap_file(recap_file) -> bool:
    cat_name = getattr(getattr(recap_file, "file_recap_category", None), "name", None) or ""
    file_name = getattr(recap_file, "name", None) or ""
    return bool(
        _PAPERWORK_FILE_RE.search(str(cat_name))
        or _PAPERWORK_FILE_RE.search(str(file_name))
    )


def _style_worksheet(ws) -> None:
    """Apply clean editorial header styling, frozen top row, and readable widths."""
    ws.freeze_panes = "A2"
    if ws.max_row >= 1:
        ws.row_dimensions[1].height = 24
        for cell in ws[1]:
            cell.font = _HEADER_FONT
            cell.fill = _HEADER_FILL
            cell.border = _HEADER_BORDER
            cell.alignment = Alignment(vertical="center", horizontal="left")

    for col_idx in range(1, ws.max_column + 1):
        max_len = 0
        for row_idx in range(1, ws.max_row + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            val = cell.value
            if row_idx > 1:
                if cell.hyperlink:
                    cell.font = _LINK_FONT
                else:
                    cell.font = _BODY_FONT
                if isinstance(val, int) and not isinstance(val, bool):
                    cell.number_format = "#,##0"
                elif isinstance(val, float):
                    cell.number_format = "#,##0.00"
                if isinstance(val, str) and "\n" in val:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
            text = "" if val is None else str(val)
            longest_line = max((len(line) for line in text.splitlines()), default=0)
            if longest_line > max_len:
                max_len = longest_line
        col_letter = get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = max(12, min(48, max_len + 4))


def _get_retailer_name(recap) -> str:
    retailer = getattr(recap, "retailer", None)
    if retailer and getattr(retailer, "name", None):
        return retailer.name
    event = getattr(recap, "event", None)
    request = getattr(event, "request", None) if event else None
    request_retailer = getattr(request, "retailer", None) if request else None
    return getattr(request_retailer, "name", "") or ""


def _get_distributor_name(recap) -> str:
    event = getattr(recap, "event", None)
    request = getattr(event, "request", None) if event else None
    distributor = getattr(request, "distributor", None) if request else None
    return getattr(distributor, "name", "") or ""


def _get_retailer_state_name(recap) -> str:
    retailer = getattr(recap, "retailer", None)
    if not retailer:
        event = getattr(recap, "event", None)
        request = getattr(event, "request", None) if event else None
        retailer = getattr(request, "retailer", None) if request else None
    location = getattr(retailer, "location", None) if retailer else None
    state = getattr(location, "state", None) if location else None
    if state and getattr(state, "name", None):
        return state.name

    event = getattr(recap, "event", None)
    request = getattr(event, "request", None) if event else None
    distributor = getattr(event, "distributor", None) if event else None
    if not distributor:
        distributor = getattr(request, "distributor", None) if request else None
    distributor_location = getattr(distributor, "location", None) if distributor else None
    distributor_state = (
        getattr(distributor_location, "state", None)
        if distributor_location
        else getattr(distributor, "state", None)
    )
    return getattr(distributor_state, "name", "") or ""


def _related_items(instance, primary_attr: str, fallback_attr: str | None = None) -> list:
    relation = getattr(instance, primary_attr, None)
    if relation is None and fallback_attr:
        relation = getattr(instance, fallback_attr, None)
    if relation is None:
        return []
    try:
        return list(relation.all())
    except Exception:
        return []


def _file_field_value(recap_file):
    file_value = getattr(recap_file, "file", None)
    if file_value:
        return file_value
    return getattr(recap_file, "url", None)


def _sanitize_sheet_title(title: str, used_titles: set[str]) -> str:
    cleaned = "".join("_" if char in INVALID_SHEET_CHARS else char for char in title)
    cleaned = (cleaned or "Section").strip() or "Section"
    cleaned = cleaned[:31]
    if cleaned not in used_titles:
        used_titles.add(cleaned)
        return cleaned

    base = cleaned[:28] or "Sec"
    counter = 2
    candidate = f"{base}_{counter}"
    while candidate in used_titles:
        counter += 1
        candidate = f"{base}_{counter}"
    used_titles.add(candidate)
    return candidate


def build_recaps_xlsx(
    recaps: Iterable[object],
    frontend_base_url: str | None = None,
    *,
    client_safe: bool = False,
) -> bytes:
    """Build an Excel report containing recap data and related tables.

    When ``client_safe=True`` (brand client exports), BA names are masked to
    ``First L.``, BA earnings / internal reimbursement spend / internal ops
    retro prompts / receipt files are stripped, and catalog category prefixes
    are cleaned from SKU names.
    """
    recaps_list = list(recaps)
    security_log.note(rows=len(recaps_list))
    wb = Workbook()
    has_standard_recaps = any(
        hasattr(recap, "consumer_engagements") for recap in recaps_list
    )

    recap_sheet = wb.active
    recap_sheet.title = "Recaps"
    recap_headers = [
        "recap_uuid",
        "recap_name",
        "status",
        "event_uuid",
        "event_name",
        "event_date",
        "event_address",
        "retailer",
        "state",
        "distributor",
        "ambassador",
        "job",
        "total_engagements",
        "products_sold",
        "total_cans_sold",
        "total_packs_sold",
    ]
    if not client_safe:
        recap_headers.extend(["total_earnings", "account_spend_amount"])
    recap_headers.extend(["created_at", "updated_at"])
    recap_sheet.append(recap_headers)

    engagements_sheet = None
    if has_standard_recaps:
        engagements_sheet = wb.create_sheet(title="ConsumerEngagements")
        engagements_sheet.append(
            [
                "recap_uuid",
                "recap_name",
                "total_consumer",
                "first_time_consumers",
                "brand_aware_consumers",
                "willing_to_purchase_consumers",
                "not_willing_consumers",
            ]
        )

    samples_sheet = wb.create_sheet(title="ProductSamples")
    samples_sheet.append(
        [
            "recap_uuid",
            "recap_name",
            "product",
            "quantity",
        ]
    )

    sales_sheet = wb.create_sheet(title="SalesPerformance")
    sales_sheet.append(
        [
            "recap_uuid",
            "recap_name",
            "product",
            "type_of_good",
            "price",
        ]
    )

    consumer_feedback_sheet = None
    if has_standard_recaps:
        consumer_feedback_sheet = wb.create_sheet(title="ConsumerFeedback")
        consumer_feedback_sheet.append(
            [
                "recap_uuid",
                "recap_name",
                "demographics",
                "feedback",
                "quotes",
                "positive_stories",
                "reasons_to_decline",
            ]
        )

    account_feedback_sheet = None
    if has_standard_recaps and not client_safe:
        account_feedback_sheet = wb.create_sheet(title="AccountFeedback")
        account_feedback_sheet.append(
            [
                "recap_uuid",
                "recap_name",
                "do_differently_feedback",
                "feedback",
                "corpo_card",
            ]
        )

    files_sheet = wb.create_sheet(title="RecapFiles")
    files_sheet.append(
        [
            "recap_uuid",
            "recap_name",
            "file_name",
            "file_type",
            "file_category",
            "approved",
            "file_path",
        ]
    )

    section_definitions: dict[object, dict[str, object]] = {}
    used_sheet_titles = {
        "Recaps",
        "ProductSamples",
        "SalesPerformance",
        "RecapFiles",
    }
    if has_standard_recaps:
        used_sheet_titles.update({"ConsumerEngagements", "ConsumerFeedback"})
        if not client_safe:
            used_sheet_titles.add("AccountFeedback")

    for recap in recaps_list:
        template_fields = _related_items(
            getattr(recap, "custom_recap_template", None),
            "custom_field",
        )
        value_fields = [
            getattr(item, "custom_field", None)
            for item in _related_items(recap, "custom_field_value")
            if getattr(item, "custom_field", None) is not None
        ]
        for custom_field in [*template_fields, *value_fields]:
            field_name = getattr(custom_field, "name", None) or ""
            if client_safe and (
                is_internal_ops_field(field_name)
                or is_left_out_label(field_name)
                or _INTERNAL_SPEND_FIELD_RE.search(field_name)
            ):
                continue
            section = getattr(custom_field, "recap_section", None)
            section_id = getattr(section, "id", None)
            if section_id is None:
                continue
            section_name = getattr(section, "name", None) or "Section"
            if client_safe and _PAPERWORK_FILE_RE.search(str(section_name)):
                continue
            section_entry = section_definitions.setdefault(
                section_id,
                {
                    "section_name": section_name,
                    "fields": {},
                },
            )
            section_entry["fields"][getattr(custom_field, "id", None)] = custom_field

    section_sheets: dict[object, tuple[object, list[object]]] = {}
    for section_id, section_entry in section_definitions.items():
        section_fields = sorted(
            section_entry["fields"].values(),
            key=lambda field: (
                getattr(field, "id", 0) is None,
                getattr(field, "id", 0) or 0,
            ),
        )
        if not section_fields:
            continue
        sheet_title = _sanitize_sheet_title(
            str(section_entry["section_name"]),
            used_sheet_titles,
        )
        section_sheet = wb.create_sheet(title=sheet_title)
        section_sheet.append(
            [
                "recap_uuid",
                "recap_name",
                *[_safe(getattr(field, "name", None)) for field in section_fields],
            ]
        )
        section_sheets[section_id] = (section_sheet, section_fields)

    approved_count = 0
    total_engagements_sum = 0
    total_samples_sum = 0
    total_units_sold_sum = 0
    unique_retailers: set[str] = set()
    unique_states: set[str] = set()

    for recap in recaps_list:
        ambassador_user = None
        if getattr(recap, "ambassador", None) and getattr(recap.ambassador, "user", None):
            ambassador_user = recap.ambassador.user
        recap_approved = bool(getattr(recap, "approved", False))
        if recap_approved:
            approved_count += 1

        retailer_name = _get_retailer_name(recap)
        state_name = _get_retailer_state_name(recap)
        if retailer_name:
            unique_retailers.add(retailer_name)
        if state_name:
            unique_states.add(state_name)

        eng_num = _num_or_blank(getattr(recap, "total_engagements", None))
        sold_num = _num_or_blank(getattr(recap, "products_sold", None))
        cans_num = _num_or_blank(getattr(recap, "total_cans_sold", None))
        packs_num = _num_or_blank(getattr(recap, "total_packs_sold", None))

        if isinstance(eng_num, (int, float)):
            total_engagements_sum += int(eng_num)
        recap_sold = 0
        for candidate_sold in (sold_num, cans_num, packs_num):
            if isinstance(candidate_sold, (int, float)) and candidate_sold > 0:
                recap_sold += int(candidate_sold)
        total_units_sold_sum += recap_sold

        recap_row: list[object] = [
            _safe(getattr(recap, "uuid", None)),
            _safe(getattr(recap, "name", None)),
            _format_recap_status(recap_approved),
            _safe(getattr(getattr(recap, "event", None), "uuid", None)),
            _safe(getattr(getattr(recap, "event", None), "name", None)),
            _format_date_mdy(getattr(getattr(recap, "event", None), "date", None)),
            _safe(getattr(getattr(recap, "event", None), "address", None)),
            retailer_name,
            state_name,
            _get_distributor_name(recap),
            _format_user_name(
                ambassador_user,
                external_name=getattr(recap, "external_ba_name", None),
                client_safe=client_safe,
            ),
            _safe(getattr(getattr(recap, "job", None), "name", None)),
            eng_num,
            sold_num,
            cans_num,
            packs_num,
        ]
        if not client_safe:
            recap_row.extend(
                [
                    _num_or_blank(getattr(recap, "total_earnings", None)),
                    _num_or_blank(getattr(recap, "account_spend_amount", None)),
                ]
            )
        recap_row.extend(
            [
                _format_dt(getattr(recap, "created_at", None)),
                _format_dt(getattr(recap, "updated_at", None)),
            ]
        )
        recap_sheet.append(recap_row)

        if engagements_sheet is not None:
            for engagement in _related_items(recap, "consumer_engagements"):
                engagements_sheet.append(
                    [
                        _safe(getattr(recap, "uuid", None)),
                        _safe(getattr(recap, "name", None)),
                        _num_or_blank(getattr(engagement, "total_consumer", None)),
                        _num_or_blank(getattr(engagement, "first_time_consumers", None)),
                        _num_or_blank(getattr(engagement, "brand_aware_consumers", None)),
                        _num_or_blank(getattr(engagement, "willing_to_purchase_consumers", None)),
                        _num_or_blank(getattr(engagement, "not_willing_consumers", None)),
                    ]
                )

        for sample in _related_items(
            recap, "product_samples", "custom_recap_product_sample"
        ):
            qty_val = _num_or_blank(getattr(sample, "quantity", None))
            if isinstance(qty_val, (int, float)):
                total_samples_sum += int(qty_val)
            samples_sheet.append(
                [
                    _safe(getattr(recap, "uuid", None)),
                    _safe(getattr(recap, "name", None)),
                    _clean_product_name(
                        getattr(getattr(sample, "product", None), "name", None),
                        client_safe=client_safe,
                    ),
                    qty_val,
                ]
            )

        for sale in _related_items(
            recap, "sales_performance", "custom_recap_sale_performance"
        ):
            sales_sheet.append(
                [
                    _safe(getattr(recap, "uuid", None)),
                    _safe(getattr(recap, "name", None)),
                    _clean_product_name(
                        getattr(getattr(sale, "product", None), "name", None),
                        client_safe=client_safe,
                    ),
                    _safe(getattr(getattr(sale, "type_of_good", None), "name", None)),
                    _num_or_blank(getattr(sale, "price", None)),
                ]
            )

        if consumer_feedback_sheet is not None:
            for feedback in _related_items(recap, "consumer_feedback"):
                consumer_feedback_sheet.append(
                    [
                        _safe(getattr(recap, "uuid", None)),
                        _safe(getattr(recap, "name", None)),
                        _safe(getattr(feedback, "demographics", None)),
                        _safe(getattr(feedback, "feedback", None)),
                        _safe(getattr(feedback, "quotes", None)),
                        _safe(getattr(feedback, "positive_stories", None)),
                        _safe(getattr(feedback, "reasons_to_decline", None)),
                    ]
                )

        if account_feedback_sheet is not None:
            for feedback in _related_items(recap, "account_feedback"):
                account_feedback_sheet.append(
                    [
                        _safe(getattr(recap, "uuid", None)),
                        _safe(getattr(recap, "name", None)),
                        _safe(getattr(feedback, "do_differently_feedback", None)),
                        _safe(getattr(feedback, "feedback", None)),
                        _safe(getattr(feedback, "corpo_card", None)),
                    ]
                )

        for recap_file in _related_items(recap, "recap_files", "custom_recap_files"):
            if client_safe and _is_paperwork_recap_file(recap_file):
                continue
            file_path = _file_field_value(recap_file)
            signed_url = ""
            if frontend_base_url:
                recap_file_id = getattr(recap_file, "uuid", None) or getattr(
                    recap_file, "id", None
                )
                if recap_file_id is not None:
                    signed_url = f"{frontend_base_url.rstrip('/')}/recap/file/{recap_file_id}"
            display_name = getattr(recap_file, "name", None) or ""
            if not display_name and file_path:
                try:
                    display_name = str(file_path).rsplit("/", 1)[-1]
                except Exception:
                    display_name = ""
            files_sheet.append(
                [
                    _safe(getattr(recap, "uuid", None)),
                    _safe(getattr(recap, "name", None)),
                    _safe(getattr(recap_file, "name", None)),
                    _safe(getattr(getattr(recap_file, "file_type", None), "name", None)),
                    _safe(
                        getattr(
                            getattr(recap_file, "file_recap_category", None),
                            "name",
                            None,
                        )
                    ),
                    bool(getattr(recap_file, "approved", False)),
                    display_name or signed_url,
                ]
            )
            if signed_url:
                cell = files_sheet.cell(row=files_sheet.max_row, column=7)
                cell.hyperlink = signed_url
                cell.style = "Hyperlink"

        if section_sheets:
            value_by_field_id: dict[object, int | float | str] = {}
            for custom_field_value in _related_items(recap, "custom_field_value"):
                cf = getattr(custom_field_value, "custom_field", None)
                cf_id = getattr(cf, "id", None)
                if cf_id is None:
                    continue
                cf_name = getattr(cf, "name", None)
                cf_type = getattr(getattr(cf, "custom_field_type", None), "name", None)
                value_by_field_id[cf_id] = _format_field_value(
                    getattr(custom_field_value, "value", None),
                    field_name=cf_name,
                    field_type_name=cf_type,
                    client_safe=client_safe,
                )
            for section_id, (section_sheet, section_fields) in section_sheets.items():
                row: list[object] = [
                    _safe(getattr(recap, "uuid", None)),
                    _safe(getattr(recap, "name", None)),
                ]
                has_section_field = False
                for field in section_fields:
                    field_id = getattr(field, "id", None)
                    field_section = getattr(field, "recap_section", None)
                    if getattr(field_section, "id", None) != section_id:
                        row.append("")
                        continue
                    has_section_field = True
                    row.append(value_by_field_id.get(field_id, ""))
                if has_section_field:
                    section_sheet.append(row)

    overview_title = _sanitize_sheet_title("Overview", used_sheet_titles)
    overview_sheet = wb.create_sheet(title=overview_title)
    overview_sheet.append(["metric", "value"])
    overview_sheet.append(["Total Recaps", len(recaps_list)])
    overview_sheet.append(["Approved Recaps", approved_count])
    overview_sheet.append(["Unique Retailers", len(unique_retailers)])
    overview_sheet.append(["States Covered", ", ".join(sorted(unique_states)) or "—"])
    overview_sheet.append(["Total Engagements", total_engagements_sum])
    overview_sheet.append(["Total Samples Distributed", total_samples_sum])
    overview_sheet.append(["Total Units Sold", total_units_sold_sum])

    for ws in wb.worksheets:
        _style_worksheet(ws)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.read()
